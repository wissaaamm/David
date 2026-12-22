"""Exercise the discovery handoff without network access or nested containers."""
from contextlib import nullcontext
import io
import json
from pathlib import Path
import tarfile
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from discovery import leads, shortlist
from engineering import offline, offline_check, offline_engineer, review, runner, verification
from orchestration import benchmark as bench
from orchestration.state import BudgetStop, state


def lead():
    row = leads.Lead("org/sample", "a" * 40, "correctness", "Incorrect increment",
                     "counter.py", 2, "increment", evidence="increment(1) returns 1",
                     check="Test increment(1)").record()
    return dict(row, selection="Overall", assessment={"verdict": "INVESTIGATE"})


def scan(row):
    return dict(id=1, model="test", calls=1, uncertain=False, tokens=100, leads=[row])


def options():
    return SimpleNamespace(max_tokens=20000, max_calls=12, max_attempts=3, retry_blocked=False)


class BenchmarkTests(unittest.TestCase):
    def test_only_actionable_reviewed_leads(self):
        self.assertTrue(bench.eligible(lead()))
        for change in (dict(status="HELD"), dict(hold="another PR"), dict(missing=["test"]),
                       dict(assessment={}), dict(assessment={"verdict": "PASS_OVER"})):
            self.assertFalse(bench.eligible(dict(lead(), **change)))

    def test_changed_head_blocks_handoff(self):
        with patch.object(bench.opportunities, "collect", return_value=([dict(lead(), commit="b"*40)], "")):
            with self.assertRaisesRegex(ValueError, "Refresh"):
                bench.investigate(Path.cwd(), Mock(), lead(), "test")

    def test_unsupported_plan_does_not_fall_back_to_python(self):
        with patch.object(bench, "investigate", return_value={}), patch.object(
                bench, "ask", return_value=dict(decision="READY", reason="bug", actual="1", expected="2",
                                               regression_test="test", root_cause="cause")):
            job = {}
            bench.run_job(None, None, None, dict(lead(), language="Go"), "test", Mock(), job)
            self.assertEqual(job["status"], "MANUAL")

    def test_usage_survives_resume_and_no_double_counting(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(bench, "github_client"), patch.object(
                bench.shutil, "which", return_value="codex"), patch.object(bench, "investigate", return_value={}), \
                patch.object(bench, "Codex") as model:
            client = model.return_value
            client.ask.return_value = dict(decision="PASS", reason="no contract", actual="", expected="",
                                           root_cause="", regression_test="")
            client.usage = dict(input_tokens=11, cached_input_tokens=2, output_tokens=4)
            for _ in range(2):
                report = bench.benchmark(Path(tmp), scan(lead()), options())
                self.assertEqual(report["tokens"], 115)
                self.assertIsNone(report["tokens_per_verified_patch"])
                self.assertEqual(report["jobs"][0]["status"], "PASS_OVER")
                self.assertEqual((report["investigated"], report["implementations"]), (1, 0))
            client.ask.assert_called_once()
            info = scan(lead())
            info["uncertain"] = True
            with self.assertRaises(BudgetStop):
                bench.benchmark(Path(tmp), info, options())

    def test_rate_counts_distinct_verified_patches_even_if_review_blocks(self):
        with tempfile.TemporaryDirectory() as tmp, state(Path(tmp) / "db") as db:
            job = dict(status="REQUEST_CHANGES", verified_sha256="abc")
            info = scan(lead())
            report = bench.save(Path(tmp), db, info, [job, job])
            self.assertEqual((report["verified"], report["approved"]), (1, 0))
            self.assertEqual(report["tokens_per_verified_patch"], 100)
            db.execute("INSERT INTO calls(phase,step,fingerprint) VALUES ('engineering','a','b')")
            self.assertIsNone(bench.save(Path(tmp), db, info, [job])["tokens_per_verified_patch"])

    def test_dashboard_does_not_fall_back_to_agent_or_engineer_stale_work(self):
        import asyncio
        import david
        report = dict(title="Incorrect increment", actual="returns 1", expected="returns 2",
                      issue_number=8, commit="a"*40, regression_test="increment(1)",
                      evidence=[dict(path="counter.py")])
        args = SimpleNamespace(universal=True, evaluation_model="model", review_model="review",
                               review_effort="high")
        journal = Mock()
        row = dict(lead(), number=8, key="org/sample/issue:8")
        root = Path.cwd()

        def approve(parent, row, context, diagnosis, request, journal, job, model, **kwargs):
            self.assertTrue(kwargs["dashboard"])
            self.assertEqual((model, kwargs["effort"]), ("review", "high"))
            job.update(directory="run-1", status="APPROVED", patch="changes.patch")

        with patch.object(david.plan, "candidate", return_value=report), patch.object(
                bench, "github_client"), patch.object(bench.opportunities, "collect") as collect, patch.object(
                bench, "evidence", return_value={}), patch.object(offline_engineer, "run", side_effect=approve) as run:
            for changed in (dict(commit="b"*40), dict(status="HELD"), dict(path="other.py")):
                collect.return_value = [dict(row, **changed)], ""
                with self.assertRaisesRegex(ValueError, "re-evaluation"):
                    asyncio.run(david.engineer(root, args, "org/sample", report, journal))
            run.assert_not_called()
            def matching(repo, github, *, source_factory, cache_dir):
                source_factory(None, repo)
                return [row], ""

            collect.side_effect = matching
            with patch.object(bench.retrieval, "DiscoverySource"):
                path = asyncio.run(david.engineer(root, args, "org/sample", report, journal))
            self.assertEqual(path, root / "workspace/engineering/run-1/changes.patch")

    def test_preflight_reports_the_cause_without_forwarding_process_output(self):
        with patch.object(offline, "staging_root", return_value=None), patch.object(
                offline.subprocess, "run") as probe:
            probe.return_value = SimpleNamespace(returncode=1, stdout=b"",
                stderr=b"host details\nDocker Engine is unavailable. Start Docker Desktop.\n")
            self.assertEqual(offline.preflight_error("cpp"), "Docker Engine is unavailable. Start Docker Desktop.")
            probe.return_value.stderr = b"host details\nRequired Docker image is missing: opensource-go:1"
            self.assertIn("opensource-go:1", offline.preflight_error("go"))
            probe.return_value.stderr = b"host details"
            self.assertNotIn("host details", offline.preflight_error("go"))
            probe.side_effect = offline.subprocess.TimeoutExpired("command", 45)
            self.assertIn("timed out", offline.preflight_error("go"))

    def test_preflight_requires_an_approved_runner_result(self):
        with patch.object(offline, "staging_root", return_value=None), patch.object(
                offline.subprocess, "run", return_value=SimpleNamespace(returncode=0, stdout=b"", stderr=b"")) as probe:
            self.assertFalse(offline.available())
            command = probe.call_args.args[0][-1]
            self.assertIn("run-project.ps1", command)
            self.assertIn("DockerDesktop", command)
            probe.return_value.stdout = b"Image: opensource-python:3.13\n"
            self.assertTrue(offline.available())
            probe.return_value.returncode = 1
            self.assertFalse(offline.available())

    def test_unknown_diff_and_ambiguous_edit_blocked(self):
        with self.assertRaises(verification.InvalidPatch):
            offline.Snapshot(None).execute(b"not a diff", [], 10, {})
        with self.assertRaises(ValueError):
            offline_engineer.replacement("foo foo", dict(before="foo", after="bar"))


class OfflineFlow(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.files = {"counter.py": b"def increment(value):\n    return value\n",
                      "tests/test_counter.py": b"from counter import increment\ndef test_existing():\n    assert callable(increment)\n"}
        with tarfile.open(self.root / "source.tar", "w") as archive:
            for path, data in self.files.items():
                entry = tarfile.TarInfo(path)
                entry.size = len(data)
                archive.addfile(entry, io.BytesIO(data))

    def drive(self, signature, control=None):
        def invoke(directory, timeout):
            with tempfile.TemporaryDirectory(dir=self.root) as work:
                return offline_check.run(directory, Path(work))

        def request(phase, prompt, context, schema):
            if phase == "probe":
                return dict(content="from counter import increment\ndef test_one():\n    assert increment(1) == 2",
                            signature=signature,
                            control="from counter import increment\ndef test_control():\n    " + control)
            if phase == "regression":
                return dict(content="from counter import increment\ndef test_one():\n    assert increment(1) == 2",
                            signature=signature)
            self.assertTrue(job["reproduced"])
            return dict(before="return value", after="return value + 1")

        def approve(directory, **kwargs):
            evidence, _ = review._evidence(directory)
            decision = dict(decision="APPROVE", approved=True, summary="OK", correctness="OK", scope="OK",
                            tests="OK", conventions="OK", findings=[], repository=evidence["repository"],
                            commit=evidence["commit"], patch_sha256=evidence["patch_sha256"])
            (directory / "review.json").write_text(json.dumps(decision))
            return decision

        job = {}
        with patch.object(runner, "checkout", return_value=nullcontext("bare")), \
                patch.object(runner, "tree_entries", return_value=dict.fromkeys(self.files, True)), \
                patch.object(runner, "inspect_tree", return_value=(None, self.files.__getitem__)), \
                patch.object(offline, "snapshot", side_effect=lambda *_: nullcontext(offline.Snapshot(self.root))), \
                patch.object(offline, "invoke", side_effect=invoke), patch.object(review, "review", side_effect=approve):
            diagnosis = dict(decision="PROBE") if control is not None else {}
            offline_engineer.run(self.root, lead(), dict(test_path="tests/test_counter.py"),
                                 diagnosis, request, Mock(), job, "test")
        return job

    def test_expected_failure_then_fix_and_independent_replay(self):
        job = self.drive("assert 1 == 2")
        self.assertEqual(job["status"], "APPROVED", job)
        directory = self.root / job["directory"]
        self.assertTrue((directory / "changes.patch").exists())
        (directory / "changes.patch").write_bytes(b"changed")
        with self.assertRaises(ValueError):
            review._evidence(directory)

    def test_control_passes_and_only_the_regression_is_in_the_patch(self):
        job = self.drive("assert 1 == 2", "assert isinstance(increment(0), int)")
        self.assertEqual(job["status"], "APPROVED")
        directory = self.root / job["directory"]
        self.assertEqual(json.loads((directory / "control.json").read_text())["returncode"], 0)
        self.assertNotIn("test_control", (directory / "changes.patch").read_text())

    def test_failed_control_or_unexpected_failure_prevents_edit(self):
        for signature, control in [("assert 1 == 2", "assert increment(0) == 1"),
                                   ("assert 3 == 4", "assert isinstance(increment(0), int)")]:
            job = self.drive(signature, control)
            self.assertEqual(job["status"], "DEFER")
            self.assertNotIn("reproduced", job)

    def test_wrong_failure_never_requests_a_fix(self):
        job = self.drive("assert 3 == 7")
        self.assertEqual(job["status"], "NO_REPRODUCTION")
        self.assertNotIn("verified_sha256", job)
