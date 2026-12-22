"""Cheap, bounded opportunity signals. A lead is never an engineering assignment."""

from collections import Counter
from dataclasses import asdict, dataclass
from pathlib import PurePosixPath
import re

from engineering.universal import runtime_for
from evaluate.github_evidence import ERROR, REPRO, SECURITY_ISSUE, availability, likely_bug
from evaluate.inspection import IGNORED_PATHS

LANGUAGES = {
    "C/C++": "c h cpp cc cxx hpp hxx hh", "Go": "go", "Java": "java",
    "JavaScript/TypeScript": "js jsx ts tsx mjs cjs mts cts", "PHP": "php",
    "Python": "py", "Rust": "rs",
}
EXTENSIONS = {"." + ext: lang for lang, extensions in LANGUAGES.items() for ext in extensions.split()}
FEATURE = re.compile(r"\b(feature|enhancement|proposal|help wanted|support for|please add|implement)\b", re.I)
PERF = re.compile(r"\b(performance|slow|allocations?|quadratic|optimi[sz]\w*|bottleneck)\b", re.I)
ENDORSE = re.compile(r"\b(PRs? welcome|would accept|please (?:add|implement)|happy to (?:review|accept)|"
                     r"pull requests? welcome|let['’]s (?:add|implement))\b", re.I)
MARKER = re.compile(r"\b(TODO|FIXME)\b(?:\s*\(@?[\w.-]+\))?[:\s-]*(.*)", re.I)
GO_FUNC = re.compile(r"^\s*func\s+(?:\([^)]*\)\s*)?(\w+)\s*[\[(]")
LOOP = re.compile(r"\b(?:for|foreach|while)\b|\.forEach\s*\(")
COST = re.compile(r"\b([sS]plit|[jJ]oin|compile|MustCompile|toArray|to_vec|clone|array_merge|"
                  r"array_slice|explode|implode|substr|substring|replaceAll|toString|"
                  r"regexp\.Match(?:String|Reader)?|re\.compile|Regex::new|Pattern\.compile|"
                  r"fmt\.Sprintf|bytes\.Buffer|strings\.NewReplacer|json\.Marshal)\s*\(")
SYMBOL = re.compile(
    r"^\s*(?:(?:export|default|public|protected|private|static|async|pub)\s+)*"
    r"(?:(?:def|function|fn|func)\s+(?:\([^)]*\)\s*)?(\w+)\s*(?:\(|<|\[)|"
    r"(?:const|let|var)\s+(\w+)\s*=\s*(?:async\s+)?(?:<[^;>]*>\s*)?"
    r"(?:\w+|\([^;]*\)(?:\s*:\s*[^;=]+)?)\s*=>|"
    r"(?:[\w:<>,*&\[\]]+\s+)*(\w+)\s*\([^;{}]*\)\s*(?:const\s*)?\{)")
GENERIC = {"start", "stop", "reset", "get", "set", "run", "close", "open", "init", "main",
           "create", "update", "read", "write", "mode", "process", "handle", "new", "build", "parse"}
CONTROL = re.compile(r"^\s*(?:if|else|for|while|switch|match|return|catch|throw|defer|try)\b")
EXISTING_WORK = re.compile(
    r"\b(?:already\s+)?(?:opened|submitted|created|sent|raised)\s+(?:a |an |the |my )?"
    r"(?:prs?|pull requests?)\b|\b(?:prs?|pull requests?) (?:already |currently )?(?:exists?|is open|are open)\b"
    r"|github\.com/[\w.-]+/[\w.-]+/pull/\d+\b", re.I)
DUPLICATE_CHECK = re.compile(r"\b(\w+(?:\.\w+)*\s*(?:==|!=|>=|<=)\s*(?:\w+|\d+))\s*"
                             r"(?:&&|\|\||\band\b|\bor\b)\s*\1\b")
SLICE_UNPACK = re.compile(r"\.unpack\([^)]*\w+\[[^]]*:[^]]*\]")
STOP = {"this", "with", "from", "when", "test", "tests", "that", "have", "would", "should",
        "could", "using", "support", "feature", "please", "request", "return", "function",
        "class", "import", "public", "string", "implementation", "there", "value", "method"}
MAX_FILES = 12
MAX_LINES = 480
FAILURE = re.compile(r"\b(?:wrong|incorrect|regression|crash(?:es|ed)?|panic|corrupt\w*|"
                     r"fails?|hangs?|loses?|drops?|silently|unexpected|instead of|misread|"
                     r"ignored?|ignores|stale|broken|actual\s*:|does(?:n't| not) work)\b", re.I)
MEASUREMENT = re.compile(r"\b\d+(?:\.\d+)?\s*(?:[numµ]?s/op|allocs/op|B/op|ms|seconds?|"
                         r"[kmgt]i?b|ops/s|x slower)\b", re.I)
REGEX_WORK = re.compile(r"\b(?:regexp\.(?:Match(?:String|Reader)?|MustCompile|Compile)|"
                        r"Pattern\.compile|Regex::new|re\.compile)\s*\(")


def terms(text):
    """Separate camel case, snake case and path components for retrieval only."""
    return words(re.sub(r"([a-z])([A-Z])", r"\1 \2", text.replace("_", " "))) - GENERIC


def words(text):
    return set(re.findall(r"[a-z][a-z0-9_]{3,}", text.lower())) - STOP


def issue_kind(item):
    labels = " ".join(label["name"] for label in item["labels"]["nodes"])
    text = item["title"] + " " + labels
    if (SECURITY_ISSUE.search(text + " " + (item.get("body") or ""))
            or item["labels"]["pageInfo"]["hasNextPage"]
            or re.search(r"\b(duplicate|wontfix|invalid|documentation)\b", labels, re.I)):
        return None
    bug = likely_bug(item)
    if PERF.search(text) and not (FAILURE.search(item["title"]) and
                                  (bug or re.search(r"\bbugs?\b", labels, re.I))):
        return "performance"
    if re.search(r"\bbugs?\b", labels, re.I) or bug:
        return "bug"
    if FEATURE.search(text):
        return "feature"


def failure_signals(title, body):
    text = title + "\n" + body
    failure = bool(FAILURE.search(text) or ERROR.search(text))
    example = bool(REPRO.search(body) or re.search(r"\b(?:actual|expected)\s*:\s*\S", body, re.I))
    return int(failure) + int(example)


def discussion_priority(candidate):
    kind, item = candidate
    body = (item.get("body") or "")[:6000]
    # Stable ties preserve GitHub's recency order within the six-discussion budget.
    return (bool(item["assignees"]["totalCount"]), kind != "bug",
            -failure_signals(item["title"], body) if kind == "bug" else 0)


def performance_evidence(row):
    """Require more than a library call near a loop before spending a review slot."""
    text = row["evidence"]
    if row["number"]:
        return bool(MEASUREMENT.search(row["title"] + " " + text))
    if SLICE_UNPACK.search(text) or REGEX_WORK.search(text):
        return True
    # Materializing a list before a short circuit can waste work even on small inputs.
    if row["path"].endswith(".py") and re.search(r"\bin\s+\[.+\bfor\b.+\]", text):
        return "break" in row["excerpt"] or "return " in text
    # Rebuilding an entire collection each iteration is distinct from joining file paths.
    match = re.search(r"for len\((\w+)\).*?strings\.Join\((\w+),", text)
    return bool(match and match[1] == match[2])


def is_test(path):
    return bool(re.search(r"(^|/)(tests?|__tests__|spec|benches|benchmarks?)/|"
                          r"(^|/)(test_|bench_)|(?:[._](test|spec|bench)|Test)\.", path))


def source_paths(source, issues, changed, *, limit=MAX_FILES):
    hints, references = set(), set()
    for _, issue in issues:
        hints.update(terms(issue["title"]))
        references.update(re.findall(r"[\w./-]+\.\w+\b", issue["body"]))
    paths = [p for p in source.files if PurePosixPath(p).suffix in EXTENSIONS
             and not IGNORED_PATHS.intersection(p.lower().split("/"))
             and not p.endswith((".min.js", ".d.ts", ".pb.go", "_generated.go"))]
    tests = sorted(p for p in paths if is_test(p))
    paired = {test_stem(p) for p in tests}

    def rank(path):
        name = PurePosixPath(path).stem.lower()
        mentioned = path in references or PurePosixPath(path).name in references
        overlap = len(terms(str(PurePosixPath(path).with_suffix(""))) & hints)
        return (not mentioned, -min(3, overlap), path not in changed,
                name not in paired and name + "s" not in paired, path.count("/"), path)
    # Interleave equally relevant directories instead of exhausting the cap in one package.
    visits = Counter()
    ranked = []
    for path in sorted((p for p in paths if not is_test(p)), key=rank):
        directory = PurePosixPath(path).parent
        priority = rank(path)
        ranked.append((*priority[:4], visits[directory], *priority[4:]))
        visits[directory] += 1
    return [r[-1] for r in sorted(ranked)[:limit]], tests


def test_stem(path):
    if path.endswith(".py") and {"test", "tests"}.intersection(PurePosixPath(path).parts[:-1]):
        return re.sub(r"^test_?|_test$", "", PurePosixPath(path).stem.lower())
    return re.sub(r"^(test|bench)_|[_.]?(test|spec|bench)$", "", PurePosixPath(path).stem.lower())


def read_windows(source, paths):
    windows = {}
    for path in paths:
        lines = []
        for start in range(1, MAX_LINES, 120):
            chunk = source.excerpt(path, start, start + 119).get("lines", [])
            lines.extend(chunk)
            if len(chunk) < 120:
                break
        if lines and not re.search(r"generated (?:file|by)|do not edit", "\n".join(lines[:6]), re.I):
            windows[path] = lines
    return windows


@dataclass
class Lead:
    repo: str
    commit: str
    kind: str
    title: str
    path: str = ""
    line: int = 0
    symbol: str = ""
    number: int = 0
    evidence: str = ""
    check: str = ""
    endorsement: str = ""
    hold: str = ""
    updated: str = ""
    excerpt: str = ""
    match: dict | None = None

    def record(self):
        language = EXTENSIONS.get(PurePosixPath(self.path).suffix, "Unknown")
        missing = [name for name, value in (("concrete behavior or cost", self.evidence),
                   ("source location", self.path and self.line), ("verification plan", self.check)) if not value]
        status = "HELD" if self.hold else "INCOMPLETE" if missing else "ELIGIBLE"
        # Estimates only. A request spanning several components needs closer inspection.
        broad = re.search(r"\b(redesign|rewrite|migration|refactor|architecture|breaking change)\b",
                          self.title + " " + self.evidence, re.I)
        difficulty = "Unknown" if not self.path else "High" if broad else "Low" if self.symbol and self.check else "Medium"
        reasons = {"evidence": 25 if self.evidence and self.path else 10 if self.evidence else 0,
                   "testability": 10 if self.check else 0,
                   "scope": {"Low": 20, "Medium": 12, "High": 3, "Unknown": 0}[difficulty],
                   "impact": 25 if self.kind in ("bug", "correctness") else 20 if self.kind == "performance" else 15,
                   "demand": 20 if self.endorsement else 10 if self.number else 0}
        key = f"issue:{self.number}" if self.number else f"{self.kind}:{self.path}:{self.symbol or self.title}"
        fields = asdict(self)
        if self.match is None:
            fields.pop("match")
        return dict(fields, key=self.repo.lower() + "/" + key, language=language,
                    automatic=runtime_for(dict(path=self.path, language=language)) is not None, status=status, missing=missing,
                    difficulty=difficulty, reasons=reasons, score=sum(reasons.values()))


def declaration(line, path=""):
    if path.endswith(".go"):
        # A named Go function starts with func. A callback type in a multiline
        # result list must not replace the enclosing declaration.
        match = GO_FUNC.match(line)
        return match[1] if match else ""
    if CONTROL.match(line):
        return ""
    found = SYMBOL.match(line)
    if found:
        name = found[1] or found[2] or found[3]
        if name not in {"if", "for", "switch", "while", "catch", "match"}:
            return name
    return ""


def test_for(path, tests):
    stem = PurePosixPath(path).stem.lower()
    if stem == "__init__":
        return ""
    src = PurePosixPath(path)
    matches = []
    for p in tests:
        target = PurePosixPath(p)
        if test_stem(p) not in (stem, stem + "s") or EXTENSIONS[target.suffix] != EXTENSIONS[src.suffix]:
            continue
        local = target.parent == src.parent
        # Mirror common src/... and tests/... trees, never borrow a sibling Go package's tests.
        components = set(target.parts[:-1]) - {"tests", "test", "spec", "src", "java", "__tests__"}
        if not local and (src.suffix == ".go" or not components.issubset(src.parts[:-1])):
            continue
        matches.append(((local, test_stem(p) == stem, len(components)), p))
    matches.sort(reverse=True)
    if not matches or len(matches) > 1 and matches[0][0] == matches[1][0]:
        return ""
    return matches[0][1]


def locate(issue, windows):
    """Require an explicit implementation reference or a matching identifier."""
    text = issue["title"] + "\n" + issue["body"]
    identifiers = set(re.findall(r"\b[a-zA-Z_]\w{2,}\b", text))
    title = words(issue["title"])
    refs = set(re.findall(r"\b(\w{3,})(?=\s*\()|\x60(\w{3,})\x60", text))
    refs = {a or b for a, b in refs}
    hints = terms(issue["title"])
    matches = []
    for path, lines in windows.items():
        explicit = bool(re.search(r"(?<![\w.-])" + re.escape(path) + r"(?![\w.-])", text))
        component = terms(str(PurePosixPath(path).with_suffix(""))) & hints
        for index, line in enumerate(lines, 1):
            symbol = declaration(line, path)
            if not symbol:
                continue
            exact = symbol in refs
            if symbol.lower() in GENERIC and not (exact and (explicit or component)):
                continue
            overlap = terms(symbol) & hints
            strength = (6 if exact else 4 if symbol.lower() in title else
                        3 if symbol in identifiers and len(symbol) >= 6 else 0)
            if not strength and len(overlap) < 2:
                continue
            strength += 5 * explicit + len(component) + len(overlap)
            matches.append((strength, path, index, symbol))
    matches.sort(reverse=True)
    if not matches or len(matches) > 1 and matches[0][0] == matches[1][0]:
        return "", 0, ""
    return matches[0][1:]


def issue_lead(repo, commit, kind, issue, windows, tests, *, index=None):
    hit = index.match(issue) if index is not None else None
    if index is None:
        path, line, symbol = locate(issue, windows)
    else:
        path, line, symbol = (hit.path, hit.line, hit.symbol) if hit else ("", 0, "")
    endorsement = next((c["url"] for c in issue["comments"]
                        if c["authorAssociation"] in {"OWNER", "MEMBER", "COLLABORATOR"}
                        and ENDORSE.search(c["body"]) and not re.search(r"\b(no|not|never)\b", c["body"], re.I)), "")
    hold = availability(issue)
    if issue["older_context_omitted"]:
        hold = hold or "Incomplete discussion or PR history"
    body = issue["body"].strip()
    evidence = body[:420] if len(words(body)) >= 3 and re.search(
        r"\b(?:should|must|expected|actual|return|add|support|allow|fails?|incorrect|slow|allocations?)\b",
        body, re.I) else ""
    test = hit.test if hit else test_for(path, tests) if path else ""
    expected = re.search(r"\b(?:expected(?: result| behaviou?r| output)?|should|must)\b"
                         r"[*_: \t-]*\s+([^\s#*][^\n]{0,149})", body, re.I)
    check = ""
    if expected and path and kind != "performance":
        check = f"{test or symbol} — check {expected[1]}"
    elif test and kind == "performance":
        check = f"Match results in {test} and compare runtime for {symbol}"
    details = None
    if hit:
        details = dict(confidence=hit.confidence, reason=hit.reason, callers=hit.callers,
                       callees=hit.callees, test=hit.test)
    return Lead(repo, commit, kind, issue["title"][:180], path, line, symbol, issue["number"],
                evidence, check, endorsement, hold, issue["updated_at"],
                hit.excerpt if hit else "\n".join(windows[path][line-1:line+4])[:480] if path else "", details)


def source_leads(repo, commit, windows, tests):
    for path, lines in windows.items():
        symbol = ""
        loop = 0
        test = test_for(path, tests)
        for i, line in enumerate(lines, 1):
            name = declaration(line, path)
            if name:
                symbol, loop = name, 0
            comment = line.lstrip().startswith(("//", "#", "*", "/*"))
            if loop and line.strip() and not comment and (
                line.lstrip().startswith("}") or (path.endswith(".py") and
                len(line) - len(line.lstrip()) <= len(lines[loop-1]) - len(lines[loop-1].lstrip()))
            ):
                loop = 0
            if LOOP.search(line) and not comment:
                loop = i
            if SECURITY_ISSUE.search(line):
                continue
            marker = MARKER.search(line)
            if marker and comment:
                task = marker[2].strip()
                context = lines[max(0, i-2):i+5]
                # A short TODO can still pinpoint an explicitly ignored context.
                ignored_context = (path.endswith(".go") and re.search(r"\bsupport context\b", task, re.I)
                                   and i >= 2 and re.search(r"\b_\s+context\.Context\b", lines[i-2]))
                detail = task if ignored_context or len(words(task)) >= 3 else ""
                check = ""
                if ignored_context and test:
                    check = f"Check how {symbol} handles an already cancelled context in {test}"
                elif detail and test and re.search(r"\b(return|preserve|reject|accept|skip|ignore|support)\b", task, re.I):
                    check = f"Extend {test} to check that {symbol or path} can {task[:140]}"
                yield Lead(repo, commit, "todo", line.strip()[:180], path, i, symbol,
                           evidence=detail, check=check, excerpt="\n".join(context)[:480])
            elif symbol and not comment and DUPLICATE_CHECK.search(line):
                check = f"Exercise each condition separately in {test} and compare branch results" if test else ""
                yield Lead(repo, commit, "correctness", f"Repeated condition in {symbol}", path, i,
                           symbol, evidence=line.strip(), check=check)
            elif symbol and not comment and path.endswith(".py") and SLICE_UNPACK.search(line):
                check = f"Match decoded values in {test} and compare allocations with unpack_from" if test else ""
                yield Lead(repo, commit, "performance", f"{symbol} slices a buffer before unpacking", path, i,
                           symbol, evidence=line.strip(), check=check)
            elif loop and i - loop <= 10 and symbol and not comment and (match := COST.search(line)):
                op = match[1]
                check = f"Preserve {test} results and compare allocations or time for {symbol}" if test else ""
                context = lines[i:i+5]
                yield Lead(repo, commit, "performance", f"{symbol} calls {op} near a loop", path, i,
                           symbol, evidence=f"{lines[loop-1].strip()} … {line.strip()}"[:420], check=check,
                           excerpt="\n".join(context)[:540])
