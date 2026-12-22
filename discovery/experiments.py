"""Bounded, documentation-backed test pairs drafted during automatic screening."""
import ast
import posixpath
import re

from discovery import leads, retrieval, shortlist
from engineering import native, reproduction, universal
from evaluate.inspection import TEXT, choices, object_schema


MAX_PAIRS = 2
SCHEMA = object_schema(
    reviews=dict(shortlist.SCHEMA["properties"]["reviews"], items=object_schema(
        id=TEXT, verdict=choices("INVESTIGATE", "UNCERTAIN", "PASS_OVER", "EXPERIMENT"),
        rationale=TEXT, uncertainty=TEXT, next_check=TEXT)),
    experiments={"type": "array", "maxItems": MAX_PAIRS, "items": object_schema(
        id=TEXT, quote=TEXT, control=TEXT, content=TEXT, signature=TEXT)})

PROMPT = """
For cards with experiment_rules, derive a concrete edge input from match.contract.text.
Use EXPERIMENT to resolve a meaningful, reachable boundary or interaction by execution even
when a static read cannot prove a bug. Skip behavior already settled by code and assertions,
ambiguous requirements, unrelated examples, duplicates and external services.
For each EXPERIMENT return one matching experiments entry. Quote the exact requirement substring.
Provide two complete standalone test files as strings: control exercises a known-good nearby
input, content exercises the disputed input. Call the named API directly in both, use the same
assertion style and check a specific expected result justified by the quote. Follow the existing
imports and experiment_rules. Predict a specific failure signature with the suspected wrong
value or exception. Give a literal substring of the test runner output, no explanation.
For Node strict equality use "1 !== 0" for numbers or "+ 'actual string'" for a string diff.
No shell, environment changes, skips, mocks, dependencies or network.
If no reliable pair can be written use the ordinary verdicts. Return [] if none qualify."""

CONDITION = re.compile(r"\b(?:if|when|unless|always|never|empty|invalid|missing|duplicate[s]?|"
                       r"first|last|zero|null|none|nil|negative|inclusive|exclusive|ignore[sd]?|"
                       r"preserve[sd]?|default[s]?|except|without|otherwise)\b|>>>|=>|→", re.I)
OBSERVABLE = re.compile(r"\b(?:return[s]?|raise[s]?|throw[s]?|panic[s]?|reject[s]?|accept[s]?|"
                        r"ignore[sd]?|preserve[sd]?|fail[s]?|must|always|never)\b|>>>|=>|→", re.I)


def focus(text, lines, start, end):
    """Require both a testable statement and a branch within a bounded implementation."""
    if not CONDITION.search(text) or not OBSERVABLE.search(text):
        return None
    for i in range(start+1, min(end, start+60)):
        if not retrieval.COMMENT.match(lines[i]) and re.match(r"\s*(?:if|switch|match|case|except)\b", lines[i]):
            return i


def rules(row):
    match = row.get("match") or {}
    if not (match.get("contract") and match.get("direct_test") and match.get("test")):
        return ""
    runtime = universal.runtime_for(row)
    if runtime == "python":
        return "One pytest test with a plain assert. Use 'assert ACTUAL == EXPECTED' or exact ExceptionType: message."
    return native.RULES.get(runtime, "")


def prepare(row, pair):
    """Translate a forecast into a Node assertion fragment before execution, without test output."""
    if universal.runtime_for(row) != "node":
        return pair
    if row["path"].endswith((".ts", ".mts")):
        # Native Node ESM needs the extension even if upstream uses a bundler.
        relative = posixpath.relpath(row["path"], posixpath.dirname(row["match"]["test"]))
        if not relative.startswith("."):
            relative = "./" + relative
        stem = posixpath.splitext(relative)[0]
        clause = re.compile(r"""(?m)^(\s*import [^\n;]+ from )(['"])""" + re.escape(stem) + r"""\2\s*;?\s*$""")
        pair = dict(pair)
        for field in ("control", "content"):
            pair[field] = clause.sub(lambda m: m[0].replace(stem, relative), pair[field])
    if "node:assert/strict" not in pair["content"]:
        return pair
    predicted = pair["signature"]
    scalar = r"""(-?\d{1,12}|["'][^'"\\\n]{1,100}["'])"""
    actual = re.findall(r"\bactual\s+" + scalar + r"(?!\w|\.\d)", predicted, re.I)
    expected = re.findall(r"\bexpected\s+" + scalar + r"(?!\w|\.\d)", predicted, re.I)
    if len(actual) != 1 or len(expected) != 1 or actual == expected:
        return pair
    got, want = actual[0], expected[0]
    if not re.search(r"\bassert\.(?:strictEqual|equal)\(.+,\s*" + re.escape(want) + r"\s*\)", pair["content"]):
        return pair
    if got[0] in "\"'" and want[0] in "\"'" and got[1:-1] != want[1:-1]:
        return dict(pair, signature="+ " + repr(got[1:-1]))
    if re.fullmatch(r"-?\d+", got) and re.fullmatch(r"-?\d+", want):
        return dict(pair, signature=f"{got} !== {want}")
    return pair


def arguments(name, raw):
    """Keep nested calls and inline callbacks intact, ignoring delimiters inside literals."""
    opening = re.search(r"\b" + re.escape(name) + r"\s*\(", raw)
    if not opening:
        return
    depth = 1
    for token in re.finditer(r"""'(?:\\.|[^'\\])*'|"(?:\\.|[^"\\])*"|\x60[^\x60]*\x60|[()]""",
                             raw[opening.end():]):
        depth += (token[0] == "(") - (token[0] == ")")
        if not depth:
            return raw[opening.end():opening.end()+token.start()].strip()


def valid(row, pair):
    """Bind both untrusted files to the same reviewed API. The runner owns all paths and commands."""
    if not rules(row):
        return False
    quote = pair["quote"].strip()
    if len(quote) < 10 or quote not in row["match"]["contract"]["text"]:
        return False
    signature = pair["signature"].strip()
    if not 6 <= len(signature) <= 256 or not signature.isprintable():
        return False
    if universal.runtime_for(row) == "python":
        if not re.fullmatch(r"assert .+ == .+|\w+(?:Error|Exception): .+", signature):
            return False
    elif signature.lower() in {"assertion failed", "assertionerror", "test failed"}:
        return False
    calls = []
    for field in ("control", "content"):
        body = pair[field]
        if len(body.encode()) > 4000 or "\0" in body or leads.SECURITY_ISSUE.search(body):
            return False
        lines = body.splitlines()
        code = retrieval.test_code(row["path"], lines)
        observed = []
        for raw, line in zip(lines, code):
            if row["symbol"] in retrieval.CALL.findall(line):
                args = arguments(row["symbol"], raw)
                if args is None:
                    return False
                observed.append(args)
                # Identical call syntax can pass two different locally constructed values.
                for arg in args.split(","):
                    if re.fullmatch(r"[a-zA-Z_]\w*", arg.strip()):
                        binding = re.compile(r"^\s*(?:const |let |var )?" + re.escape(arg.strip()) + r"\s*=(?!=)")
                        observed.extend(line.split(";")[0].strip() for line in lines if binding.match(line))
        if not observed:
            return False
        calls.append(observed)
    return calls[0] != calls[1]


def literal_pair(row):
    """Compile a narrow scalar example without evaluating repository text or requesting code."""
    match = row.get("match") or {}
    if (not match.get("prediction") or not match.get("example") or row["number"]
            or universal.runtime_for(row) != "python" or not rules(row)):
        return
    name = row["symbol"]
    module = row["path"].removeprefix("src/").removesuffix(".py").replace("/", ".")
    if not all(reproduction._identifier(p) for p in [name, *module.split(".")]):
        return
    # Restrict this fast path to a single top-level, unary function and an equality control.
    try:
        function = ast.parse(row["excerpt"]).body[0]
        control = ast.parse(match["example"]["text"].splitlines()[0]).body[0]
    except (SyntaxError, ValueError, IndexError, RecursionError):
        return
    if not (isinstance(function, ast.FunctionDef) and function.name == name
            and len(function.args.args) == 1 and not function.decorator_list
            and isinstance(control, ast.Assert) and isinstance(control.test, ast.Compare)):
        return
    check = control.test
    call = check.left
    if not (len(check.ops) == 1 and isinstance(check.ops[0], ast.Eq)
            and isinstance(call, ast.Call) and isinstance(call.func, ast.Name) and call.func.id == name
            and not call.keywords and len(call.args) == 1 and isinstance(call.args[0], ast.Constant)
            and isinstance(check.comparators[0], ast.Constant)):
        return
    good, result = call.args[0].value, check.comparators[0].value
    if not isinstance(good, str) or not good or not reproduction._scalar(result):
        return
    quote = match["contract"]["text"]
    param = function.args.args[0].arg
    requirement = re.search(r"""(?i)\breturns?\s+(None|True|False|0|-1|""|'')\s+(?:when|if)\s+"""
                            + re.escape(param) + r" is empty\b", quote)
    if not requirement:
        return
    expected = {"none": None, "true": True, "false": False, "0": 0, "-1": -1, '""': "", "''": ""}[
        requirement[1].lower()]
    for branch in function.body:
        if not (isinstance(branch, ast.If) and ast.unparse(branch.test) == f"len({param}) == 0"
                and len(branch.body) == 1 and isinstance(branch.body[0], ast.Return)):
            continue
        value = branch.body[0].value
        if isinstance(value, ast.Constant):
            actual = value.value
        elif isinstance(value, ast.UnaryOp) and isinstance(value.op, ast.USub) and isinstance(
                value.operand, ast.Constant) and type(value.operand.value) is int:
            actual = -value.operand.value
        else:
            continue
        if not reproduction._scalar(actual) or actual == expected:
            continue

        def render(arg, want):
            return (f"from {module} import {name}\n\n\ndef test_{name}_empty():\n"
                    f"    result = {name}({arg!r})\n    assert result == {want!r}\n")

        pair = dict(quote=requirement[0], control=render(good, result), content=render("", expected),
                    signature=f"assert {actual!r} == {expected!r}")
        if valid(row, pair):
            return pair
