import json
import os
import subprocess
import tempfile
import unittest
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from engineering import runner, sandbox, verification, verify


SOURCE = b"""diff --git a/calc.py b/calc.py
--- a/calc.py
+++ b/calc.py
@@ -1 +1 @@
-value = 3
+value = 2
"""
TEST = b"""diff --git a/test_new.py b/test_new.py
new file mode 100644
--- /dev/null
+++ b/test_new.py
@@ -0,0 +1,2 @@
+from calc import value
+def test_new(): assert value == 2
"""
PATCH = SOURCE + TEST
PLAN = verification.Plan(
    sources=["calc.py"], test="test_new.py", expected_failure="assert 3 == 2",
    regression=["pytest", "test_new.py", "--junitxml={junit}"],
    targeted=["pytest", "test_existing.py::test_first", "--junitxml={junit}"],
    module=["pytest", "test_existing.py", "--junitxml={junit}"],
    full=["pytest", "--junitxml={junit}"],
)


def report(name="first", body=""):
    return f'<testsuite><testcase classname="app" name="{name}">{body}</testcase></testsuite>'.encode()


FAIL = report("new", '<failure message="assert 3 == 2"/>')
PASS = report("new")


class ComparisonTests(unittest.TestCase):
    def test_stable_ids_and_preexisting_failures(self):
        before = dict(a="passed", b="failed", c="passed", d="passed", e="error", f="skipped")
        after = dict(a="failed", b="passed", c="skipped", other="passed", e="error", f="skipped")
        self.assertEqual(verification.compare(before, after), {
            "new_failures": ["a"], "new_skips": ["c"], "missing": ["d"],
            "pre_existing": ["e"], "fixed": ["b"],
        })

    def test_nested_junit_and_invalid_reports(self):
        xml = b"<testsuites>" + report("problem", "<error/>") + report("skip", "<skipped/>")
        cases, _ = verification.junit(xml + b"</testsuites>")
        self.assertEqual(cases, {"app::problem": "error", "app::skip": "skipped"})
        for invalid in (b"<testsuite/>", b"<other/>", b"<testsuites>"+PASS+PASS+b"</testsuites>",
                        PASS.replace(b"<testsuite>", b'<testsuite tests="2">'),
                        b"<!DOCTYPE testsuite>"+PASS, report("")):
            with self.assertRaises(ValueError):
                verification.junit(invalid)

    def test_reject_protected_edits_and_wrong_paths(self):
        for change in (SOURCE, TEST, PATCH + TEST, PATCH.replace(b"calc.py", b"test_old.py"),
                       PATCH.replace(b"new file mode 100644\n", b""),
                       PATCH.replace(b"+++ b/calc.py", b"+++ b/other.py")):
            self.assertEqual(verification.verify(Mock(), change, PLAN, {})["status"], "REJECTED")
        for path in ("tests/helper.py", "src/FooTest.php", "pytest.ini", "../a.py", "conftest.py"):
            with self.assertRaises(ValueError):
                replace(PLAN, sources=[path])

    def test_trusted_configuration(self):
        for bad in (dict(budgets={"module": 301}), dict(budgets={"other": 1}),
                    dict(expected_failure=""), dict(full=["pytest"]), dict(regression=["{junit}"])):
            with self.assertRaises(ValueError):
                replace(PLAN, **bad)

    def test_exclusive_slot_and_persistence(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with verify.verification_slot(root) as cache:
                cache["a"] = {"tests": {"case": "passed"}}
                with self.assertRaisesRegex(RuntimeError, "Another verification"):
                    with verify.verification_slot(root):
                        self.fail()
            with verify.verification_slot(root) as cache:
                self.assertEqual(cache.get("a"), {"tests": {"case": "passed"}})
            with verify.verification_slot(root, use_cache=False) as cache:
                self.assertIsNone(cache)


class PipelineTests(unittest.TestCase):
    def run_plan(self, results, plan=PLAN, **options):
        self.sessions = []
        commands = iter(results)

        @contextmanager
        def fresh(seconds):
            session = Mock(seconds=seconds)
            self.sessions.append(session)
            xml = next(commands)
            if isinstance(xml, Exception):
                session.run_command.side_effect = xml
            else:
                code = int(b"<failure" in xml or b"<error" in xml)
                session.run_command.return_value = sandbox.Result(code, b"output", False)
                session._execute.return_value = sandbox.Result(0, xml, False)
            yield session

        with patch.object(verification, "apply_patch") as apply:
            result = verification.verify(fresh, PATCH, plan, options.pop("environment", {}), **options)
            self.patches = [call.args[1] for call in apply.call_args_list]
        return result

    def test_order_patch_isolation_and_budgets(self):
        result = self.run_plan([FAIL, PASS] + [report()] * 6)
        self.assertTrue(result["verified"])
        self.assertEqual(self.patches, [TEST, PATCH, b"", SOURCE, b"", SOURCE, b"", PATCH])
        self.assertEqual([s["budget_seconds"] for s in result["stages"]], [30, 120, 300, 900])
        self.assertEqual(self.sessions[-1].seconds, 1200)

    def test_generated_plan_requires_full_discovery(self):
        plan = replace(PLAN, repository="org/repo", commit="a"*40, runtime="python", module=None)
        both = report().replace(b"</testsuite>", b'<testcase classname="app" name="new"/></testsuite>')
        for targeted, full, status in ((report(), both, "VERIFIED"), (report(), report(), "PARTIAL"),
                                       (report("extra"), both, "PARTIAL")):
            with self.subTest(status=status, targeted=targeted):
                result = self.run_plan([FAIL, PASS, targeted, targeted, report(), full], plan)
                self.assertEqual(result["status"], status)
        self.assertEqual(self.sessions[0].run_command.call_args.kwargs["timeout"], 30)

    def test_regression_gate(self):
        for results, expected in (([PASS], "NO_REPRODUCTION"),
                                  ([report("new", "<failure>unrelated</failure>")], "NO_REPRODUCTION"),
                                  ([FAIL, FAIL], "FAILED"), ([FAIL, report("other")], "FAILED"),
                                  ([FAIL, report("new", "<skipped/>")], "FAILED"),
                                  ([b"bad xml"], "BLOCKED"), ([TimeoutError()], "BLOCKED")):
            with self.subTest(expected=expected):
                self.assertEqual(self.run_plan(results)["status"], expected)
                self.assertEqual(len(self.sessions), len(results))

    def test_costly_suites_never_run_on_failure_or_coverage_loss(self):
        for bad in (report(body="<failure/>"), report(body="<skipped/>"), report("replacement")):
            result = self.run_plan([FAIL, PASS, report(), bad])
            self.assertEqual(result["status"], "REGRESSION")
            self.assertEqual(len(self.sessions), 4)
            self.assertEqual(result["not_run"], ["module", "full"])
            self.assertIn("app::first", result["failure_excerpt"])

    def test_invalid_diff_stops_before_dependency_preparation(self):
        with tempfile.TemporaryDirectory() as tmp, patch("builtins.print"):
            root = Path(tmp)
            path = root / "changes.patch"
            path.write_bytes(TEST)
            args = SimpleNamespace(repo="org/repo", commit="a"*40, runtime="php", deps="composer",
                                   postgres=True, no_cache=False)
            with patch.object(runner, "prepared_repository") as prepare:
                self.assertFalse(verify.repository(args, PLAN, path, root))
                prepare.assert_not_called()
            self.assertEqual(json.loads((root/"verification.json").read_text())["status"], "REJECTED")

    def test_setup_timeout_and_unavailable_full_suite(self):
        plan = replace(PLAN, module=None, targeted=None)
        result = self.run_plan([FAIL, PASS, report(), TimeoutError("time limit")], plan)
        self.assertEqual(result["status"], "PARTIAL")
        self.assertFalse(result["verified"])
        self.assertEqual(result["stages"][-1]["name"], "full")

    def test_regression_failure_excerpt_is_bounded(self):
        bad = report(body="<failure>" + "x"*5000 + "</failure>")
        result = self.run_plan([FAIL, PASS, report(), bad])
        self.assertEqual(len(result["failure_excerpt"]), 2000)

    def test_quality_failure_blocks_success(self):
        plan = replace(PLAN, targeted=None, module=None, quality={"lint": ["lint"]})
        result = self.run_plan([FAIL, PASS, report(), report(), report(), FAIL], plan)
        self.assertEqual(result["status"], "FAILED")
        self.assertIn("quality:lint", result["reason"])

    def test_partial_and_preexisting(self):
        timeout = subprocess.TimeoutExpired("pytest", 120)
        result = self.run_plan([FAIL, PASS, timeout])
        self.assertEqual(result["status"], "PARTIAL")
        self.assertFalse(result["verified"])
        previous = report(body="<failure/>")
        result = self.run_plan([FAIL, PASS, previous, previous], replace(PLAN, module=None, full=None))
        self.assertEqual(result["status"], "PARTIAL")
        self.assertEqual(result["stages"][-1]["comparison"]["pre_existing"], ["app::first"])

    def test_cache_is_bound_to_inputs_and_only_reuses_baselines(self):
        cache = {}
        plan = replace(PLAN, targeted=None, module=None)
        self.run_plan([FAIL, PASS, report(), report()], plan, cache=cache)
        result = self.run_plan([FAIL, PASS, report()], plan, cache=cache)
        self.assertTrue(result["stages"][-1]["before"]["cached"])
        self.assertEqual(self.patches, [TEST, PATCH, PATCH])
        for identity in ({"commit": "different"}, {"images": {"python": "sha256:new"}},
                         {"dependencies_sha256": "changed"}):
            self.run_plan([FAIL, PASS, report(), report()], plan, cache=cache, environment=identity)
            self.assertEqual(len(self.sessions), 4)
        self.run_plan([FAIL, PASS, report(), report()], replace(plan, full=["new", "{junit}"]), cache=cache)
        self.assertEqual(len(self.sessions), 4)

    def test_blocked_setup_has_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            args = SimpleNamespace(repo="a/b", commit="a"*40, runtime="python", deps=None,
                                   postgres=False, no_cache=False)
            with patch("builtins.print"):
                self.assertFalse(verify.repository(args, PLAN, root/"missing", root))
            self.assertEqual(json.loads((root/"verification.json").read_text())["status"], "BLOCKED")


@unittest.skipUnless(os.getenv("DAVID_DOCKER_TEST") == "1", "requires local Docker")
class DockerVerificationTests(unittest.TestCase):
    def test_saved_snapshot_end_to_end(self):
        # A local Git snapshot exercises the real runner without downloading a repository.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            git = ["git", "-C", str(root)]
            env = runner._git_env()
            subprocess.run([*git, "init", "-q", "--template="], check=True, env=env)
            (root/"calc.py").write_bytes(b"value = 3\n")
            (root/"test_existing.py").write_bytes(
                b"from calc import value\ndef test_first(): assert value > 0\n")
            subprocess.run([*git, "-c", "core.autocrlf=false", "add", "."], check=True, env=env)
            sha = subprocess.check_output([*git, "write-tree"], text=True, env=env).strip()
            images = sandbox.image_ids("python")

            def fresh(seconds):
                return runner._snapshot(root, sha, "python", seconds=seconds, images=images)

            pytest = ["python", "-m", "pytest", "-q", "--junitxml={junit}"]
            plan = replace(PLAN, regression=[*pytest, PLAN.test], targeted=None, module=None,
                           full=pytest)
            result = verification.verify(fresh, PATCH, plan, {"tree": sha, "images": images})
            self.assertTrue(result["verified"], result)
            self.assertEqual(len(result["stages"][-1]["after"]["tests"]), 2)
