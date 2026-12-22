from contextlib import closing, nullcontext, redirect_stderr, redirect_stdout
from functools import partial
from io import StringIO
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import AsyncMock, Mock, patch

import david
from discovery.find_repos import read_repo_flags
from engineering import agent, review, runner, verify
from engineering.providers import Model, ModelResult
from evaluate import evaluate_repos as evaluation
from orchestration.state import Journal, BudgetStop, state
from tests.test_environment import write_tree
from tests.test_evaluate_repos import ISSUE, METADATA, report as inspected
from tests.test_plan import FILES, REPORT, SHA
from tests.test_review import APPROVAL, FINDING, REQUEST, evidence


READY = dict(REPORT, confidence="high", fix_size="small")
USAGE = dict(input_tokens=17, output_tokens=3)


class PipelineTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.evaluations = self.root / "workspace/evaluation/state.sqlite3"
        self.evaluations.parent.mkdir(parents=True)
        self.path = self.root / "workspace/orchestration/state.sqlite3"
        self.auth = self.enterContext(patch.object(david, "github_client"))
        self.github = self.enterContext(patch.object(david, "GitHubEvidence")).return_value
        self.github.metadata.return_value = METADATA
        self.github.issue.return_value = ISSUE

    def add(self, repo="org/app", complete=True, **fields):
        with closing(evaluation.open_state(self.evaluations)) as db, db:
            evaluation.store_evaluation(db, repo, complete, "", [dict(READY, **fields)])

    def test_older_artifact_does_not_make_a_later_eligibility_block_retryable(self):
        self.add()
        with state(self.path) as db:
            job = db.execute("INSERT INTO jobs(repo,issue,sha,status,directory) VALUES (?,?,?,'BLOCKED','old')",
                             ('org/app', READY['issue_number'], SHA)).lastrowid
            for run, directory in [(1, 'old'), (2, None)]:
                db.execute("INSERT INTO runs(id,config) VALUES (?, '{}')", (run,))
                db.execute("INSERT INTO run_jobs(run,job,status,directory) VALUES (?,?,'BLOCKED',?)",
                           (run, job, directory))
                rows = david.queue(self.evaluations, db, retry_preflight=True)
                self.assertEqual(len(rows), int(run == 1))
            self.assertEqual(len(david.queue(self.evaluations, db, retry_blocked=True)), 1)

    def test_offline_screening_before_model_calls(self):
        project = dict(primaryLanguage={"name": "Go"}, licenseInfo={"spdxId": "MIT"},
                       diskUsage=300, goMod={"text": "module x\nrequire example.org/y v1.1.0"})
        self.assertIn("vendored", david.offline_exclusion(project))
        self.assertFalse(david.offline_exclusion(dict(project, goSum={"__typename": "Blob"})))
        self.assertFalse(david.offline_exclusion(dict(project, vendorModules={"__typename": "Blob"})))
        self.assertFalse(david.offline_exclusion(dict(project, goMod={"text": "module x"})))
        def check(directives):
            return david.offline_exclusion(dict(project, goMod={"text": "module x\n" + directives}))

        require = "require example.org/y v1.1.0\n"
        self.assertIn("vendored", check(require + "replace example.org/y => example.org/fork v1.1.1"))
        self.assertIn("vendored", check(require + "replace example.org/other => ./other"))
        self.assertIn("vendored", check(require + "replace example.org/y v1.0.0 => ./y"))
        self.assertIn("vendored", check(require + "replace example.org/y => ../y"))
        self.assertFalse(check(require + "replace example.org/y => ./y"))
        self.assertIn("vendored", check(require + "replace example.org/y => ./y\n"
                                          "replace example.org/y v1.1.0 => example.org/fork v1.2.0"))
        group = "require (\n example.org/y v1.1.0\n example.org/z v2.0.0 // indirect\n)\n"
        self.assertIn("vendored", check(group + "replace example.org/y => ./y"))
        self.assertFalse(check(group + "replace (\n example.org/y => ./y\n example.org/z v2.0.0 => ./z\n)"))
        self.assertIn("size", david.offline_exclusion(dict(project, diskUsage=110000)))
        self.assertIn("License", david.offline_exclusion(dict(project, licenseInfo=None)))

    def invoke(self, *args, code=0):
        output = StringIO()
        with redirect_stdout(output), redirect_stderr(output):
            result = david.main(list(args), root=self.root)
        self.assertEqual(result, code, output.getvalue())
        return output.getvalue()

    def test_offline_queue_filters_and_matches_ranking_without_writes(self):
        self.assertIn("No pending", self.invoke("run", "--dry-run"))
        self.add("org/later", confidence="medium")
        self.add("org/medium", fix_size="medium")
        self.add("org/first")
        self.add("org/incomplete", False)
        self.add("org/closed", status="ALREADY_ADDRESSED")
        self.add("org/bad", commit="HEAD")
        self.add("org/unsupported", evidence=[])
        self.add("org/low", confidence="low")
        before = self.evaluations.read_bytes()
        self.assertIn("org/first", self.invoke("run", "--dry-run"))
        output = self.invoke("run", "--dry-run", "--limit", "10")
        self.assertEqual([line.split("#")[0] for line in output.splitlines()],
                         ["org/first", "org/medium", "org/later"])
        self.assertEqual(before, self.evaluations.read_bytes())
        self.invoke("status")
        self.auth.assert_not_called()
        self.assertFalse(self.path.exists())

    def test_recheck_skips_ineligible_and_deduplicates_approved_issue(self):
        self.add("org/a")
        self.add("org/b")
        self.add("org/c")
        self.github.issue.side_effect = [dict(ISSUE, assigned=True), ISSUE]
        with patch.object(david, "engineer", return_value=Path("changes.patch")) as engineer:
            self.invoke("run")
            self.assertEqual(engineer.await_args.args[2], "org/b")
            engineer.assert_awaited_once()
        self.add("ORG/B", commit="c"*40)
        self.assertIn("org/c", self.invoke("run", "--dry-run"))
        status = self.invoke("status")
        self.assertIn("APPROVED", status)
        self.assertIn("SKIPPED", status)

    def test_lock_released_after_exit_and_retry_is_explicit(self):
        self.add()
        with state(self.path):
            self.assertIn("Another process", self.invoke("run", code=1))
        with patch.object(david, "engineer", side_effect=RuntimeError("no image")) as engineer:
            self.assertIn("BLOCKED", self.invoke("run", code=1))
            self.assertIn("No pending", self.invoke("run"))
            self.invoke("run", "--retry-blocked", code=1)
            self.assertEqual(engineer.await_count, 2)

    def test_human_and_failed_jobs_are_terminal(self):
        self.add("org/one")
        self.add("org/two")
        with patch.object(david, "engineer", side_effect=[
            agent.RunStopped("needs_human_review", "uncertain"),
            agent.RunStopped("repair_limit", "failed"),
        ]):
            self.invoke("run", "--limit", "2", code=1)
        summary = self.invoke("status")
        self.assertIn("NEEDS_HUMAN_REVIEW", summary)
        self.assertIn("FAILED", summary)
        self.assertIn("No pending", self.invoke("run", "--retry-blocked"))

    def test_interrupted_jobs_have_priority_and_reuse_matching_checkpoints_only(self):
        self.add("org/z")
        self.add("org/a")
        args = Mock(max_calls=2, max_tokens=100, max_attempts=2, retry_blocked=False)
        with state(self.path) as db:
            log = Journal(db, args)
            log.claim("org/z", 9, SHA)
            log.begin("engineering", 1, ["model"])
            log.finish("patch", USAGE)
            log.begin("review", "hash", ["reviewer"])
        self.assertIn("org/z", self.invoke("run", "--dry-run"))
        with state(self.path) as db:
            log = Journal(db, args)
            log.claim("ORG/Z", 9, SHA)
            self.assertEqual(log.begin("engineering", 1, ["model"]), ("patch", USAGE))
            self.assertEqual(log.calls, 0)
            with self.assertRaisesRegex(ValueError, "Changed inputs"):
                log.begin("engineering", 1, ["other model"])
            with self.assertRaisesRegex(RuntimeError, "Unconfirmed"):
                log.begin("review", "hash", ["reviewer"])
            args.retry_blocked = True
            log.begin("review", "hash", ["reviewer"])
            log.finish(APPROVAL, USAGE)
            self.assertEqual(log.begin("review", "hash", ["reviewer"]), (APPROVAL, USAGE))
            self.assertEqual(log.calls, 1)

    def test_global_budgets_across_jobs_and_missing_usage(self):
        args = Mock(max_calls=3, max_tokens=100, max_attempts=1, retry_blocked=False)
        with state(self.path) as db:
            log = Journal(db, args)
            log.claim("org/one", 1, SHA)
            log.begin("engineering", 1, [])
            log.finish({}, USAGE)
            log.begin("review", "hash", [])
            log.finish({}, USAGE)
            self.assertEqual(log.tokens, 40)
            log.outcome("APPROVED")
            log.claim("org/two", 1, SHA)
            with self.assertRaisesRegex(BudgetStop, "attempt limit"):
                log.begin("engineering", 1, [])
            args.max_attempts = 2
            args.max_tokens = 40
            with self.assertRaisesRegex(BudgetStop, "token limit"):
                log.begin("engineering", 1, [])
            args.max_tokens = 100
            log.begin("engineering", 1, [])
            log.finish({}, USAGE)
            with self.assertRaisesRegex(BudgetStop, "session limit"):
                log.begin("review", "hash", [])
            log = Journal(db, args)
            log.begin("evaluation", "org/three", [])
            log.finish(None, None)
            with self.assertRaisesRegex(BudgetStop, "Usage unavailable"):
                log.check("engineering")

    def test_explicit_evaluation_feeds_queue_and_preserves_discovery_flag(self):
        (self.root/"data").mkdir()
        repos = self.root / "repos.md"
        repos.write_text("https://github.com/org/tool | contributors_checked=yes | processed=no\n")
        self.github.contribution_guide.return_value = ""
        self.github.recent_bugs.return_value = [12]
        response = inspected()
        with patch("david.shutil.which", return_value="codex"), patch("david.Codex") as client, \
             patch("evaluate.inspection.BareSource.__init__", return_value=None), \
             patch("evaluate.inspection.BareSource.file_listing", return_value=["counter.py"]), \
             patch("evaluate.inspection.BareSource.excerpt", return_value=dict(
                 path="counter.py", start=4, end=5, lines=["a", "b"])), \
             patch("evaluate.inspection.BareSource.commit", SHA, create=True), \
             patch.object(david, "engineer", return_value=Path("changes.patch")) as engineer:
            client.return_value.model = "screen"
            client.return_value.usage = USAGE
            client.return_value.ask.side_effect = [
                {"decision": "CONTINUE", "leads": [12], "reason": "eligible", "policy_quote": ""},
                {"report": None, "requests": [{"path": "counter.py", "start": 4, "end": 5}]},
                {"report": response, "requests": []}]
            self.assertIn("session limit", self.invoke("run", "--evaluate", "1", "--max-calls", "1", code=1))
            self.assertEqual(read_repo_flags(repos)["org/tool"], (True, False))
            engineer.assert_not_awaited()
            output = self.invoke("run", "--evaluate", "1")
            self.assertEqual(client.return_value.ask.call_count, 3)
        self.assertEqual(read_repo_flags(repos)["org/tool"], (True, True))
        self.assertEqual(engineer.await_args.args[3]["issue_number"], 12)
        self.assertIn("Reusing completed evaluation", output)
        self.assertIn("40 reported tokens", output)
        self.assertIn("READY", (self.root/"data/final-candidates.md").read_text("utf-8"))

    def test_mismatched_approval_rejected(self):
        evidence(self.root)
        with patch.object(review, "_context", side_effect=lambda ev, *_: ev), \
             patch.object(review.shutil, "which", return_value="codex"), patch.object(review, "Codex") as client:
            client.return_value.model = "reviewer"
            client.return_value.usage = USAGE
            client.return_value.ask.return_value = APPROVAL
            decision = review.review(self.root)
        path = self.root/"result.json"
        path.write_text(json.dumps(dict(json.loads(path.read_text()), review_decision="APPROVE")))
        check = partial(review.approved_patch, self.root, "org/app", "a"*40)
        self.assertEqual(check("Expected 2, got 3"), self.root/"changes.patch")
        with self.assertRaises(ValueError):
            check("Another issue")
        (self.root/"review.json").write_text(json.dumps(dict(decision, patch_sha256="f"*64)))
        with self.assertRaises(ValueError):
            check("Expected 2, got 3")

    @unittest.skipUnless(os.getenv("DAVID_DOCKER_TEST") == "1", "requires local Docker")
    def test_three_patch_target_runs_verification_and_review_after_planning_block(self):
        # Real Git trees, planning, sandbox and verifier. No external providers.
        trees = {}
        for n in range(4):
            repo = f"org/project-{n}"
            tree = trees[repo] = self.root / f"fixture-{n}"
            sha = write_tree(tree, {
                "src/calc.py": f"value = {n + 3}\n",
                "tests/test_calc.py": "from calc import value\ndef test_positive(): assert value > 0\n",
            })
            self.add(repo, commit=sha, actual=f"The function returns {n + 3}." if n else "Unexpected output.")
        provider = AsyncMock()
        provider.list_models.return_value = [Model("gemini-4-hydrogen-low", "Small", "low")]

        async def solve(model, task, call):
            call("edit_file", dict(path="tests/test_calc_regression.py",
                                   content="from calc import value\ndef test_bug(): assert value == 2\n"))
            call("edit_file", dict(path="src/calc.py", content="value = 2\n"))
            return ModelResult("fixed", 2, 50, 10)

        provider.run.side_effect = solve
        with patch.object(runner, "checkout", side_effect=lambda repo, sha: nullcontext(trees[repo])), \
             patch.object(agent, "connection") as connect, \
             patch("engineering.review.shutil.which", return_value="codex"), \
             patch("engineering.review.Codex") as client, \
             patch.object(verify, "verification_slot", partial(verify.verification_slot, root=self.root)):
            connect.return_value.__aenter__.return_value = provider
            client.return_value.model = "strong"
            client.return_value.usage = USAGE
            client.return_value.ask.return_value = APPROVAL
            output = self.invoke("run", "--target-patches", "3", "--no-discover-repos", "--no-discover-contributors")
        self.assertIn("BLOCKED No unique failure signature", output)
        self.assertIn("3/3 approved", output)
        self.assertEqual(provider.run.await_count, 3)
        self.assertEqual(client.return_value.ask.call_count, 3)
        for result in (self.root / "workspace/engineering").glob("*/verification.json"):
            self.assertTrue(json.loads(result.read_text())["verified"])

    @unittest.skipUnless(os.getenv("DAVID_DOCKER_TEST") == "1", "requires local Docker")
    def test_pause_before_repair_then_resume_reverify_and_approve(self):
        tree = self.root / "tree"
        sha = write_tree(tree, FILES)
        self.add(commit=sha)
        provider = AsyncMock()
        provider.list_models.return_value = [Model("gemini-4-hydrogen-low", "Small", "low")]

        async def solve(model, task, call):
            self.assertEqual(model, "gemini-4-hydrogen-low")
            if provider.run.await_count == 1:
                call("edit_file", dict(path="tests/test_calc_regression.py",
                                       content="from calc import value\ndef test_bug(): assert value == 2\n"))
                old, new = "3", "2.0"
            else:
                self.assertIn("Keep integer type", task)
                old, new = "2.0", "2"
            call("edit_file", dict(path="src/calc.py", expected=f"value = {old}\n", content=f"value = {new}\n"))
            return ModelResult("done", 2, 50, 10)

        provider.run.side_effect = solve
        with patch.object(runner, "checkout", side_effect=lambda *_: nullcontext(tree)), \
             patch.object(agent, "connection") as connect, \
             patch("engineering.review.shutil.which", return_value="codex"), \
             patch("engineering.review.Codex") as client, \
             patch.object(verify, "verification_slot", partial(verify.verification_slot, root=self.root)):
            connect.return_value.__aenter__.return_value = provider
            client.return_value.model = "strong"
            client.return_value.usage = USAGE
            client.return_value.ask.side_effect = [
                dict(REQUEST, findings=[dict(FINDING, path="src/calc.py", recommendation="Keep integer type")]),
                APPROVAL]
            self.assertIn("session limit", self.invoke("run", "--max-calls", "2", code=1))
            self.assertIn("PAUSED", self.invoke("status"))
            result = self.invoke("run")
            self.assertIn("Reusing completed engineering", result)
            self.assertIn("Reusing completed review", result)
            self.assertIn("APPROVED", result)
            self.assertIn("80 reported tokens", result)
            self.assertIn("No pending", self.invoke("run"))
            self.assertEqual(provider.run.await_count, 2)
            self.assertEqual(client.return_value.ask.call_count, 2)
            self.assertIn("4 sessions", self.invoke("status"))
