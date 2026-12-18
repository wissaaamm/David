"""Inspect a pinned public repository or exercise its environment without a model."""

import argparse
from dataclasses import asdict
import json
from pathlib import Path
import re
import subprocess
import xml.etree.ElementTree as ET

from engineering import environment, runner, sandbox, verification


# Let pytest collect normally so broken imports surface. Limit test execution
# without turning a repository-provided node ID into a command-line option.
PYTEST = verification.PYTEST_REPORTER + """
class Sample:
    @pytest.hookimpl(trylast=True)
    def pytest_collection_modifyitems(self, items):
        del items[3:]
sys.exit(pytest.main(["-q", "--junitxml=" + sys.argv[1]], plugins=[SubtestIds(), Sample()]))
"""
IMPORT = """
import importlib, pathlib, re, tomllib
path = pathlib.Path("pyproject.toml")
if path.is_file():
    name = tomllib.loads(path.read_text(encoding="utf-8-sig")).get("project", {}).get("name", "")
    name = re.sub("[-.]+", "_", name)
    if name.isidentifier() and any((root / name / "__init__.py").is_file()
                                   or (root / (name + ".py")).is_file()
                                   for root in [pathlib.Path("."), pathlib.Path("src")]):
        importlib.import_module(name)
        print(name)
"""
PHP_PG = """$db = pg_connect('application_name=david');
if (!$db || pg_fetch_result(pg_query($db, 'SELECT 1'), 0, 0) !== '1') exit(1);"""
PY_PG = """try:
    import psycopg as driver
except ImportError:
    import psycopg2 as driver
with driver.connect("application_name=david") as conn, conn.cursor() as cur:
    cur.execute("SELECT 1")
    assert cur.fetchone() == (1,)
"""


def _probe(session, name, argv, timeout=20):
    result = session.run_command(argv, timeout=timeout)
    if result.returncode or result.truncated:
        raise RuntimeError(f"{name} failed ({result.returncode}): {result.output[-400:]!r}")
    return result.output.decode("utf-8", "replace").strip()


def _phpunit(session, profile):
    base = ["php", "vendor/bin/phpunit"]
    if profile == "laravel-database":
        base.extend(["--no-configuration", "tests/Database/DatabaseEloquentMorphTest.php"])
    listing = _probe(session, "PHPUnit discovery", [*base, "--list-tests"], 45)
    match = re.search(r"^\s*- [^\n]+::([a-zA-Z_][a-zA-Z_0-9]*)", listing, re.M)
    if not match:
        raise RuntimeError("PHPUnit found no runnable tests")
    return [*base, "--filter", "::" + match[1] + r"\b", "--log-junit", "{junit}"]


def check(session, details, *, postgres=False, targeted=None):
    """Probe only a disposable original. A failing assertion can be the assigned bug."""
    runtime = details["runtime"]
    if runtime == "python":
        details["version"] = _probe(session, "Python", ["python", "-V"])
        _probe(session, "Installed packages", ["python", "-m", "pip", "check"])
        details["pytest_version"] = _probe(session, "pytest version", [
            "python", "-c", "import pytest; print(pytest.__version__)"])[:64]
        details["imported"] = _probe(session, "Project import", ["python", "-c", IMPORT])[:128]
        if postgres:
            _probe(session, "PostgreSQL", ["python", "-c", PY_PG])
        if not targeted:
            targeted = ["python", "-c", PYTEST, "{junit}"]
    elif runtime == "php":
        details["version"] = _probe(session, "PHP", ["php", "-r", "echo PHP_VERSION;"])
        if details["profile"]:
            _probe(session, "Composer autoload", ["php", "-r", "require 'vendor/autoload.php';"])
        if postgres:
            _probe(session, "PostgreSQL", ["php", "-r", PHP_PG])
        if not targeted:
            targeted = _phpunit(session, details["profile"])
    elif not targeted:
        raise ValueError(f"{runtime} requires a trusted plan with a targeted JUnit command")
    record = {}
    try:
        messages = verification.run_check(session, targeted, 60, record)
    except verification.SubtestMismatch:
        raise
    except (RuntimeError, ValueError, ET.ParseError) as error:
        excerpt = record.get("excerpt", "")[-400:]
        raise RuntimeError(f"Test discovery or execution failed: {error}. {excerpt}") from error
    cases = record["tests"]
    details["sample"] = {state: sum(value == state for value in cases.values())
                         for state in ("passed", "failed", "skipped", "error")}
    for case, state in cases.items():
        if state == "error" or (state == "failed" and re.search(
                r"ModuleNotFoundError|ImportError|SyntaxError|No module named", messages[case])):
            raise RuntimeError(f"Test environment failed in {case[:140]}: {messages[case][:300]}")
    if not any(value in ("passed", "failed") for value in cases.values()):
        raise RuntimeError("No tests executed during preflight")
    details["status"] = "READY"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--commit", required=True)
    parser.add_argument("--runtime", default="auto", choices=["auto", *sandbox.IMAGES])
    parser.add_argument("--deps", default="auto", choices=environment.PROFILES)
    parser.add_argument("--postgres", action="store_true")
    parser.add_argument("--plan", type=Path, help="Use targeted tests from a trusted verification plan")
    parser.add_argument("--detect-only", action="store_true")
    parser.add_argument("--refresh-deps", action="store_true")
    args = parser.parse_args(argv)
    details = dict(repository=args.repo, commit=args.commit, postgres=args.postgres)
    try:
        if args.detect_only:
            with runner.checkout(args.repo, args.commit) as tree:
                selection, _ = runner.inspect_tree(tree, args.commit, args.repo, args.runtime, args.deps)
                details.update(asdict(selection), status="DETECTED")
        else:
            plan = None
            if args.plan:
                from engineering.verify import load_plan
                plan = load_plan(args.plan)
                plan.check_target(args.repo, args.commit, args.runtime)
            def planner(tree, selection, blob):
                plan.check_target(args.repo, args.commit, selection.runtime)
                return plan

            with runner.preflighted_repository(args.repo, args.commit, args.runtime, profile=args.deps,
                                               postgres=args.postgres, refresh=args.refresh_deps,
                                               details=details, planner=planner if plan else None):
                pass
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        details.update(status="BLOCKED", reason=str(error)[:1000])
    print(json.dumps(details, indent=2))
    return int(details["status"] == "BLOCKED")


if __name__ == "__main__":
    raise SystemExit(main())
