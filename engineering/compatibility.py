"""Check pinned, unmodified tests through David's universal runner before model review."""
from collections import defaultdict
from pathlib import PurePosixPath
import re
import subprocess
from threading import BoundedSemaphore
from xml.etree import ElementTree

from engineering import offline, plan, runner, universal, verification


# Collection workers also fetch public metadata. Limit simultaneous offline snapshots.
CAPACITY = BoundedSemaphore(2)
TIMEOUT = 45
MISSING = re.compile(r"""(?:Cannot find (?:package|module)|No module named) ['"]([@a-zA-Z0-9._/-]{1,140})['"]""")


def command(runtime, target):
    if not plan.SAFE_PATH.fullmatch(target) or ".." in PurePosixPath(target).parts:
        raise ValueError("Unsafe test target")
    if runtime == "python":
        return ["python", "-c", verification.PYTEST_MAIN, "-q", "--junitxml={junit}", target]
    # Go and CTest regression mode would select only the future generated test.
    # The native verifier requires a working full suite for these runtimes.
    stage = "regression" if runtime in ("node", "java") else "full"
    return ["david-native", runtime, stage, target, target, "{report}"]


def probe(session, runtime, target):
    record = {}
    failure = ""
    try:
        session.execute(b"", command(runtime, target), 120 if runtime == "go" else TIMEOUT, record)
    except (TimeoutError, subprocess.TimeoutExpired):
        failure = "baseline timed out"
    except (RuntimeError, ValueError, ElementTree.ParseError, KeyError):
        failure = "build or test collection unavailable"
    output = record.get("excerpt", "")
    states = set(record.get("tests", {}).values())
    if failure or record.get("returncode") or "passed" not in states:
        if missing := MISSING.search(output):
            return "missing module " + missing[1]
        if "ERR_UNKNOWN_FILE_EXTENSION" in output:
            return "unsupported test file extension"
        if "ImportError while loading conftest" in output:
            return "pytest configuration failed to import"
        if "CMake Error at" in output:
            return "CMake configuration failed"
        if "SyntaxError" in output:
            return "test syntax incompatible with the runner"
        if failure:
            return failure
        if "passed" not in states:
            return "no passing tests in baseline"
        # Ordinary assertion failures may be the actual reported defect.
        if states - {"passed", "failed", "skipped"}:
            return "incomplete baseline"
    return ""


def check(rows, resolve=False):
    """Group equivalent targets within one immutable revision. Never cache across runs."""
    groups = defaultdict(lambda: defaultdict(list))
    for row in rows:
        runtime = universal.runtime_for(row)
        if not runtime or row["status"] != "ELIGIBLE" or row["hold"] or row["missing"]:
            continue
        target = row["match"]["test"]
        key = target if runtime in ("python", "node", "java") else "*"
        groups[row["repo"], row["commit"], runtime][key].append(row)
    for (repo, commit, runtime), targets in groups.items():
        with CAPACITY, runner.checkout(repo, commit) as tree, offline.snapshot(tree, commit, runtime) as session:
            if resolve:
                session.prepare(commit)
            for group in targets.values():
                target = group[0]["match"]["test"]
                reason = probe(session, runtime, target)
                for row in group:
                    row["offline_check"] = dict(runtime=runtime, target=target, outcome=reason or "runnable")
                    if resolve and session.bundle:
                        row["offline_check"]["bundle"] = session.bundle
                    if reason:
                        row.update(status="HELD", hold=f"Offline {runtime} check: {reason}")
