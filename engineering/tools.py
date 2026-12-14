"""Small JSON tool surface over one assigned offline session."""

import difflib
import io
import re
import subprocess
import tarfile
from dataclasses import asdict

from engineering.sandbox import MAX_OUTPUT

# Ignore only dependency/build trees at the project root.
EXCLUDED = (".git", "vendor", "node_modules", ".venv", ".pytest_cache", "__pycache__",
            ".phpunit.cache", ".phpunit.result.cache")
MAX_TREE = 96 * 1024 * 1024
MAX_TEXT = 256 * 1024


def _path(path):
    if (not isinstance(path, str) or not path or re.search(r'[\x00-\x1f\\:"]', path)
            or any(part.lower() in ("", ".", "..", ".git") for part in path.split("/"))
            or path.split("/")[0] in EXCLUDED):
        raise ValueError("Expected a relative project file path")
    return "./" + path


def _ok(result):
    if result.truncated or result.returncode:
        raise RuntimeError(f"Tool failed ({result.returncode}): {result.output[:300]!r}")
    return result.output


def _text(data):
    if len(data) > MAX_TEXT or b"\0" in data:
        raise ValueError("Expected a UTF-8 text file of at most 256 KiB")
    return data.decode("utf-8")


def _tree(session):
    # Never extract untrusted paths onto the host. The baseline stays outside the agent.
    command = ["tar", "--hard-dereference", *(f"--exclude=./{p}" for p in EXCLUDED),
               "-cf", "-", "."]
    raw = _ok(session._execute(command, 45, subprocess.DEVNULL, limit=MAX_TREE))
    files = {}
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:") as archive:
        for item in archive:
            if item.isdir():
                continue
            if not item.name.startswith("./") or len(files) >= 50000:
                raise ValueError("Invalid or excessive snapshot entries")
            name = item.name[2:]
            if name in files or item.size > len(raw) or item.issparse():
                raise ValueError("Invalid snapshot entry")
            if item.isreg():
                files[name] = ("100755" if item.mode & 0o111 else "100644",
                               archive.extractfile(item).read())
            elif item.issym():
                files[name] = ("120000", item.linkname.encode())
            else:
                raise ValueError("Special files are unsupported")
    return files


def _change(path, old, new):
    _path(path)
    if any(entry and entry[0] == "120000" for entry in (old, new)):
        raise ValueError("Symlink changes are unsupported")
    yield f"diff --git a/{path} b/{path}\n"
    if old is None:
        yield f"new file mode {new[0]}\n"
    elif new is None:
        yield f"deleted file mode {old[0]}\n"
    elif old[0] != new[0]:
        yield f"old mode {old[0]}\nnew mode {new[0]}\n"
    before = _text(old[1]) if old else ""
    after = _text(new[1]) if new else ""
    for line in difflib.unified_diff(
        io.StringIO(before).readlines(), io.StringIO(after).readlines(),
        f"a/{path}" if old else "/dev/null", f"b/{path}" if new else "/dev/null",
    ):
        yield line if line.endswith("\n") else line + "\n\\ No newline at end of file\n"


# Check every parent inside the container, including dangling symlinks.
_CHECK = """
p="$1"
while [ "$p" != . ]; do
    test ! -L "$p"
    p=$(dirname -- "$p")
done
"""


class AgentTools:
    def __init__(self, session):
        self._session = session
        self._baseline = _tree(session)

    def list_files(self, prefix="", offset=0, limit=200):
        if not isinstance(prefix, str) or not 1 <= limit <= 500 or offset < 0:
            raise ValueError("Invalid file page")
        args = ["find", ".", "(", "-false"]
        for path in EXCLUDED:
            args.extend(["-o", "-path", "./" + path])
        args.extend([")", "-prune", "-o", "-type", "f", "-print0"])
        data = _ok(self._session._execute(args, 20, subprocess.DEVNULL, limit=8*MAX_OUTPUT))
        names = sorted(p[2:] for p in data.decode().split("\0") if p[2:].startswith(prefix) and p)
        return {"total": len(names), "files": names[offset:offset+limit]}

    def read_file(self, path, start=1, end=None):
        if start < 1 or (end is not None and end < start):
            raise ValueError("Invalid line range")
        data = _ok(self._session.run_command(
            ["sh", "-ec", _CHECK + 'test -f "$1" && cat -- "$1"', "read", _path(path)]))
        return "".join(io.StringIO(_text(data)).readlines()[start-1:end])

    def edit_file(self, path, content, *, expected=None):
        """Replace a whole text file or create it. Optional expected guards stale edits."""
        target = _path(path)
        if not isinstance(content, str):
            raise ValueError("Expected text content")
        data = content.encode("utf-8")
        _text(data)
        if expected is not None and self.read_file(path) != expected:
            raise ValueError("The file changed since it was read")
        script = _CHECK + """
test ! -e "$1" || test -f "$1"
mkdir -p -- "$(dirname -- "$1")"
tmp=$(mktemp -- "$(dirname -- "$1")/.david-XXXXXXXX")
cat > "$tmp"
if test -f "$1"; then chmod --reference="$1" "$tmp"; else chmod 644 "$tmp"; fi
mv -fT -- "$tmp" "$1"
"""
        _ok(self._session._input(["sh", "-ec", script, "edit", target], data))
        return {"path": path, "bytes": len(data)}

    def run_command(self, argv, timeout=60):
        result = self._session.run_command(argv, timeout=timeout)
        return asdict(result) | {"output": result.output.decode("utf-8", "replace")}

    def get_diff(self):
        current = _tree(self._session)
        patch = bytearray()
        for path in sorted(self._baseline.keys() | current.keys()):
            old, new = self._baseline.get(path), current.get(path)
            if old != new:
                for line in _change(path, old, new):
                    patch.extend(line.encode())
                    if len(patch) > MAX_OUTPUT:
                        raise ValueError("Patch exceeds 1 MiB")
        return patch.decode()

    def call(self, name, arguments):
        tools = {"list_files": self.list_files, "read_file": self.read_file,
                 "edit_file": self.edit_file, "run_command": self.run_command,
                 "get_diff": self.get_diff}
        if name not in tools or not isinstance(arguments, dict):
            raise ValueError("Invalid tool request")
        return tools[name](**arguments)
