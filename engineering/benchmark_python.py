"""Exercise Hydrogen Low on a disposable Python fixture. No GitHub access needed."""

import argparse
import asyncio
import hashlib
import io
import json
import tarfile
import time
from contextlib import contextmanager
from dataclasses import asdict
from functools import partial
from pathlib import Path
from tempfile import TemporaryFile, mkdtemp

from engineering.agent import RUNS
from engineering.providers import select_model
from engineering import verification
from engineering.sandbox import image_ids, sandbox
from engineering.tools import AgentTools
from engineering.verify import verification_slot


FILES = {
    "pagination.py": '''def page_count(total, page_size):
    """Return the number of pages needed for a nonnegative integer item count."""
    if total < 0 or page_size <= 0:
        raise ValueError("invalid pagination arguments")
    if total == 0:
        return 0
    return total // page_size + 1
''',
    "test_pagination.py": '''import pytest

from pagination import page_count


def test_empty():
    assert page_count(0, 10) == 0


def test_partial_page():
    assert page_count(21, 10) == 3


@pytest.mark.parametrize("total,size", [(-1, 10), (1, 0), (1, -1)])
def test_invalid(total, size):
    with pytest.raises(ValueError):
        page_count(total, size)
''',
}

TASK = """A paginator shows a blank last page. With 20 items and a page size of 10,
page_count should return 2. Inspect the project and add one pytest regression
in a new test_regression.py. Run python -m pytest -q and observe the failure
before fixing the implementation. Preserve existing tests and support all
nonnegative integer counts. Rerun the suite and review the diff. Use edit_file
for edits. Stop when done and summarize your results."""


@contextmanager
def fixture(**limits):
    with TemporaryFile() as stream:
        with tarfile.open(fileobj=stream, mode="w") as archive:
            for name, source in FILES.items():
                data = source.encode()
                info = tarfile.TarInfo(name)
                info.size = len(data)
                archive.addfile(info, io.BytesIO(data))
        stream.seek(0)
        with sandbox("python", stream, **limits) as session:
            yield session


async def attempt(provider, model, directory, report):
    started = time.monotonic()
    with fixture() as session:
        tools = AgentTools(session)

        def call(name, arguments):
            entry = {"operation": name, "arguments": arguments}
            report["trace"].append(entry)
            print(len(report["trace"]), name, arguments.get("path", arguments.get("argv", "")),
                  flush=True)
            value = tools.call(name, arguments)
            if name == "run_command":
                entry["result"] = value
            return value

        try:
            result = await provider.run(model, TASK, call)
            report.update(asdict(result))
        finally:
            report["elapsed_seconds"] = round(time.monotonic() - started, 2)
            patch = tools.call("get_diff", {})
            (directory / "changes.patch").write_bytes(patch.encode())


BOUNDARIES = """from pagination import page_count
checked = 0
for size in (1, 2, 3, 10, 17, 10**20):
    for total in (0, 1, size - 1, size, size + 1, size * 9, 10**50 + 1):
        pages, remainder = divmod(total, size)
        assert page_count(total, size) == pages + bool(remainder), (total, size)
        checked += 1
print(checked)
"""


PYTEST = ["python", "-m", "pytest", "-q", "--junitxml={junit}"]
PLAN = verification.Plan(
    sources=["pagination.py"], test="test_regression.py", expected_failure="assert 3 == 2",
    regression=[*PYTEST, "test_regression.py"],
    targeted=[*PYTEST, "test_pagination.py::test_partial_page"],
    module=[*PYTEST, "test_pagination.py"], full=PYTEST,
    quality={"boundary_checks": ["python", "-c", BOUNDARIES]},
)


def verify(patch, evidence, *, use_cache=True):
    verification.split_patch(patch, PLAN)
    with verification_slot(use_cache=use_cache) as cache:
        images = image_ids("python")
        identity = {"fixture": hashlib.sha256(json.dumps(FILES, sort_keys=True).encode()).hexdigest(),
                    "images": images}
        evidence.update(verification.verify(partial(fixture, images=images), patch, PLAN, identity,
                                            cache=cache))
    if not evidence["verified"]:
        raise RuntimeError(evidence["reason"])


async def attempt_live():
    from engineering.providers.agy import connect

    RUNS.mkdir(parents=True, exist_ok=True)
    directory = Path(mkdtemp(prefix="python-", dir=RUNS))
    print(directory, flush=True)
    report = dict(provider="agy", task=TASK, trace=[], status="incomplete")
    try:
        async with connect() as provider:
            model = select_model(await provider.list_models(), "gemini-4-hydrogen", "low")
            report["model"] = model
            await attempt(provider, model, directory, report)
            report["status"] = "unverified"
    finally:
        (directory / "result.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    return directory / "changes.patch"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--verify", type=Path, metavar="PATCH",
                        help="Replay an existing benchmark patch without contacting Antigravity")
    parser.add_argument("--no-cache", action="store_true")
    args = parser.parse_args()
    path = args.verify or asyncio.run(attempt_live())
    evidence = {"verified": False}
    try:
        verify(path.read_bytes(), evidence, use_cache=not args.no_cache)
    finally:
        serialized = json.dumps(evidence, indent=2)
        print(serialized)
        if not args.verify:
            path.with_name("verification.json").write_text(serialized, encoding="utf-8")


if __name__ == "__main__":
    main()
