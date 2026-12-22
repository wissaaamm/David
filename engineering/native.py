"""Trusted plans and test evidence for the non-pytest universal environments."""
import base64
import json
from pathlib import PurePosixPath
import re

from engineering import plan, universal, verification

RULES = {
    "node": "Use node:test and node:assert/strict. Use the project's module format and Node 24-compatible imports.",
    "rust": "Write a Cargo integration test using #[test] and the public crate interface.",
    "go": "Write one standard testing function named TestDavidRegression, in the same package as the example.",
    "java": "Use a public DavidRegressionTest class with public static void main(String[] args) and Java assertions (-ea).",
    "cpp": "Write one CTest regression named DavidRegression using the existing automatically registered test style.",
}
PROMPT = """Write a minimal new regression file for the reported public behavior. Follow the example.
No mocks of the implementation, skips, timing assertions, environment changes or test infrastructure edits.
Use a real assertion that checks the observed value. Predict a specific, stable assertion failure fragment
with the incorrect observed result, not a generic failure, filename, compile error or test name.
If the test cannot run with the described tools or you are unsure, return empty fields. """


def select(runtime, source, example, entries, blob):
    for path in (source, example):
        if (not path or len(path) > 220 or not plan.SAFE_PATH.fullmatch(path)
                or not entries.get(path) or plan.EXCLUDED.intersection(path.lower().split("/"))
                or universal.BY_SUFFIX.get(PurePosixPath(path).suffix) != runtime):
            raise ValueError("Need matching regular implementation and test files")
    if not plan._implementation(PurePosixPath(source)) or source == example:
        raise ValueError("Expected a distinct implementation file")
    path = PurePosixPath(example)
    folder = path.parent
    sample = blob(example).decode()
    if runtime == "go":
        if (not entries.get("go.mod") or not example.endswith("_test.go")
                or folder != PurePosixPath(source).parent or source.endswith("_test.go")):
            raise ValueError("Need a Go module and an existing test in the affected package")
        test = folder / "david_regression_test.go"
    elif runtime == "rust":
        if not entries.get("Cargo.toml") or not entries.get("src/lib.rs"):
            raise ValueError("Need a root Cargo library with integration tests")
        if folder != PurePosixPath("tests"):
            raise ValueError("Need an existing Cargo integration test")
        test = folder / "david_regression.rs"
    elif runtime == "node":
        if "node:test" not in sample:
            raise ValueError("Existing tests do not establish use of node:test")
        test = folder / ("david-regression.test" + path.suffix)
    elif runtime == "java":
        if (not example.startswith("src/test/java/") or not example.endswith("Test.java")
                or not source.startswith("src/main/java/") or not re.search(r"static\s+void\s+main\s*\(", sample)):
            raise ValueError("Need standalone JDK tests in src/test/java")
        test = folder / "DavidRegressionTest.java"
    elif runtime == "cpp":
        if not entries.get("CMakeLists.txt") or path.suffix not in (".c", ".cc", ".cpp", ".cxx"):
            raise ValueError("Need a CMake project with CTest sources")
        stem = "test_david_regression" if path.stem.startswith("test_") else "david_regression"
        if path.stem.endswith("_test"):
            stem += "_test"
        test = folder / (stem + path.suffix)
    else:
        raise ValueError("No native test plan")
    if str(test) in entries or any(p.startswith(str(test) + "/") for p in entries):
        raise ValueError("Regression path already exists")
    return str(test)


def generate(repo, commit, runtime, source, test, example, signature):
    if (not 6 <= len(signature) <= 256 or "\n" in signature or "\0" in signature
            or signature.lower() in {"assertion failed", "assertionerror", "test failed"}):
        raise ValueError("Expected a specific assertion failure fragment")

    def command(stage):
        return ["david-native", runtime, stage, test, example, "{report}"]

    return verification.Plan([source], test, signature, command("regression"), full=command("full"),
                             repository=repo, commit=commit, runtime=runtime)


def go_report(text):
    cases, output, packages = {}, {}, {}
    for line in text.splitlines():
        event = json.loads(line)
        if not isinstance(event, dict) or not isinstance(event.get("Action"), str):
            raise ValueError("Invalid Go test event")
        package, action = event.get("Package"), event["Action"]
        if not isinstance(package, str) or not package or action.startswith("build-") or event.get("FailedBuild"):
            raise ValueError("Go build did not complete")
        name = event.get("Test")
        key = package + "::" + (name or "")
        if action == "output":
            output[key] = (output.get(key, "") + event["Output"])[-8000:]
        elif action in ("run", "start"):
            group, identity = (cases, key) if name else (packages, package)
            if identity in group:
                raise ValueError("Duplicate Go test or package")
            group[identity] = None
        elif action in ("pass", "fail", "skip"):
            group, identity = (cases, key) if name else (packages, package)
            if identity not in group or group[identity] is not None:
                raise ValueError("Incomplete Go test stream")
            group[identity] = {"pass": "passed", "fail": "failed", "skip": "skipped"}[action]
    if not packages or None in packages.values() or None in cases.values():
        raise ValueError("Missing Go test results")
    for package, state in packages.items():
        failed = any(v == "failed" and k.startswith(package + "::") for k, v in cases.items())
        if failed != (state == "failed"):
            raise ValueError("Go package failure without matching test evidence")
    return cases, output


def rust_report(text):
    cases, messages = {}, {}
    group = count = None
    for line in text.splitlines():
        heading = re.match(r"\s*(?:Running (.+?) \([^)]*\)|Doc-tests (.+))$", line)
        if heading:
            group = heading[1] or ("doc " + heading[2])
        elif match := re.fullmatch(r"running (\d+) tests?", line):
            if not group or count is not None:
                raise ValueError("Missing Cargo target")
            count = int(match[1])
        elif match := re.fullmatch(r"test (.+?) \.\.\. (ok|FAILED|ignored)(?:, .*)?", line):
            key = f"{group}::{match[1]}"
            if count is None or key in cases:
                raise ValueError("Ambiguous Rust test")
            cases[key] = {"ok": "passed", "FAILED": "failed", "ignored": "skipped"}[match[2]]
            count -= 1
            if match[2] == "FAILED":
                marker = f"---- {match[1]} stdout ----"
                messages[key] = text.partition(marker)[2].split("\n\nfailures:")[0].split("\n---- ")[0][:8000]
        elif line.startswith("test result:"):
            if count != 0:
                raise ValueError("Incomplete Rust test results")
            group = count = None
    if count is not None or group is not None:
        raise ValueError("Truncated Rust test results")
    return cases, messages


def java_report(text):
    cases, messages = {}, {}
    for line in text.splitlines():
        name, status, data = line.split(" ", 2)
        if name in cases or status not in ("0", "1"):
            raise ValueError("Invalid Java test result")
        message = base64.b64decode(data, validate=True).decode("utf-8", "replace")
        if status == "1" and "java.lang.AssertionError" not in message:
            raise ValueError("Java test exited without an assertion")
        cases[name] = "passed" if status == "0" else "failed"
        messages[name] = message
    return cases, messages


def results(runtime, code, report, record):
    if runtime in ("cpp", "node"):
        cases, messages = verification.junit(report, native=True)
        expected = 8 if runtime == "cpp" else 1
    else:
        parser = {"rust": rust_report, "go": go_report, "java": java_report}[runtime]
        cases, messages = parser(report.decode("utf-8", "replace"))
        expected = 101 if runtime == "rust" else 1
    failed = any(state in verification.FAILURES for state in cases.values())
    if not cases or code != (expected if failed else 0):
        raise ValueError("Missing tests or inconsistent native test exit status")
    record.update(tests=cases, returncode=int(failed), native_exit=code)
    return messages
