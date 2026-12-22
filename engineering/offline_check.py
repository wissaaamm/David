"""One-shot Python test driver. Copied into the approved runner's read-only input."""
import base64
import hashlib
import json
import os
import sys
from pathlib import Path
import stat
import subprocess
import tarfile
import tempfile
import time


def run(inputs, work):
    config = json.loads((inputs / "check.json").read_bytes())
    root = work / "tree"
    root.mkdir()
    with tarfile.open(inputs / "source.tar", "r:") as archive:
        for item in archive:
            if not (item.isdir() or item.isreg() or item.issym()):
                raise ValueError("Unsupported member")
            archive.extract(item, root, filter="data")
    for edit in config["edits"]:
        path = root / edit["path"]
        if not path.is_relative_to(root) or path.resolve() != path or not path.parent.is_dir():
            raise ValueError("Unsafe edit path")
        if edit["before"] is None:
            mode = "xb"
        else:
            if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != edit["before"]:
                raise ValueError("Source differs from the pinned blob")
            mode = "wb"
        with path.open(mode) as output:
            output.write(edit["content"].encode())

    env = os.environ.copy()
    if (inputs / "deps.tar").is_file():
        with tarfile.open(inputs / "deps.tar", "r:") as deps:
            for item in deps:
                if not item.isreg() or Path(item.name).parent != Path("python"):
                    raise ValueError("Unexpected wheel bundle member")
                deps.extract(item, work, filter="data")
        wheels = sorted((work / "python").glob("*.whl"))
        if wheels:
            dest = work / "packages"
            subprocess.run([sys.executable, "-I", "-m", "pip", "--isolated", "install", "--no-index",
                            "--no-deps", "--only-binary=:all:", "--no-compile", "--target", str(dest),
                            *map(str, wheels)], cwd=work, stdout=subprocess.DEVNULL, check=True, timeout=30)
            env["PYTHONPATH"] = str(dest) + os.pathsep + env.get("PYTHONPATH", "")
    report = work / "report.xml"
    argv = [arg.replace("{junit}", str(report)) for arg in config["argv"]]
    started = time.monotonic()
    with tempfile.TemporaryFile(dir=work) as log:
        result = subprocess.run(argv, cwd=root, env=env, timeout=config["timeout"], stdin=subprocess.DEVNULL,
                                stdout=log, stderr=subprocess.STDOUT)
        size = log.tell()
        log.seek(max(0, size - 2000))
        tail = log.read(2000)
    xml = b""
    if report.exists() and stat.S_ISREG(report.lstat().st_mode):
        with report.open("rb") as stream:
            xml = stream.read(16 * 1024 * 1024 + 1)
    if len(xml) > 16 * 1024 * 1024:
        raise ValueError("Oversized JUnit report")
    return dict(returncode=result.returncode, seconds=round(time.monotonic() - started, 3),
                excerpt=tail.decode("utf-8", "replace"), truncated=size > len(tail),
                xml=base64.b64encode(xml).decode("ascii"))


if __name__ == "__main__":
    print("DAVID_RESULT " + json.dumps(run(Path("/workspace"), Path("/build"))))
