"""Verify controller-generated edits through the offline universal runner only."""
import base64
from contextlib import contextmanager
import hashlib
import json
import math
import re
import time
from pathlib import Path
import shutil
import subprocess
import tempfile

from engineering import native, plan, runner, tools, universal, verification


# No repository paths, model content, or test commands are interpolated into PowerShell.
SETUP = r"""
$ErrorActionPreference = 'Stop'
$env:Path = "$env:LOCALAPPDATA\Programs\DockerDesktop\resources\bin;$env:Path"
$base = Join-Path ([Environment]::GetFolderPath('MyDocuments')) 'OpenSource'
$runner = Join-Path $base 'infra\docker\run-project.ps1'
"""
PYTHON_MODULES = None
INVENTORY = """import json, pkgutil, sys
names = set(sys.stdlib_module_names) | {m.name for m in pkgutil.iter_modules()}
print("DAVID_MODULES " + json.dumps(sorted(names)))
"""
PROBES = {"python": "python -I -m pytest --version && python -I /workspace/inventory.py", "node": "node --version",
          "cpp": "cmake --version && ctest --version && ninja --version && gcc --version && g++ --version",
          "go": "go version", "rust": "cargo --version && rustc --version",
          "java": "java --version && javac --version"}


def command(runtime, *, probe=False):
    if runtime not in universal.IMAGES:
        raise ValueError("Unsupported runner environment")
    program = "python -I /workspace/check.py" if runtime == "python" else "bash /workspace/check.sh"
    return (SETUP + f"& $runner -RepoPath (Get-Location).Path -Environment {runtime} "
            f"-Command '{PROBES[runtime] if probe else program}'\nexit $LASTEXITCODE")


def staging_root():
    query = "[Environment]::GetFolderPath('MyDocuments')"
    documents = subprocess.check_output(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", query],
                                        timeout=15, text=True).strip()
    parent = Path(documents) / "OpenSource" / "repos"
    if not parent.is_absolute() or not parent.is_dir() or parent.resolve() != parent:
        raise ValueError("Approved runner staging directory unavailable")
    return parent


def available(runtime="python"):
    return not preflight_error(runtime)


def preflight_error(runtime):
    """Exercise the required toolchain without executing project files or installing dependencies."""
    global PYTHON_MODULES
    probe = command(runtime, probe=True)
    try:
        with tempfile.TemporaryDirectory(dir=staging_root(), prefix="david-preflight-") as folder:
            if runtime == "python":
                (Path(folder) / "inventory.py").write_text(INVENTORY, encoding="utf-8")
            result = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", probe],
                                    cwd=folder, capture_output=True, timeout=45)
            lines = result.stdout.splitlines()
            if result.returncode:
                # Show only known runner diagnostics. Raw PowerShell errors include host paths.
                error = result.stderr or b""
                if b"Docker Engine is unavailable" in error:
                    return "Docker Engine is unavailable. Start Docker Desktop."
                if b"Required Docker image is missing" in error:
                    return f"Missing Docker image {universal.IMAGES[runtime]}"
                return f"Universal runner probe failed (exit {result.returncode})"
            if f"Image: {universal.IMAGES[runtime]}".encode() not in lines:
                return f"Runner did not confirm {universal.IMAGES[runtime]}"
            if runtime == "python":
                raw = next((line.split(b" ", 1)[1] for line in lines if line.startswith(b"DAVID_MODULES ")), None)
                PYTHON_MODULES = frozenset(json.loads(raw)) if raw else None
            return ""
    except subprocess.TimeoutExpired:
        return "Universal runner preflight timed out"
    except (OSError, ValueError, subprocess.SubprocessError):
        return "Unable to stage or run the universal runner probe"


def invoke(directory, timeout):
    result = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", command("python")],
                            cwd=directory, stdin=subprocess.DEVNULL, capture_output=True,
                            timeout=timeout + 90)
    lines = [line[13:] for line in result.stdout.splitlines() if line.startswith(b"DAVID_RESULT ")]
    if result.returncode or len(lines) != 1 or b"Image: opensource-python:3.13" not in result.stdout.splitlines():
        raise RuntimeError(f"Universal runner failed or returned no unique result (exit {result.returncode})")
    return json.loads(lines[0])


def execute_native(directory, runtime, edits, argv, remaining, record):
    if (len(argv) != 6 or argv[:2] != ["david-native", runtime] or argv[2] not in ("regression", "full")
            or not plan.SAFE_PATH.fullmatch(argv[3]) or remaining <= 0):
        raise ValueError("Invalid native test plan")
    (directory / "plan").write_bytes(f"{runtime}\n{argv[2]}\n{argv[3]}\n{math.ceil(remaining)}\n".encode())
    manifest = []
    for i, edit in enumerate(edits):
        path = edit["path"]
        if not plan.SAFE_PATH.fullmatch(path) or ".." in path.split("/"):
            raise ValueError("Invalid edit path")
        manifest.append(f"{path} {edit['before'] or 'new'}\n")
        (directory / f"edit{i}").write_bytes(edit["content"].encode())
    (directory / "edits").write_bytes("".join(manifest).encode())
    start = time.monotonic()
    result = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", command(runtime)],
                            cwd=directory, stdin=subprocess.DEVNULL, capture_output=True, timeout=remaining + 90)
    record["seconds"] = round(time.monotonic() - start, 3)
    lines = [line for line in result.stdout.splitlines() if line.startswith(b"DAVID_NATIVE ")]
    if (result.returncode or len(lines) != 1
            or f"Image: {universal.IMAGES[runtime]}".encode() not in result.stdout.splitlines()):
        raise RuntimeError(f"Missing or invalid universal runner response for {runtime}")
    _, code, payload, log = (lines[0].split(b" ") + [b"", b""])[:4]
    report = base64.b64decode(payload, validate=True)
    record.update(excerpt=(report[-1200:] + base64.b64decode(log, validate=True))[-2000:].decode("utf8", "replace"),
                  truncated=len(report) > 1200)
    if int(code) in (124, 137):
        raise TimeoutError("Native suite exceeded its time budget")
    if int(code) in (125, 126, 127) or not report:
        raise RuntimeError(f"{runtime} build or test discovery failed (exit {int(code)})")
    return native.results(runtime, int(code), report, record)


class Snapshot:
    """Only run edits whose canonical byte diff equals the verifier's requested side."""

    def __init__(self, directory, runtime="python"):
        self.runtime = runtime
        self.directory = directory
        self.edits = {b"": []}
        self.bundle = None

    def prepare(self, commit, expected=None):
        from engineering import bundles
        self.bundle = bundles.stage(self.directory, self.runtime, commit)
        if expected and self.bundle != expected:
            raise ValueError("Dependency bundle changed since screening")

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
        if self.runtime != "python":
            return execute_native(self.directory, self.runtime, self.edits[changes], argv, remaining, record)
        config = dict(argv=argv, timeout=remaining, edits=self.edits[changes])
        (self.directory / "check.json").write_bytes(json.dumps(config).encode())
        result = invoke(self.directory, remaining)
        xml = base64.b64decode(result.pop("xml"), validate=True)
        record.update(result)
        if quality:
            if result["returncode"] in (126, 127):
                raise RuntimeError("Quality command unavailable")
            return {}
        # Importing conftest.py can fail before JUnit initialization (pytest exit 4).
        if result["returncode"] in (2, 4):
            if "SyntaxError: multiple exception types must be parenthesized" in result["excerpt"]:
                raise RuntimeError("Pytest collection blocked by unparenthesized exception types")
            missing = re.search(r"ModuleNotFoundError: No module named '([\w.]+)'", result["excerpt"])
            if missing:
                raise RuntimeError(f"Pytest collection blocked by missing Python module {missing[1]}")
        if not xml:
            raise RuntimeError("Missing JUnit report")
        return verification.record_tests(record, xml, result["excerpt"].encode())


@contextmanager
def snapshot(tree, commit, runtime="python"):
    # Git metadata and repository-controlled paths never enter the host staging tree.
    with tempfile.TemporaryDirectory(dir=staging_root(), prefix="david-check-") as folder:
        directory = Path(folder)
        if runtime == "python":
            shutil.copyfile(Path(__file__).with_name("offline_check.py"), directory / "check.py")
        else:
            script = Path(__file__).with_name("native_check.sh").read_text(encoding="utf-8")
            (directory / "check.sh").write_bytes(script.encode())
        with (directory / "source.tar").open("xb") as archive:
            subprocess.run(["git", "-C", str(tree), "archive", "--format=tar", commit],
                           env=runner._git_env(), stdout=archive, timeout=60, check=True)
        yield Snapshot(directory, runtime)
