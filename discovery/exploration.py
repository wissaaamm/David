"""Find independently testable code to read after ordinary lead screening."""
from collections import defaultdict
from pathlib import PurePosixPath
import re

from discovery import contracts, leads, retrieval, signals, test_signals
from engineering import universal


OUTCOME = re.compile(r"\b(?:expected|actual|instead|should|must|returns?|raises?|fails?|incorrect|"
                     r"unexpected|wrong|produces?|got|assert(?:Equal)?)\b", re.I)
EXPECT = re.compile(r"\b(?:expected(?: result| output| behaviou?r)?|should|must|assert(?:Equal)?)\b"
                    r"[ \t:*_-]*([^\n]{3,180})", re.I)
BRANCH = re.compile(r"\b(?:if|elif|case|match|switch|except|catch|while|for)\b")
ASSERT = re.compile(r"\b(?:assert\w*|expect|require|CHECK\w*|REQUIRE\w*|Fatalf?|Errorf?|"
                    r"deepEqual|strictEqual|equal|throws|raises)\b", re.I)


def reported(repo, commit, issue, index, original):
    """Recover missing facts, never fill in an expected result from model guesses."""
    if original.hold:
        return original
    body = issue["body"]
    parts = [body, *(c["body"] for c in issue["comments"]
                     if leads.REPRO.search(c["body"]) or leads.ERROR.search(c["body"]))]
    text = "\n".join(parts)[:12000]
    if any(re.search(r"\b(?:fixed|resolved|addressed) by #\d+|#\d+ (?:fixed|resolved|addresses)",
                     c["body"], re.I) for c in issue["comments"]):
        original.hold = "Discussion identifies a possible previous fix"
        return original
    if not original.record()["missing"]:
        return original
    if (not leads.failure_signals(issue["title"], text) or not OUTCOME.search(text)
            or leads.SECURITY_ISSUE.search(text)):
        return original
    # Discussion examples can identify a public entry point absent from the report.
    hit = index.match(dict(issue, body=text))
    if not hit or hit.confidence != "high" or not hit.test:
        return original
    if original.path and (hit.path, hit.symbol) != (original.path, original.symbol):
        return original
    if not any(re.search(r"\b" + re.escape(hit.symbol) + r"\s*\(", s)
               for s in retrieval.test_code(hit.test, index.tests.get(hit.test, []))):
        return original
    expected = EXPECT.search(text)
    if not expected and not original.check:
        return original
    focus = expected.start() if expected else OUTCOME.search(text).start()
    excerpt = text[max(0, focus-300):focus+260]
    if not leads.failure_signals(issue["title"], excerpt):
        return original
    candidate = leads.issue_lead(repo, commit, "bug", dict(issue, body=text), {}, [], index=index)
    candidate.check = original.check or f"Verify {hit.symbol} against {expected[0].strip()}"
    candidate.evidence = excerpt
    candidate.match.update(recovered=True, direct_test=True)
    return candidate


def receiver_matches(index, path, start, test_code, pos, call):
    """Reject unrelated Python receivers before borrowing an assertion for a method."""
    if not path.endswith(".py"):
        return True
    lines = index.files[path]
    if not lines[start].startswith((" ", "\t")):
        return True
    owner = next((s for s in reversed(lines[max(0, start-1200):start]) if s and not s[0].isspace()
                  and not s.startswith(("#", "@"))), "")
    cls = re.match(r"class\s+(\w+)", owner)
    prefix = test_code[pos][:call.start()]
    receiver = re.search(r"([\w.]+)\.\s*$", prefix)
    if not cls or not receiver:
        return False
    if receiver[1].split(".")[-1] == cls[1]:
        return True
    assignment = re.compile(r"^\s*" + re.escape(receiver[1]) + r"\s*(?::[^=]+)?=\s*(.*)")
    for line in reversed(test_code[max(0, pos-80):pos]):
        if match := assignment.match(line):
            return bool(re.match(r"(?:\w+\.)*" + re.escape(cls[1]) + r"\s*\(", match[1]))
        if test_signals.HEADER.match(line):
            break
    return False


def tested_functions(index):
    """Index calls with nearby assertions once. Never infer behavior from a filename."""
    for test, lines in sorted(index.tests.items()):
        runtime = universal.BY_SUFFIX.get(PurePosixPath(test).suffix)
        if not runtime:
            continue
        masked = retrieval.test_code(test, lines)
        for pos, code in enumerate(masked):
            for call in retrieval.CALL.finditer(code):
                name = call[1]
                if (name.startswith("_") or len(name) < 4 or name.lower() in leads.GENERIC
                        or name not in index.by_name or leads.declaration(code, test) == name
                        or runtime == "go" and name[0].islower()):
                    continue
                matches = [(p, a, b) for p, a, b in index.by_name[name]
                           if universal.BY_SUFFIX.get(PurePosixPath(p).suffix) == runtime
                           and (runtime != "go" or PurePosixPath(p).parent == PurePosixPath(test).parent)]
                if runtime == "go" and len(matches) > 1:
                    # A local package function and a method can have the same name.
                    qualified = code[:call.start()].rstrip().endswith(".")
                    if not qualified:
                        matches = [(p, a, b) for p, a, b in matches
                                   if re.match(r"^\s*func\s+\w", index.files[p][a])]
                if len(matches) != 1:
                    continue
                path, start, end = matches[0]
                if not 4 <= end-start <= 110 or test_signals.HEADER.match(code):
                    continue
                if not receiver_matches(index, path, start, masked, pos, call):
                    continue
                stop = next((i for i in range(pos+1, min(len(masked), pos+8))
                             if test_signals.HEADER.match(masked[i])), min(len(masked), pos+8))
                if not any(ASSERT.search(s) for s in masked[pos:stop]):
                    continue
                yield path, start, end, name, test, pos


def scopes(repo, commit, index, changed, found, docs):
    """Offer two independent areas, then related functions for a bounded second pass."""
    occupied = {(f.path, f.symbol) for f in found}
    near = {f.path for f in found if f.path}
    samples = defaultdict(list)
    for path, start, end, name, test, pos in tested_functions(index):
        key = path, start, end, name
        if (path, name) not in occupied and len(samples[key]) < 12:
            samples[key].append((test, pos))
    ranked = []
    for (path, start, end, name), examples in samples.items():
        lines = index.files[path]
        branch = sum(bool(BRANCH.search(s)) for s in retrieval.test_code(path, lines[start:end]))
        if not branch:
            continue
        contract = contracts.attached(path, lines, start, end, exploratory=True) or docs.get(name)
        # Even without prose, two distinct assertions can reveal an invariant.
        if not contract and len(examples) < 2:
            continue
        excerpt = retrieval.definition_excerpt(lines, start, end)
        if leads.SECURITY_ISSUE.search(path + "\n" + excerpt):
            continue
        test, pos = examples[0]
        assertions = [signals.test_example(index.tests[test], pos+1)]
        for candidate, i in reversed(examples[1:]):
            if candidate == test and i > pos+5:
                assertions.append(signals.test_example(index.tests[test], i+1))
                break
        evidence = "\n...\n".join(assertions)
        if (not contract and len(assertions) < 2 or not ASSERT.search(evidence)
                or leads.SECURITY_ISSUE.search(test + "\n" + evidence)):
            continue
        match = dict(test=test, test_line=pos+1, direct_test=True, changed=path in changed)
        if contract:
            match["contract"] = contract
        rank = (not contract, path not in near, path not in changed, -len(assertions),
                -min(branch, 5), -len(examples), end-start, path, start)
        ranked.append((rank, leads.Lead(
            repo, commit, "correctness", f"Explore {name} against its tested behavior", path,
            start+1, name, evidence=evidence, check="Compare valid inputs with the existing assertions.",
            excerpt=excerpt, match=match)))
    remaining = [lead for _, lead in sorted(ranked, key=lambda item: item[0])]
    chosen = []
    for slot in range(4):
        if not remaining:
            break
        if slot == 1:
            pick = next((x for x in remaining if x.path != chosen[0].path), remaining[0])
        elif slot >= 2:
            anchor = chosen[slot-2]
            pick = min(remaining, key=lambda x: (x.path != anchor.path, abs(x.line-anchor.line)))
        else:
            pick = remaining[0]
        remaining.remove(pick)
        pick.match["exploration"] = slot + 1
        chosen.append(pick)
    return chosen
