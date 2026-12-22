"""Find falsifiable behavior claims on the same revision as their implementation."""
from collections import defaultdict
import re

from discovery import experiments, leads, retrieval, signals


CLAIM = re.compile(r"\b(?:returns?|raises?|throws?|panics?|fails?|must|never|always|"
                   r"accepts?|rejects?|ignores?|defaults?|disables?|prevents?|skips?|means?|allows?|"
                   r"at most|at least|greater than|less than|nullopt|maximum|minimum|preserves?)\b|→|=>|>>>", re.I)
# Whitespace before a parenthesis is common in prose such as "entity name (optional)".
REFERENCE = re.compile(r"\b([A-Za-z_]\w{3,})\(|\x60(?:\w+[.:])*(\w{4,})\x60")
LIMIT = re.compile(r"\b(\w+)\s+(?:(?:must|should)\s+be\s+|is\s+)?"
                   r"(at most|at least|greater than|less than)\s+(\d{1,9})\b(?!\.\d)", re.I)
GUARD = re.compile(r"^\s*if\s*\(?\s*(\w+)\s*(>=|<=|>|<)\s*(\d+)\s*\)?\s*[:{]?\s*$")
REJECT = re.compile(r"^\s*(?:throw\b|raise\b|panic[!(]|return\s+(?:Err\(|(?:\w+,\s*)?(?:err\w*|errors\.|fmt\.Errorf)))")
FAILURE = re.compile(r"\b(?:must|will|always)?\s*(?:panic|raise|throw|fail)s?\b.{0,55}"
                     r"\b(?:any error|on error|on failure|if .{1,24} fails)\b", re.I)
LITERAL = r"""(?:nil|null|None|true|false|-1|0|""|'')"""
EMPTY = re.compile(r"\breturns?\s+(" + LITERAL + r")\s+(?:if|when)\s+(\w+)\s+is empty\b", re.I)
EMPTY_GUARD = re.compile(r"^\s*if\s*\(?\s*(?:len\((\w+)\)|(\w+)\.(?:length|size\(\)))"
                         r"\s*===?\s*0\s*\)?\s*[:{]?\s*$")
RETURN = re.compile(r"^\s*return\s+(" + LITERAL + r")\s*;?\s*$", re.I)
EXPLICIT = re.compile(r"\b(\w+)\s+(?:of|to|=|is)\s+(0|false)\s+"
                      r"(?:to\s+)?(?:disables?|prevents?|skips?|means?|allows?)\b", re.I)
DEFAULT = re.compile(r"\b(\w+)\s+(?:or|\|\|)\s+(?:[1-9]\d*|true|True)\b")
ERROR_BLOCK = re.compile(r"^\s*if\s+(?:[^;{}]+;\s*)?(\w+)\s*!=\s*nil\s*\{\s*$")
LOGGED = re.compile(r"\b(?:Print(?:ln|f)?|Warn(?:f)?|Error(?:f)?|Debug(?:f)?)\s*\(")


def logged_fallthrough(lines, pos, end):
    """Recognize a logged Go error with a visible path to a normal result."""
    guard = ERROR_BLOCK.match(lines[pos])
    if not guard or not guard[1].lower().startswith("err"):
        return False
    depth, logged = 1, False
    for i in range(pos+1, min(pos+20, end-1)):
        code = lines[i].split("//", 1)[0].strip()
        if depth == 1:
            if re.search(r"\b(?:return|break|continue|goto|defer|panic|exit|Exit|Fatal\w*)\b", code):
                return False
            if LOGGED.search(code) and re.search(r"\b" + re.escape(guard[1]) + r"\b", code):
                logged = True
        depth += code.count("{") - code.count("}")
        if depth <= 0:
            after = next((s.strip() for s in lines[i+1:min(i+5, end)] if s.strip()), "")
            return (logged and code == "}" and after.startswith("return ")
                    and not re.search(r"\b" + re.escape(guard[1]) + r"\b", after))
    return False


def manuals(source, index):
    """Only attach public prose that references one unambiguous API by name."""
    paths = sorted(p for p in source.files if p.lower().endswith((".md", ".rst"))
                   and (p.lower().startswith(("readme.", "docs/", "doc/")))
                   and retrieval.BareSource.safe_path(p)
                   and not leads.IGNORED_PATHS.intersection(p.lower().split("/"))
                   and not leads.SECURITY_ISSUE.search(p))
    docs = {}
    for path, data in retrieval.read_files(source, paths[:8]):
        if b"\0" in data or retrieval.GENERATED.search(data[:500].decode("utf8", "replace")):
            continue
        for n, line in enumerate(data[:64000].decode("utf8", "replace").splitlines(), 1):
            if len(line) > 360 or not CLAIM.search(line) or leads.SECURITY_ISSUE.search(line):
                continue
            names = {a or b for a, b in REFERENCE.findall(line) if (a or b) in index.by_name}
            if len(names) == 1:
                name = names.pop()
                if len(index.by_name[name]) == 1:
                    docs.setdefault(name, dict(path=path, line=n, text=line.strip()))
    return docs


def attached(path, lines, start, end, *, exploratory=False):
    first = start
    while first > max(start-10, 0) and retrieval.COMMENT.match(lines[first-1]):
        first -= 1
    text = " ".join(line.strip(" \t/*#") for line in lines[first:start])
    if path.endswith(".py"):
        for i in range(start+1, min(start+8, end)):
            if not lines[i-1].rstrip().endswith(":"):
                continue
            doc = lines[i].strip()
            if doc.startswith(('"""', "'''")):
                first = i
                text = " ".join(s.strip() for s in lines[i:min(i+10, end)])[3:].split(doc[:3])[0]
            break
    useful = CLAIM.search(text[:360]) or exploratory and len(leads.words(text[:360])) >= 3
    if useful and not leads.SECURITY_ISSUE.search(text):
        return dict(path=path, line=first+1, text=text[:360])


def discrepancy(text, lines, start, end):
    """Predict a specific probe. Only a real execution can confirm the hypothesis."""
    text = text.replace("\x60", "")
    limits = LIMIT.findall(text)
    empty = EMPTY.search(text)
    explicit = EXPLICIT.search(text)
    fail = FAILURE.search(text) and not re.search(r"\b(?:not|never|doesn't)\b", text, re.I)
    if not limits and not fail and not empty and not explicit:
        return
    for pos in range(start+1, min(end, start+80)):
        line = lines[pos]
        if retrieval.COMMENT.match(line):
            continue
        if explicit and (default := DEFAULT.search(line)) and default[1] == explicit[1]:
            return pos, f"Compare explicit {explicit[1]}={explicit[2]} with omission. Does fallback erase it?"
        if pos+1 >= end:
            break
        action = lines[pos+1]
        if empty and (guard := EMPTY_GUARD.match(line)) and (result := RETURN.match(action)):
            expected, arg = empty.groups()
            if arg in guard.groups() and expected.lower().replace("'", '"') != result[1].lower().replace("'", '"'):
                return pos, f"Empty {arg} should return {expected}. Compare with a nonempty input."
        if limits and (guard := GUARD.match(line)) and REJECT.match(action):
            arg, op, value = guard.groups()
            for param, bound, number in limits:
                if arg != param or value != number:
                    continue
                # A strict vs inclusive rejection differs exactly at equality.
                wrong = {"at most": ">=", "at least": "<=", "greater than": "<", "less than": ">"}
                if op == wrong[bound.lower()]:
                    control = int(value) + (1 if op.startswith("<") else -1)
                    expected = "accept" if "=" in op else "reject"
                    return pos, f"Should {expected} {arg}={value}. Compare with valid {arg}={control}."
        if fail and (logged_fallthrough(lines, pos, end) or (
                re.match(r"^\s*if\s*\(?\s*err\w*\s*!=\s*(?:nil|null)\b", line)
                and re.match(r"^\s*return\s+(?!err)\w+\s*;?\s*$", action))):
            return pos, "Compare a successful call with a failure after partial progress. Does the error escape?"


def example(index, test, name, lines, prediction):
    """Prefer a test of the disputed input, including an enclosing exception expectation."""
    values = re.findall(r"=(\d+|false)\b", prediction, re.I)
    value = re.compile(r"(?<![\w.-])" + values[0] + r"(?![\w.])", re.I) if values else None
    call = re.compile(r"\b" + re.escape(name) + r"\s*\(([^)]*)")
    chosen = 0
    for n, code in enumerate(lines, 1):
        hit = call.search(code)
        if not hit or leads.declaration(code, test) == name:
            continue
        chosen = chosen or n
        if not value or value.search(hit[1]):
            chosen = n
            break
    if not chosen:
        return
    raw = index.tests[test]
    sample = signals.test_example(raw, chosen)
    if chosen > 1 and re.search(r"\b(?:raises|assertRaises|assertThrows|toThrow)\b", raw[chosen-2]):
        sample = raw[chosen-2].strip()[:160] + "\n" + sample
    if sample and not leads.SECURITY_ISSUE.search(test + " " + sample):
        return dict(path=test, line=chosen, text=sample)


def compare(source, repo, index, changed, calls, found):
    existing = defaultdict(list)
    for item in found:
        existing[item.path, item.symbol].append(item)
    docs = manuals(source, index)
    additions = []
    examples = {}
    for name, locations in index.by_name.items():
        if len(locations) != 1 or len(name) < 4 or name.lower() in leads.GENERIC:
            continue
        path, start, end = locations[0]
        items = existing.get((path, name), ())
        if not items and name not in calls:
            continue
        lines = index.files[path]
        claims = [c for c in (attached(path, lines, start, end), docs.get(name)) if c]
        if not claims:
            continue
        claim = claims[0]
        for candidate in claims:
            conflict = discrepancy(candidate["text"], lines, start, end)
            if conflict:
                claim = candidate
                break
        info = dict(contract=claim)
        if references := retrieval.contract_references(index, path, name, claim["text"]):
            info["referenced_definitions"] = references
        if conflict:
            pos, info["prediction"] = conflict
            excerpt = retrieval.excerpt(lines, start, end, pos)
            if leads.SECURITY_ISSUE.search(path + " " + excerpt):
                continue
        if not items and not conflict:
            if name.startswith("_"):
                continue
            pos = experiments.focus(claim["text"], lines, start, end)
            if pos is None:
                continue
            excerpt = retrieval.excerpt(lines, start, end, pos)
            if leads.SECURITY_ISSUE.search(path + " " + excerpt):
                continue
            info["requirement"] = True
        test = signals.direct_test(index, calls, path, name)
        if test:
            if test not in examples:
                examples[test] = retrieval.test_code(test, index.tests[test])
            if sample := example(index, test, name, examples[test], info.get("prediction", "")):
                info["example"] = sample
        for item in items:
            extra = dict(info)
            if conflict and not item.number and not (item.match or {}).get("test_gap"):
                item.line = pos+1
                item.excerpt = excerpt
                item.check = info["prediction"]
            if not conflict and "example" in extra and extra["example"]["text"] in item.evidence:
                del extra["example"]
            item.match = {**(item.match or {}), **extra}
        if items or "example" not in info:
            continue
        info["test_context"] = test_context(test, index.tests[test], name)
        additions.append(leads.Lead(
            repo, source.commit, "correctness", f"{name} · Check documented behavior", path, pos+1, name,
            evidence="\n".join(lines[pos:pos+2]),
            check=info.get("prediction", "Derive a boundary input and a valid control from the documented rule."),
            excerpt=excerpt,
            match=dict(test=test, test_line=info["example"]["line"], direct_test=True,
                       changed=path in changed, **info)))
    found.extend(sorted(additions, key=lambda x: (not x.match.get("prediction"), x.path not in changed,
                                                  x.path, x.line))[:3])
    return docs


def test_context(path, lines, name):
    """Give the test writer a bounded import or package hint from the matching test."""
    hints = [s.strip() for s in lines[:100] if re.match(r"\s*(?:from |import |package |use |#include |.*require\()", s)
             and not leads.SECURITY_ISSUE.search(s)]
    return "\n".join(sorted(hints, key=lambda s: name not in s))[:360]
