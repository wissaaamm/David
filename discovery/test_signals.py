"""Find missing examples in tests. A mismatch is only a reason to investigate."""
from pathlib import PurePosixPath
import re

from discovery import leads, retrieval
from engineering import universal


HEADER = re.compile(
    r"^\s*(?:(?:async\s+)?def\s+test\w*|func\s+Test\w+|(?:pub\s+)?fn\s+\w+|"
    r"(?:public\s+)?(?:static\s+)?void\s+\w+|(?:test|it|TEST|TEST_F|TEST_CASE)\s*\()")
ASSERTION = re.compile(r"\b(?:assert\w*|expect|require|Fatalf?|Errorf?|ASSERT_\w+|EXPECT_\w+|CHECK|REQUIRE)\b")
LITERAL = re.compile(r"""(["'\x60])((?:(?!\1)[^\n]){0,120})\1""")
CASES = (
    ("trailingcomma", r",\s*[\]}]?\s*$", "a trailing comma"),
    ("trailingseparator", r"[/\\,;:|.]\s*$", "a trailing separator"),
    ("empty", r"^\s*(?:\[\]|\{\})?\s*$", "an empty value"),
    ("negative", r"^-\d", "a negative value"),
    ("zero", r"^0(?:\.0+)?$", "zero"),
    ("unicode", r"[^\x00-\x7f]|\\[uUx]", "a non-ASCII character"),
    ("newline", r"\\[nr]", "a line break"),
)


def case_name(title):
    # Ignore fixture parameters and suite names. They need not describe the input.
    if re.match(r"TEST(?:_F)?\s*\(", title):
        return title.partition(",")[2].partition(")")[0]
    if re.match(r"(?:test|it|TEST_CASE)\s*\(", title):
        label = LITERAL.search(title)
        return label[2] if label else ""
    return title.partition("(")[0]


def examples(lines):
    starts = [i for i, line in enumerate(lines) if HEADER.match(line)]
    for i, start in enumerate(starts):
        title = lines[start].strip()
        words = re.sub(r"[^a-z]", "", case_name(title).lower())
        end = min(start + 32, starts[i+1] if i+1 < len(starts) else len(lines))
        body = [line.strip() for line in lines[start+1:end]
                if line.strip() and not retrieval.COMMENT.match(line)]
        if not any(ASSERTION.search(line) for line in body):
            continue
        for key, pattern, description in CASES:
            if key == "empty" and not re.search(r"empty(?:$|input|string|text|value|argument|bytes)", words):
                continue
            negatives = ("non", "no", "without", "not", "returns", "produces", "yields")
            if key in words and not any(prefix + key in words for prefix in negatives):
                yield start, title, body, key, pattern, description
                break


def mismatch(arg, key, pattern):
    arg = re.sub(r"^\s*(?:\[\]byte\(\s*|[br])?", "", arg)
    if key in {"negative", "zero"}:
        match = re.match(r"-?\d+(?:\.\d+)?(?=\s*[,)]|\s*$)", arg)
        return match and not re.search(pattern, match[0])
    match = LITERAL.match(arg)
    return (match and "$" not in match[2] and not re.search(pattern, match[2])
            and re.match(r"^\s*[,)]", arg[match.end():]))


def gaps(repo, sha, index, changed):
    """Use direct literal inputs and a unique compatible definition. Skip indirect fixtures."""
    candidates = {}
    for test, lines in index.tests.items():
        target = PurePosixPath(test)
        runtime = universal.BY_SUFFIX.get(target.suffix)
        if not runtime:
            continue
        for start, title, body, key, pattern, description in examples(lines):
            # A negative coordinate can belong to a different argument than
            # the positive scale or duration in the same test.
            if key == "negative" and any(re.search(r"(?:^|[(:,={\[])\s*-\s*\d", s) for s in body):
                continue
            for line in body:
                for call in retrieval.CALL.finditer(line):
                    name = call[1]
                    if len(name) < 4 or name.startswith("_") or name.lower() in leads.GENERIC:
                        continue
                    if runtime == "go" and not name[0].isupper():
                        continue
                    defs = [(p, a, b) for p, a, b in index.by_name.get(name, ())
                            if universal.BY_SUFFIX.get(PurePosixPath(p).suffix) == runtime
                            and (runtime != "go" or target.parent == PurePosixPath(p).parent)]
                    if runtime == "go":
                        # A bare call cannot dispatch to a receiver method, even with the same name.
                        if line[:call.start()].rstrip().endswith("."):
                            continue
                        defs = [(p, a, b) for p, a, b in defs
                                if re.match(r"^\s*func\s+\w", index.files[p][a])]
                    args = line[call.end():]
                    if key == "empty" and (re.search(r"""''|""|\[\]|\{\}""", args.replace("[]byte(", ""))
                                           or any(not m[2].strip() for m in LITERAL.finditer(args))):
                        continue
                    if len(defs) != 1 or not mismatch(args, key, pattern):
                        continue
                    # Avoid misreading a control in a test that also checks the boundary.
                    if sum(len(re.findall(r"\b" + re.escape(name) + r"\s*\(", s)) for s in body) != 1:
                        continue
                    path, a, b = defs[0]
                    assertion = next((s for s in body[body.index(line):] if ASSERTION.search(s)), "")
                    if not assertion:
                        continue
                    evidence = f"{title[:120]} | {line[:180]} | {assertion[:140]}"
                    excerpt = retrieval.excerpt(index.files[path], a, b, a)
                    if leads.SECURITY_ISSUE.search(" ".join([path, test, evidence, excerpt])):
                        continue
                    check = (f"Test {description} against a valid control. Check intended behavior "
                             "against requirements and related public APIs before proposing a fix.")
                    rank = (key != "trailingcomma", path not in changed, test, start)
                    item = leads.Lead(repo, sha, "correctness", f"{name} · Check coverage of {description}",
                                      path, a+1, name, evidence=evidence, check=check, excerpt=excerpt,
                                      match=dict(test=test, test_line=start+1, test_gap=key,
                                                 direct_test=True, changed=path in changed))
                    ident = (path, name)
                    if ident not in candidates or rank < candidates[ident][0]:
                        candidates[ident] = rank, item
    for _, item in sorted(candidates.values(), key=lambda pair: pair[0])[:3]:
        yield item
