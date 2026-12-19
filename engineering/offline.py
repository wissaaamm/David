"""Verify controller-generated edits through the offline universal runner only."""
import base64
from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import tempfile

from engineering import runner, tools, verification


# No repository paths, model content, or test commands are interpolated into PowerShell.
SETUP = r"""
$ErrorActionPreference = 'Stop'
$env:Path = "$env:LOCALAPPDATA\Programs\DockerDesktop\resources\bin;$env:Path"
$base = Join-Path ([Environment]::GetFolderPath('MyDocuments')) 'OpenSource'
$runner = Join-Path $base 'infra\docker\run-project.ps1'
"""
RUN = SETUP + r"""
& $runner -RepoPath (Get-Location).Path -Environment python -Command 'python -I /workspace/check.py'
exit $LASTEXITCODE
"""


def staging_root():
    query = "[Environment]::GetFolderPath('MyDocuments')"
    documents = subprocess.check_output(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", query],
                                        timeout=15, text=True).strip()
    parent = Path(documents) / "OpenSource" / "repos"
    if not parent.is_absolute() or not parent.is_dir() or parent.resolve() != parent:
        raise ValueError("Approved runner staging directory unavailable")
    return parent


def available():
    """Exercise the required toolchain without executing project files or installing dependencies."""
    probe = SETUP + r"""
& $runner -RepoPath (Get-Location).Path -Environment python -Command 'python -I -m pytest --version'
exit $LASTEXITCODE
"""
    try:
        with tempfile.TemporaryDirectory(dir=staging_root(), prefix="david-preflight-") as folder:
            result = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", probe],
                                    cwd=folder, capture_output=True, timeout=45)
            return result.returncode == 0 and b"Image: opensource-python:3.13" in result.stdout.splitlines()
    except (OSError, ValueError, subprocess.SubprocessError):
        return False


def invoke(directory, timeout):
    result = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", RUN],
                            cwd=directory, stdin=subprocess.DEVNULL, capture_output=True,
                            timeout=timeout + 90)
    lines = [line[13:] for line in result.stdout.splitlines() if line.startswith(b"DAVID_RESULT ")]
    if result.returncode or len(lines) != 1 or b"Image: opensource-python:3.13" not in result.stdout.splitlines():
        raise RuntimeError(f"Universal runner failed or returned no unique result (exit {result.returncode})")
    return json.loads(lines[0])


class Snapshot:
    """Only run edits whose canonical byte diff equals the verifier's requested side."""

    def __init__(self, directory):
        self.directory = directory
        self.edits = {b"": []}

    def edit(self, path, old, content):
        new = content.encode()
        mode = old[0] if old else "100644"
        if not new.strip() or old and old[1] == new:
            raise ValueError("Missing or unchanged edit")
        patch = "".join(tools._change(path, old, (mode, new))).encode()
        if len(patch) > 48_000:
            raise ValueError("Edit exceeds review scope")
        self.edits[patch] = [dict(path=path, content=content,
                                  before=hashlib.sha256(old[1]).hexdigest() if old else None)]
        return patch

    def combine(self, test, fix):
        patch = test + fix
        if len(patch) > 48_000:
            raise ValueError("Patch exceeds review scope")
        self.edits[patch] = self.edits[test] + self.edits[fix]
        return patch

    def execute(self, changes, argv, remaining, record, quality=False):
        if changes not in self.edits:
            raise verification.InvalidPatch("Unrecognized patch bytes")
        config = dict(argv=argv, timeout=remaining, edits=self.edits[changes])
        (self.directory / "check.json").write_bytes(json.dumps(config).encode())
        result = invoke(self.directory, remaining)
        xml = base64.b64decode(result.pop("xml"), validate=True)
        record.update(result)
        if quality:
            if result["returncode"] in (126, 127):
                raise RuntimeError("Quality command unavailable")
            return {}
        if not xml:
            raise RuntimeError("Missing JUnit report")
        return verification.record_tests(record, xml, result["excerpt"].encode())


@contextmanager
def snapshot(tree, commit):
    # Git metadata and repository-controlled paths never enter the host staging tree.
    with tempfile.TemporaryDirectory(dir=staging_root(), prefix="david-check-") as folder:
        directory = Path(folder)
        shutil.copyfile(Path(__file__).with_name("offline_check.py"), directory / "check.py")
        with (directory / "source.tar").open("xb") as archive:
            subprocess.run(["git", "-C", str(tree), "archive", "--format=tar", commit],
                           env=runner._git_env(), stdout=archive, timeout=60, check=True)
        yield Snapshot(directory)
