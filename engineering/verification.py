"""Compare individual JUnit results in disposable sessions. No model calls."""

import hashlib
import json
import math
import re
import subprocess
import time
import uuid
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field

from engineering.sandbox import MAX_OUTPUT
from engineering.tools import AgentTools, _path


LIMITS = {"regression": 30, "targeted": 120, "module": 300, "full": 900, "quality": 120}
SUITES = ("targeted", "module", "full")
FAILURES = {"failed", "error"}

# Pytest 9 gives subtests their parent's node ID. JUnit then counts each
# result but writes only one case. Give each report a stable position within
# its parent before JUnit sees it, preserving failures and skips as well.
PYTEST_REPORTER = """
import pytest, sys
class SubtestIds:
    def __init__(self):
        self.counts = {}

    @pytest.hookimpl(tryfirst=True)
    def pytest_runtest_logreport(self, report):
        if type(report).__name__ == "SubtestReport":
            parent = report.nodeid
            position = self.counts[parent] = self.counts.get(parent, 0) + 1
            report.nodeid = f"{parent}[subtest-{position}]"
"""
PYTEST_MAIN = PYTEST_REPORTER + """
sys.exit(pytest.main(sys.argv[1:], plugins=[SubtestIds()]))
"""


@dataclass(frozen=True)
class Plan:
    """Only the trusted controller supplies paths, commands and failure evidence."""

    sources: list[str]
    test: str
    expected_failure: str
    regression: list[str]
    targeted: list[str] | None = None
    module: list[str] | None = None
    full: list[str] | None = None
    quality: dict[str, list[str]] = field(default_factory=dict)
    budgets: dict[str, int] = field(default_factory=dict)
    repository: str | None = None
    commit: str | None = None
    runtime: str | None = None

    def __post_init__(self):
        if any(value is not None for value in (self.repository, self.commit, self.runtime)):
            if (not isinstance(self.repository, str) or not self.repository
                    or not isinstance(self.commit, str) or not re.fullmatch("[0-9a-f]{40}", self.commit)
                    or not isinstance(self.runtime, str) or not self.runtime):
                raise ValueError("Incomplete verification plan identity")
        if not isinstance(self.sources, list) or not self.sources:
            raise ValueError("Specify allowed implementation files")
        _path(self.test)
        for name in self.sources:
            _path(name)
            if name == self.test or re.search(
                r"(^|/)(tests?|specs?|__tests__|test_[^/]*|conftest\.py|pytest\.ini|"
                r"phpunit\.xml.*|pyproject\.toml|setup\.cfg|tox\.ini)(/|$)|"
                r"(^|[/._-])(test|spec)\.[^.]+$", name, re.I
            ) or re.search(r"(Test|Spec)\.[^.]+$", name):
                raise ValueError("Existing tests and test configuration are protected")
        if not isinstance(self.expected_failure, str) or not self.expected_failure.strip():
            raise ValueError("Specify a failure message fragment")
        if not isinstance(self.budgets, dict) or any(
            key not in LIMITS or type(n) is not int or not 0 < n <= LIMITS[key]
            for key, n in self.budgets.items()
        ):
            raise ValueError("Invalid stage budget")
        if not isinstance(self.quality, dict):
            raise ValueError("Expected named quality commands")
        for name, argv in self.commands():
            if (not isinstance(argv, list) or not argv or not all(
                isinstance(arg, str) and arg and "\0" not in arg for arg in argv
            )):
                raise ValueError(f"Invalid argument vector for {name}")
            if argv[0] == "david-native":
                if (len(argv) != 6 or argv[1:4] != [self.runtime, name, self.test]
                        or name not in ("regression", "full") or argv[-1] != "{report}"):
                    raise ValueError("Invalid native report command")
            elif not name.startswith("quality:") and sum(s.count("{junit}") for s in argv) != 1:
                raise ValueError(f"{name} requires one {{junit}} report path")
        if self.test not in self.regression:
            raise ValueError("Run the new test file directly in the regression command")

    def check_target(self, repository, commit, runtime):
        if self.repository is not None and (self.repository.casefold() != repository.casefold()
                or self.commit != commit or runtime not in ("auto", self.runtime)):
            raise ValueError("Verification plan belongs to a different repository, commit or runtime")

    def budget(self, kind):
        # Compiled plans rebuild from cold, offline snapshots on both sides.
        if kind == "regression" and self.regression[0] == "david-native":
            return self.budgets.get(kind, LIMITS["targeted"])
        return self.budgets.get(kind, LIMITS[kind])

    def commands(self):
        yield "regression", self.regression
        for name in SUITES:
            if getattr(self, name) is not None:
                yield name, getattr(self, name)
        for name, argv in self.quality.items():
            yield f"quality:{name}", argv


class InvalidPatch(ValueError):
    pass


def split_patch(data, plan):
    """Accept David text diffs for a new test and approved source edits only."""
    if not data or len(data) > MAX_OUTPUT or b"\0" in data:
        raise InvalidPatch("Empty, binary or oversized patch")
    allowed = {f"diff --git a/{path} b/{path}".encode(): path
               for path in [plan.test, *plan.sources]}
    source = []
    test = None
    for part in re.split(b"(?m)(?=^diff --git )", data):
        if not part:
            continue
        header, _, body = part.partition(b"\n")
        path = allowed.pop(header, None)
        if not path:
            raise InvalidPatch("Unexpected or duplicate patch path")
        if path == plan.test:
            if not body.startswith(f"new file mode 100644\n--- /dev/null\n+++ b/{path}\n@@ ".encode()):
                raise InvalidPatch("The regression must be a new test file")
            test = part
        else:
            if not body.startswith(f"--- a/{path}\n+++ b/{path}\n@@ ".encode()):
                raise InvalidPatch("Expected an edit to an existing source file")
            source.append(part)
    if not source or not test:
        raise InvalidPatch("Expected a source fix and a new regression test")
    return test, b"".join(source)


def apply_patch(session, patch):
    """Return tools whose diff baseline predates the supplied changes."""
    if not patch:
        return
    tools = AgentTools(session)
    command = """if command -v git >/dev/null; then
        exec git apply --no-index --whitespace=nowarn -
    elif command -v patch >/dev/null; then
        exec patch --batch --forward --fuzz=0 -p1
    else exit 127; fi"""
    applied = session._input(["sh", "-ec", command], patch)
    if applied.returncode == 127:
        raise RuntimeError("The runtime needs git or patch")
    if applied.returncode or tools.get_diff().encode() != patch:
        raise InvalidPatch("Patch did not replay exactly on the original snapshot")
    return tools


class IncompleteSuite(ValueError):
    def __init__(self, missing):
        super().__init__("Incomplete JUnit suite")
        self.missing = missing


class SubtestMismatch(RuntimeError):
    """Pytest counted successful subtests without emitting their JUnit cases."""


def junit(data, *, native=False):
    """Reject ambiguous, incomplete, or empty evidence instead of passing it."""
    if re.search(br"<!\s*(DOCTYPE|ENTITY)", data, re.I):
        raise ValueError("Unsupported XML declaration")
    if b"\0" in data:
        raise ValueError("Expected UTF-8 JUnit XML")
    root = ET.fromstring(data.decode("utf-8-sig"))
    if root.tag not in ("testsuites", "testsuite"):
        raise ValueError("Expected JUnit XML")
    cases, messages = {}, {}
    suites = list(root.iter("testsuite"))
    # Node 24 places top-level test cases directly under testsuites.
    if native and root.tag == "testsuites" and root.findall("testcase"):
        suites.append(root)
    for suite in suites:
        if not suite.findall("testsuite") and "tests" in suite.attrib:
            missing = int(suite.attrib["tests"]) - len(suite.findall("testcase"))
            if missing:
                raise IncompleteSuite(missing)
        for case in suite.findall("testcase"):
            group = case.get("classname") or case.get("class") or suite.get("name", "")
            key = group + "::" + case.get("name", "")
            if not case.get("name") or key in cases:
                raise ValueError("Missing or duplicate JUnit test identity")
            state = "skipped" if case.get("status") in {"skipped", "notrun", "disabled"} else "passed"
            for tag, status in (("skipped", "skipped"), ("failure", "failed"), ("error", "error")):
                node = case.find(tag)
                if node is not None:
                    state = status
                    messages[key] = node.get("message", "") + "\n" + (node.text or "")
                    if native and tag == "failure":
                        messages[key] += "\n" + (case.findtext("system-out") or "")
            cases[key] = state
    if not cases:
        raise ValueError("No tests reported")
    if "tests" in root.attrib and int(root.attrib["tests"]) != len(cases):
        raise ValueError("Incomplete JUnit report")
    return cases, messages


def compare(before, after):
    """Compare by identity, even when the totals happen to match."""
    changes = {"new_failures": [], "missing": [], "new_skips": [], "pre_existing": [], "fixed": []}
    for name in sorted(before.keys() | after.keys()):
        old, new = before.get(name), after.get(name)
        if new is None:
            changes["missing"].append(name)
        elif new in FAILURES:
            changes["pre_existing" if old == new else "new_failures"].append(name)
        elif new == "skipped" and old != new:
            changes["new_skips"].append(name)
        elif new == "passed" and old in FAILURES:
            changes["fixed"].append(name)
    return changes


def run_check(session, argv, timeout, record, *, quality=False):
    path = f"/tmp/david-{uuid.uuid4().hex}.xml"
    command = [arg.replace("{junit}", path) for arg in argv]
    start = time.monotonic()
    try:
        result = session.run_command(command, timeout=timeout)
    finally:
        record["seconds"] = round(time.monotonic() - start, 3)
    record["returncode"] = result.returncode
    if result.returncode or result.truncated or quality:
        record["excerpt"] = result.output[-2000:].decode("utf-8", "replace")
        record["truncated"] = result.truncated
    if quality:
        if result.returncode in (126, 127):
            raise RuntimeError("Quality command unavailable")
        return {}
    xml = session._execute(["sh", "-ec", 'test -f "$1" && test ! -L "$1" && cat "$1"', "read", path],
                           10, subprocess.DEVNULL, limit=16 * MAX_OUTPUT)
    if xml.returncode or xml.truncated:
        raise RuntimeError("Missing or oversized JUnit report")
    return record_tests(record, xml.output, result.output)


def record_tests(record, xml, output):
    try:
        cases, messages = junit(xml)
    except IncompleteSuite as error:
        summary = re.sub(rb"\x1b\[[0-9;]*m", b"", output[-2000:])
        if (not record["returncode"] and error.missing > 0 and
                re.search(rb"\b%d subtests? passed\b" % error.missing, summary)):
            raise SubtestMismatch(f"JUnit omitted {error.missing} passed subtests") from error
        raise
    record["tests"] = cases
    if record["returncode"] != int(any(status in FAILURES for status in cases.values())):
        raise RuntimeError("Command exit status inconsistent with JUnit results")
    return messages


def verify(fresh, patch, plan, environment, *, cache=None):
    def execute(changes, argv, remaining, record, quality):
        with fresh(seconds=300 + math.ceil(remaining)) as session:
            apply_patch(session, changes)
            return run_check(session, argv, remaining, record, quality=quality)

    return verify_stages(execute, patch, plan, environment, cache=cache)


def verify_stages(execute, patch, plan, environment, *, cache=None):
    """Run one pair at a time. Only original, unpatched suite results are reusable."""
    report = {"status": "BLOCKED", "verified": False, "environment": environment,
              "patch_sha256": hashlib.sha256(patch).hexdigest(), "stages": []}
    stages = report["stages"]
    regression_passed = False

    def finish(status, reason):
        report.update(status=status, reason=reason, verified=status == "VERIFIED")
        report["not_run"] = [name for name, _ in plan.commands()][len(stages):]
        if stages and status not in ("VERIFIED", "PARTIAL", "BLOCKED"):
            last = stages[-1]
            result = last.get("after", last.get("before", {}))
            diff = last.get("comparison", {})
            affected = [test for kind in ("new_failures", "new_skips", "missing")
                        for test in diff.get(kind, [])]
            # Separate a small, untrusted excerpt from the complete local audit.
            hints = [reason, *affected[:8]]
            if messages:
                hints.extend(messages[k] for k in (affected or list(messages))[:3] if k in messages)
            elif result.get("excerpt"):
                hints.append(result["excerpt"])
            report["failure_excerpt"] = "\n".join(hints)[:2000]
        return report

    messages = {}
    try:
        test, source = split_patch(patch, plan)
        for name, argv in plan.commands():
            quality = name.startswith("quality:")
            kind = "quality" if quality else name
            budget = plan.budget(kind)
            stage = {"name": name, "argv": argv, "budget_seconds": budget}
            stages.append(stage)
            # Version 2 reflects the executable /build mount for native dependencies.
            key = hashlib.sha256(json.dumps([2, environment, argv, quality],
                                            sort_keys=True).encode()).hexdigest()
            remaining = budget
            for side in ("before", "after"):
                messages = {}
                record = stage[side] = {}
                baseline = side == "before" and name != "regression"
                saved = cache.get(key) if baseline and cache is not None else None
                if saved is not None:
                    stage[side] = dict(saved, cached=True)
                    continue
                if remaining <= 0:
                    raise TimeoutError("Stage command budget exhausted")
                if name == "regression":
                    changes = test if side == "before" else patch
                elif baseline:
                    changes = b""
                else:
                    # Isolate existing focused suites from the new test. Then
                    # check the integrated patch under normal suite discovery.
                    changes = patch if quality or name == "full" else source
                messages = execute(changes, argv, remaining, record, quality)
                remaining -= record["seconds"]
                if baseline and cache is not None:
                    cache[key] = record
                if name == "regression" and side == "before":
                    if not reproduced(record, messages, plan.expected_failure):
                        return finish("NO_REPRODUCTION", "Expected assertion failure was not reproduced")
                    stage["matched_failure"] = plan.expected_failure
            before, after = stage["before"], stage["after"]
            if quality:
                if after["returncode"]:
                    status = "PARTIAL" if before["returncode"] else "FAILED"
                    return finish(status, f"{name} did not pass")
                continue
            changes = compare(before["tests"], after["tests"])
            stage["comparison"] = changes
            if name == "regression":
                if (before["tests"].keys() != after["tests"].keys()
                        or set(after["tests"].values()) != {"passed"}):
                    return finish("FAILED", "The same regression tests must all pass with the fix")
                regression_passed = True
            elif changes["new_failures"] or changes["new_skips"] or changes["missing"]:
                return finish("REGRESSION", f"{name} introduced failures or lost coverage")
            elif name == "full" and not any(after["tests"].get(k) == "passed" for k in before["tests"]):
                return finish("PARTIAL", "No existing tests passed in the full suite")
            elif name == "full" and plan.repository is not None:
                expected = stages[0]["after"]["tests"].keys()
                if any(after["tests"].get(k) != "passed" or k in before["tests"] for k in expected):
                    return finish("PARTIAL", "Full suite did not discover the new passing regression")
                for earlier in stages[1:-1]:
                    if earlier["before"]["tests"].keys() - before["tests"].keys():
                        return finish("PARTIAL", "Full suite omitted selected existing tests")
        if plan.full is None:
            return finish("PARTIAL", "No full suite configured")
        return finish("VERIFIED", "Regression fixed and no existing tests regressed")
    except InvalidPatch as error:
        return finish("REJECTED", str(error))
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError, ET.ParseError) as error:
        return finish("PARTIAL" if regression_passed else "BLOCKED", str(error)[:500])


def reproduced(record, messages, expected):
    failed = [k for k, state in record["tests"].items() if state == "failed"]
    return (bool(failed) and set(record["tests"].values()) <= {"passed", "failed"}
            and all(expected in messages.get(k, "") for k in failed))
