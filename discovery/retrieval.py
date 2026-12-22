"""Bounded lexical retrieval over a pinned, bare Git tree. Never import upstream code."""

from collections import defaultdict
from dataclasses import dataclass
import hashlib
import json
from pathlib import PurePosixPath
import re
import subprocess

from discovery import leads
from engineering import plan
from evaluate.inspection import BareSource

MAX_FILES = 2400
MAX_BYTES = 16 * 1024 * 1024
MAX_BLOB = 600_000
MAX_LINES = 400_000
FRAME = re.compile(r'([\w./-]+\.\w+)(?::|#L|["\x27],\s*line\s+|\()(\d{1,7})\b')
CALL = re.compile(r"\b([A-Za-z_]\w{2,})\s*\(")
LITERAL = re.compile(r"""["\x27\x60]([^"\x27\x60\n]{14,160})["\x27\x60]""")
GENERATED = re.compile(r"generated (?:file|by)|do not edit", re.I)
COMMENT = re.compile(r"^\s*(?://|#|/\*|\*)")
GO_NON_CODE = re.compile(r"""//[^\n]*|/\*[\s\S]*?(?:\*/|\Z)|\x60[^\x60]*(?:\x60|\Z)|"(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])*'""")


PY_NON_CODE = re.compile(r"""#[^\n]*|"{3}[\s\S]*?(?:"{3}|\Z)|'{3}[\s\S]*?(?:'{3}|\Z)|"(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])*'""")


def test_code(path, lines):
    """Mask strings and comments for call lookup only. Retain the original line numbers."""
    pattern = PY_NON_CODE if path.endswith(".py") else GO_NON_CODE
    text = pattern.sub(lambda m: " " + "\n" * m[0].count("\n"), "\n".join(lines))
    return text.split("\n")


class DiscoverySource(BareSource):
    # Fetch small blobs once instead of spawning a network request for each source file.
    blob_filter = f"blob:limit={MAX_BLOB + 1}"

    def batch(self, flag, ids):
        command = ["git", "--no-lazy-fetch", "-C", str(self.directory), "cat-file", flag]
        result = subprocess.run(command, env=self.env, input=("\n".join(ids) + "\n").encode("ascii"),
                                capture_output=True, timeout=120)
        if result.returncode:
            raise OSError("Unable to read the pinned Git objects")
        return result.stdout

    def blobs(self, paths):
        ids = [self.files[p] for p in paths]
        if not ids:
            return
        if not all(re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", oid) for oid in ids):
            raise ValueError("Invalid Git object ID")
        sizes = self.batch("--batch-check", ids).splitlines()
        selected = []
        remaining = MAX_BYTES
        for path, oid, header in zip(paths, ids, sizes, strict=True):
            fields = header.split()
            if len(fields) != 3 or fields[:2] != [oid.encode(), b"blob"]:
                continue
            size = int(fields[2])
            if 0 < size <= min(remaining, MAX_BLOB):
                remaining -= size
                selected.append((path, oid, size))
        if not selected:
            return
        data = self.batch("--batch", [oid for _, oid, _ in selected])
        offset = 0
        for path, oid, size in selected:
            header = f"{oid} blob {size}\n".encode()
            if not data.startswith(header, offset):
                raise ValueError("Unexpected Git object header")
            start = offset + len(header)
            offset = start + size + 1
            if data[offset-1:offset] != b"\n":
                raise ValueError("Incomplete Git object")
            yield path, data[start:offset-1]


def read_files(source, paths):
    if isinstance(source, DiscoverySource):
        yield from source.blobs(paths)
        return
    # The excerpt interface also supports offline fixtures and other read-only sources.
    for path in paths:
        lines = []
        for start in range(1, MAX_LINES, 120):
            chunk = source.excerpt(path, start, start + 119).get("lines", [])
            lines.extend(chunk)
            if len(chunk) < 120:
                break
        yield path, "\n".join(lines).encode()


def definitions(path, lines):
    """Use declaration and block boundaries, never an arbitrary first-N-line cutoff."""
    cpp = leads.EXTENSIONS.get(PurePosixPath(path).suffix) == "C/C++"
    starts = []
    for i, line in enumerate(lines):
        if COMMENT.match(line):
            continue
        # C and C++ commonly put the opening brace on the following line.
        if cpp and "(" in line and i+1 < len(lines) and lines[i+1].strip() == "{":
            line = re.sub(r"\s+(?:override|final|noexcept)\s*$", "", line) + " {"
        if name := leads.declaration(line, path):
            starts.append((i, name))
    out = []
    for index, (start, name) in enumerate(starts):
        end = starts[index+1][0] if index+1 < len(starts) else len(lines)
        indent = len(lines[start]) - len(lines[start].lstrip())
        if path.endswith(".py"):
            for i in range(start+1, end):
                line = lines[i]
                if line.strip() and len(line)-len(line.lstrip()) <= indent and not line.strip().startswith(")"):
                    end = i
                    break
        else:
            depth = 0
            for i in range(start, end):
                code = re.sub(r'"(?:\\.|[^"\\])*"|//.*', "", lines[i])
                depth += code.count("{") - code.count("}")
                if depth <= 0 and "}" in code:
                    end = i+1
                    break
        out.append([start, end, name])
    return out


def symbols(files, repo, commit, cache):
    # One replaceable metadata file per repository. No serialized executable objects or source bodies.
    key = hashlib.sha256(json.dumps([3, commit, sorted(files)]).encode()).hexdigest()
    if cache is not None:
        path = cache / (hashlib.sha256(repo.casefold().encode()).hexdigest() + ".json")
        try:
            saved = json.loads(path.read_text(encoding="utf-8"))
            defs = saved["definitions"]
            if (saved["key"] == key and defs.keys() == files.keys() and
                    all(isinstance(name, str) and type(a) is int and type(b) is int and 0 <= a < b <= len(files[p])
                        for p, items in defs.items() for a, b, name in items)):
                return defs, True
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            pass
    defs = {p: definitions(p, lines) for p, lines in files.items()}
    if cache is not None:
        try:
            cache.mkdir(parents=True, exist_ok=True)
            temp = path.with_suffix(".tmp")
            temp.write_text(json.dumps(dict(key=key, definitions=defs)), encoding="utf-8")
            temp.replace(path)
        except OSError:
            pass  # The in-memory index remains usable on a read-only workspace.
    return defs, False


def build(source, repo, issues, changed, cache=None):
    paths, tests = leads.source_paths(source, issues, changed, limit=None)
    # Prioritize issue-related files, then interleave implementation and test paths.
    wanted = paths[:leads.MAX_FILES]
    rest = paths[leads.MAX_FILES:]
    for i in range(0, min(MAX_FILES, max(len(rest), len(tests)*3)), 3):
        wanted.extend(rest[i:i+3])
        wanted.extend(tests[i//3:i//3+1])
    wanted = [p for p in wanted if BareSource.safe_path(p)][:MAX_FILES]
    files, checks = {}, {}
    budget, left = MAX_BYTES, MAX_LINES
    for path, data in read_files(source, wanted):
        if not data or len(data) > min(MAX_BLOB, budget) or b"\0" in data:
            continue
        lines = [line[:300] for line in data.decode("utf-8", "replace").split("\n")]
        if len(lines) > left or GENERATED.search("\n".join(lines[:6])):
            continue
        left -= len(lines)
        budget -= len(data)
        (checks if leads.is_test(path) else files)[path] = lines
    defs, cached = symbols(files, repo, source.commit, cache)
    sample = {p: files[p][:leads.MAX_LINES] for p in paths[:leads.MAX_FILES] if p in files}
    # Independent leads retain the original filename pairing even when a test body
    # was outside the read budget. Issue matching can also use direct calls.
    index = Index(files, checks, defs, cached)
    if any(p.endswith(".py") for p in checks):
        index.pytest_patterns = plan.pytest_patterns(
            source.files, lambda name: dict(read_files(source, [name])).get(name))
    return index, sample, [p for p in tests if BareSource.safe_path(p)]


@dataclass
class Match:
    path: str
    line: int
    symbol: str
    confidence: str
    reason: str
    excerpt: str
    test: str
    callers: list
    callees: list


def excerpt(lines, start, end, focus):
    """Keep the contract, branch and its fall-through together when they fit."""
    first = start
    while first > max(0, start - 4) and COMMENT.match(lines[first-1]):
        first -= 1
    if end - first <= 48:
        whole = "\n".join(lines[first:end])
        if len(whole) <= 1200:
            return whole
    if focus == start:
        docs = "\n".join(lines[first:start])[-200:]
        body = "\n".join(lines[start:min(end, start+24)])[:990]
        return docs + "\n" + body if docs else body
    heading = "\n".join(lines[first:start+1])[-300:]
    before = "\n".join(lines[max(start+1, focus-5):focus])[-160:]
    branch = "\n".join(lines[focus:min(end, focus+18)])[:720]
    return "\n".join([heading, "…", before, branch])


def definition_excerpt(lines, start, end):
    """Keep late contract rules when a long example separates them from the signature."""
    first = start
    while first > max(0, start-4) and COMMENT.match(lines[first-1]):
        first -= 1
    head = lines[first:start]
    body = lines[start:min(start+96, end)]
    if len(body) > 25:
        # Skip doctest blocks including their output, up to the blank separator.
        compact = []
        example = False
        for line in body:
            if not line.strip():
                example = False
                continue
            example |= line.lstrip().startswith(">>>")
            if not example:
                compact.append(line)
        body = compact
        if len(body) > 25:
            body = body[:18] + ["..."] + body[-7:]
    return "\n".join(s[:200] for s in [*head, *body])[:1800]


def contract_references(index, path, symbol, claim):
    """Resolve explicit call examples against unique definitions in the pinned index."""
    language = leads.EXTENSIONS[PurePosixPath(path).suffix]
    results = []
    names = CALL.findall(claim) + re.findall(r":(?:func|meth):\x60(?:~?[\w.]+\.)?(\w+)\x60", claim)
    for name in dict.fromkeys(names):
        if name == symbol or name.lower() in leads.GENERIC:
            continue
        targets = [(p, a, b) for p, a, b in index.by_name.get(name, ())
                   if leads.EXTENSIONS[PurePosixPath(p).suffix] == language
                   and (language != "Go" or PurePosixPath(p).parent == PurePosixPath(path).parent)]
        if len(targets) != 1:
            continue
        p, a, b = targets[0]
        text = definition_excerpt(index.files[p], a, b)
        if not leads.SECURITY_ISSUE.search(p + "\n" + text):
            results.append(dict(symbol=name, path=p, line=a+1, excerpt=text))
        if len(results) == 2:
            break
    return results


class Index:
    def __init__(self, files, tests, defs, cached):
        self.pytest_patterns = ()
        self.files, self.tests, self.defs, self.cached = files, tests, defs, cached
        self.by_name = defaultdict(list)
        for path, items in defs.items():
            for start, end, name in items:
                self.by_name[name].append((path, start, end))

    def match(self, issue):
        title = issue["title"]
        text = title + "\n" + issue["body"][:24000]
        normalized = text.replace("\\", "/")
        frames = [(p, int(n)-1) for p, n in FRAME.findall(normalized)]
        refs = set(CALL.findall(text)) | set(re.findall(r"\x60(?:[\w.]+[.:])?(\w{3,})\x60", text))
        identifiers = set(re.findall(r"\b[A-Za-z_]\w{2,}\b", text))
        title_words = leads.words(title)
        title_calls = set(CALL.findall(title))
        hints = leads.terms(title)
        matches = []
        for path, items in self.defs.items():
            lines = self.files[path]
            explicit = path in normalized and re.search(r"(?<![\w.-])"+re.escape(path)+r"(?![\w.-])", normalized)
            component = hints & leads.terms(str(PurePosixPath(path).with_suffix("")))
            trace = [n for p, n in frames if p == path or p.endswith("/"+path) or
                     ("/" not in p and path.endswith("/"+p))]
            for start, end, name in items:
                focus = next((n for n in trace if start <= n < end), None)
                if focus is not None:
                    score, reason = 100, "Stack frame"
                else:
                    focus = self.error_line(lines, start, end, text)
                    if focus is not None:
                        score, reason = 85, "Matching string literal"
                    elif name.lower() in leads.GENERIC and not (name in refs and (explicit or component)):
                        continue
                    elif name in refs:
                        score, reason = 75, "Explicit symbol"
                    elif name.lower() in title_words and (name in identifiers or component):
                        score, reason = 60, "Named in title"
                    elif len(name) >= 6 and name in identifiers and (component or explicit or
                            "_" in name or any(c.isupper() for c in name[1:])):
                        score, reason = 55, "Identifier in report"
                    elif len(leads.terms(name) & hints) >= 2 and (explicit or component):
                        score, reason = 45, "Component and identifier terms"
                    else:
                        continue
                score += 10 * bool(explicit) + min(3, len(component)) + 3 * (name in refs)
                # Reproductions often call several APIs. Prefer the one explicitly
                # invoked in the title, never overriding a stack frame.
                if name in refs and name in title_calls:
                    score += 4
                matches.append((score, path, start, end, name, focus, reason))
        if not matches:
            return None
        matches.sort(key=lambda item: -item[0])
        score, path, start, end, name, focus, reason = matches[0]
        if len(matches) > 1 and matches[1][0] == score:
            return None
        callers, callees, test = self.related(path, name, start, end)
        return Match(path, start+1, name, "high" if score >= 75 else "medium", reason,
                     excerpt(self.files[path], start, end, focus or start), test, callers, callees)

    @staticmethod
    def error_line(lines, start, end, text):
        for i in range(start, end):
            line = lines[i]
            if COMMENT.match(line):
                continue
            for literal in LITERAL.findall(line):
                # Package paths and URLs often identify the affected version in
                # a report. They are not diagnostics from the failing function.
                if "/" in literal and not any(c.isspace() for c in literal):
                    continue
                if len(leads.words(literal)) >= 2 and literal in text:
                    return i

    def related(self, path, name, start, end):
        src = PurePosixPath(path)
        def compatible(p):
            other = PurePosixPath(p)
            return (leads.EXTENSIONS[other.suffix] == leads.EXTENSIONS[src.suffix] and
                    (src.suffix != ".go" or src.parent == other.parent))

        calls = set(CALL.findall("\n".join(test_code(path, self.files[path][start:end])))) - {name}
        callees = []
        for call in sorted(calls):
            targets = [(p, i) for p, i, _ in self.by_name.get(call, []) if compatible(p)]
            if len(targets) == 1:
                p, i = targets[0]
                callees.append(f"{call} {p}:{i+1}")
        pattern = re.compile(r"\b"+re.escape(name)+r"\s*\(")
        callers = []
        if len([p for p, _, _ in self.by_name[name] if compatible(p)]) == 1:
            for p, items in self.defs.items():
                if not compatible(p):
                    continue
                if not any(name in line for line in self.files[p]):
                    continue
                code = test_code(p, self.files[p])
                for a, b, caller in items:
                    if caller != name and any(pattern.search(line) for line in code[a:b]):
                        callers.append(f"{caller} {p}:{a+1}")
                        if len(callers) == 2:
                            break
                if len(callers) == 2:
                    break
        direct = [p for p, lines in self.tests.items() if compatible(p)
                  and any(pattern.search(line) and leads.declaration(line, p) != name
                          for line in test_code(p, lines))]
        test = leads.test_for(path, direct) or (direct[0] if len(direct) == 1 else "")
        return callers, callees[:2], test or leads.test_for(path, self.tests)
