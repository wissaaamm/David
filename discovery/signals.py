"""Generate bounded hypotheses from observable branch behavior and nearby tests."""
from collections import defaultdict
from io import StringIO
from pathlib import PurePosixPath
import re
import tokenize

from discovery import leads, reachability, retrieval, test_signals
from engineering import environment, native, offline, plan, universal

# A signal is an invitation to check a public contract, never proof of a defect.
RULES = [
    (r"\b(?:indexOf|find|Index(?:Byte|Rune)?)\s*\([^;]+?\)\s*>\s*0\b",
     "Compare a match at offset zero, a later match and an absent value"),
    (r"\b(?:len\(\w+\)|\w+\.(?:length|size\(\)))\s*(?:<|<=|==)\s*[012]\b",
     "Check the smallest permitted input and both sides of the length guard"),
    (r"\b(?:if|while)\s*\(?\s*\w+\s*>\s*(?:len\(|\w+\.length\b|\w+\.size\()",
     "Check equality at the upper bound against the documented range"),
    (r"(?:\breturn\s+|=\s*)\w+\s+(?:or|\|\|)\s+(?:True|true|[1-9]\d*|['\"]\w)",
     "Compare an explicit zero, false or empty argument with an omitted argument"),
    (r"\b(?:rstrip|lstrip|TrimLeft|TrimRight)\(\s*(?:\w+,\s*)?['\"][\w./:-]{2,}",
     "Check partial and repeated affixes against the promised prefix or suffix behavior"),
    (r"\b(?:if|while)\s*\(?\s*(?:err|error)\s*!=\s*nil\s*\{",
     "Check whether partial results are processed when a read returns data and EOF"),
]
PATTERNS = [(re.compile(expr), check) for expr, check in RULES]


def test_calls(index):
    """Only infer an example from a unique direct call in a compatible test."""
    calls = defaultdict(set)
    for path, lines in index.tests.items():
        for code in retrieval.test_code(path, lines):
            for symbol in retrieval.CALL.findall(code):
                if leads.declaration(code, path) != symbol:
                    calls[symbol].add(path)
    return calls


def direct_test(index, calls, path, name):
    if not name or name.lower() in leads.GENERIC or len(name) < 4:
        return ""
    src = PurePosixPath(path)
    runtime = universal.BY_SUFFIX.get(src.suffix)

    def compatible(other):
        target = PurePosixPath(other)
        return runtime and universal.BY_SUFFIX.get(target.suffix) == runtime and (
            runtime != "go" or target.parent == src.parent)

    if sum(1 for p, _, _ in index.by_name.get(name, ()) if compatible(p)) != 1:
        return ""
    hits = [p for p in calls.get(name, ()) if compatible(p)]
    return hits[0] if len(hits) == 1 else ""


def test_example(lines, line):
    """Include the call's inputs and nearby assertions within the screening budget."""
    parts = []
    for text in lines[line-1:line+11]:
        if parts and test_signals.HEADER.match(text):
            break
        if text.strip() and not retrieval.COMMENT.match(text):
            parts.append(text.strip())
    return "\n".join(parts)[:420]


def boundaries(repo, sha, index, changed, calls=None):
    calls = test_calls(index) if calls is None else calls
    candidates = []
    examples = {}
    for path, defs in index.defs.items():
        paired = leads.test_for(path, index.tests)
        lines = index.files[path]
        for start, end, name in defs:
            if len(name) < 3 or name.startswith("_") or name.lower() in leads.GENERIC:
                continue
            for pos in range(start, min(end, start + 80)):
                line = lines[pos]
                if retrieval.COMMENT.match(line) or not any(x in line for x in ("(", " or ", "||", ".length", "nil")):
                    continue
                rule = next((i for i, (rx, _) in enumerate(PATTERNS) if rx.search(line)), None)
                if rule is None:
                    continue
                if rule == 5 and not (path.endswith(".go") and ".Read(" in "".join(lines[max(start,pos-2):pos])):
                    continue
                test = direct_test(index, calls, path, name) or paired
                if not test:
                    break
                excerpt = retrieval.excerpt(lines, start, end, pos)
                if leads.SECURITY_ISSUE.search(path + " " + excerpt):
                    continue
                probe = PATTERNS[rule][1]
                invocation = re.compile(r"\b" + re.escape(name) + r"\s*\(")
                if test not in examples:
                    examples[test] = retrieval.test_code(test, index.tests[test])
                test_line = next((i for i, code in enumerate(examples[test], 1)
                                  if invocation.search(code) and leads.declaration(code, test) != name), 0)
                sample = test_example(index.tests[test], test_line) if test_line else ""
                if leads.SECURITY_ISSUE.search(sample):
                    continue
                rank = (rule == 1, not sample, path not in changed, pos - start, path, pos)
                candidates.append((rank, leads.Lead(
                    repo, sha, "correctness", f"{name} · {probe}", path, pos+1, name,
                    evidence=f"{line.strip()[:180]} | Existing test: {sample or test}",
                    check=probe, excerpt=excerpt, match=dict(test=test, test_line=test_line,
                        changed=path in changed, length_guard=rule == 1, direct_test=bool(sample)))))
                if rule != 1:
                    break
    seen = set()
    for _, lead in sorted(candidates, key=lambda pair: pair[0]):
        if (lead.path, lead.symbol) in seen:
            continue
        seen.add((lead.path, lead.symbol))
        yield lead
        if len(seen) == 3:
            break


def missing_imports(index, paths, files, modules):
    """Look for unconditional top-level imports only. Never import project code."""
    if not modules:
        return []
    local = {PurePosixPath(p).stem for p in files if p.endswith(".py")}
    local.update(part for p in files if p.endswith(".py") for part in p.split("/")[:-1])
    missing = set()
    for path in paths:
        lines = index.files.get(path) or index.tests.get(path) or []
        tokens = tokenize.generate_tokens(StringIO("\n".join(lines)).readline)
        try:
            for token in tokens:
                if token.start[1] or token.type != tokenize.NAME or token.string not in {"import", "from"}:
                    continue
                name = next(tokens, None)
                if name and name.type == tokenize.NAME and name.string not in modules and name.string not in local:
                    missing.add(name.string)
        except (tokenize.TokenError, SyntaxError):
            continue  # The bounded index may have truncated a long line.
    return sorted(missing)


def unsupported_python(index, paths):
    """The pinned 3.13 image rejects unparenthesized exception lists before collection."""
    if universal.IMAGES["python"] != "opensource-python:3.13":
        return ""
    for path in paths:
        lines = index.files.get(path) or index.tests.get(path) or []
        if not any("except" in line and "," in line for line in lines):
            continue
        for n, line in enumerate(retrieval.test_code(path, lines), 1):
            if re.match(r"^\s*except\*?\s+[\w.]+(?:\s*,\s*[\w.]+)+\s*:", line):
                return f"Python 3.13 requires parentheses around multiple exceptions ({path}:{n})"
    return ""


def offline_test(lead, source, index, tests, calls):
    """Reject incompatible test layouts before a model sees the candidate."""
    test = ((lead.match or {}).get("test") or direct_test(index, calls, lead.path, lead.symbol)
            or leads.test_for(lead.path, tests))
    if test:
        lead.match = {**(lead.match or {}), "test": test}
    runtime = universal.BY_SUFFIX.get(PurePosixPath(lead.path).suffix)
    if not runtime or not test or test not in index.tests:
        return "No matching offline test"
    try:
        if runtime == "python":
            # Pytest loads configuration along the test's parent chain before collection.
            configs = [str(parent / "conftest.py") for parent in PurePosixPath(test).parents]
            if reason := unsupported_python(index, (lead.path, test, *configs)):
                return reason
            missing = missing_imports(index, (lead.path, test, *configs), source.files, offline.PYTHON_MODULES)
            manifests = (*environment.REQUIREMENTS, "pyproject.toml", "tox.ini")
            if missing and not any(path in source.files for path in manifests):
                return "Missing offline Python modules: " + ", ".join(missing[:5])
            hints = dict(actual=f"{lead.path} {test}")
            sources, _, target, _, _ = plan._select(hints, source.files, True, index.pytest_patterns)
            if sources != [lead.path] or target != test:
                return "Ambiguous Python scope"
        else:
            native.select(runtime, lead.path, test, source.files,
                          lambda p: "\n".join(index.tests[p]).encode())
    except (KeyError, ValueError) as exc:
        return str(exc)
    return ""


def caller_evidence(index, lead):
    """Show the investigator how callers reach the branch, without claiming semantic resolution."""
    symbol = lead.symbol
    if len(symbol) < 4 or symbol.lower() in leads.GENERIC:
        return []
    src = PurePosixPath(lead.path)

    def compatible(path):
        other = PurePosixPath(path)
        return (leads.EXTENSIONS[other.suffix] == leads.EXTENSIONS[src.suffix]
                and (src.suffix != ".go" or other.parent == src.parent))

    definitions = [p for p, _, _ in index.by_name.get(symbol, ()) if compatible(p)]
    if definitions != [lead.path]:
        return []
    pattern = re.compile(r"\b" + re.escape(symbol) + r"\s*\(")
    result = []
    for path in sorted(index.defs, key=lambda p: (p != lead.path, p)):
        if not compatible(path):
            continue
        lines = index.files[path]
        if not any(symbol in line for line in lines):
            continue
        code = retrieval.test_code(path, lines)
        for start, end, caller in index.defs[path]:
            if caller == symbol:
                continue
            for pos in range(start, end):
                if not pattern.search(code[pos]):
                    continue
                context = "\n".join(lines[max(start, pos-3):min(end, pos+4)])
                if len(result) == 2:
                    result[0]["partial"] = True
                    return result
                if not leads.SECURITY_ISSUE.search(context):
                    site = dict(path=path, line=pos+1, caller=caller, call=lines[pos].strip()[:240],
                                excerpt=context[:1000])
                    if inputs := reachability.trace(code, start, pos, symbol, lines):
                        site["inputs"] = inputs
                    result.append(site)
    return result
