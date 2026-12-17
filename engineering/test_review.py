import asyncio
from contextlib import nullcontext
from dataclasses import asdict, replace
from functools import partial
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import AsyncMock, Mock, patch

from engineering import agent, repair, review, runner, verification, verify
from engineering.providers import Model, ModelResult
from engineering.test_environment import write_tree
from engineering.test_verification import PATCH, PLAN
from evaluate.inspection import Codex


read_context = review._context
APPROVAL = dict(decision="APPROVE", summary="Small fix", correctness="Correct result",
                tests="Covers wrong value", scope="Focused", conventions="Matches style", findings=[])
FINDING = dict(severity="blocking", path="calc.py", line=1,
               problem="Wrong value", recommendation="Recompute")
REQUEST = dict(APPROVAL, decision="REQUEST_CHANGES", findings=[FINDING])


def evidence(root):
    digest = hashlib.sha256(PATCH).hexdigest()
    env = dict(repository="org/app", commit="a"*40, runtime="python", profile="pip", postgres=False,
               images={"python": "image"}, dependencies_sha256=None)
    result = dict(repository=env["repository"], commit=env["commit"], runtime="python", deps="pip",
                  postgres=False, verification_status="VERIFIED", stop_reason="verified",
                  patch_sha256=digest, preflight=env, summary="DO NOT SEND THE MODEL SUMMARY")
    plan = replace(PLAN, repository=env["repository"], commit=env["commit"], runtime="python",
                   quality={"syntax": ["python", "-m", "py_compile", "calc.py"]})
    stages = []
    for name, argv in plan.commands():
        before, after = dict(returncode=0), dict(returncode=0)
        stage = dict(name=name, argv=argv, before=before, after=after)
        if not name.startswith("quality:"):
            before["tests"] = {"old": "passed"}
            after["tests"] = {"old": "passed"}
            if name == "regression":
                before.update(tests={"new": "failed"}, returncode=1)
                after["tests"] = {"new": "passed"}
                stage["matched_failure"] = plan.expected_failure
            if name == "full":
                after["tests"]["new"] = "passed"
            stage["comparison"] = verification.compare(before["tests"], after["tests"])
        stages.append(stage)
    verdict = dict(status="VERIFIED", verified=True, environment=env, stages=stages,
                   not_run=[], patch_sha256=digest)
    (root / "changes.patch").write_bytes(PATCH)
    (root / "task.txt").write_text("Expected 2, got 3")
    for key, data in (("result", result), ("verification", verdict), ("plan", asdict(plan))):
        (root / f"{key}.json").write_text(json.dumps(data))
    return verdict


class ReviewTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.verdict = evidence(self.root)
        self.enterContext(patch("builtins.print"))
        self.enterContext(patch.object(review.shutil, "which", return_value="codex"))
        self.context = self.enterContext(patch.object(review, "_context", side_effect=lambda ev, *_: ev))
        self.client = self.enterContext(patch.object(review, "Codex")).return_value
        self.client.model = "reviewer"
        self.client.usage = {"input_tokens": 100}
        self.client.ask.return_value = APPROVAL

    def test_only_verified_unmodified_runs_reach_model(self):
        for field, value in [("verified", False), ("status", "PARTIAL"),
                             ("patch_sha256", "0"*64), ("not_run", ["full"]), ("stages", [])]:
            with self.subTest(field=field), self.assertRaises(ValueError):
                (self.root/"verification.json").write_text(json.dumps(self.verdict | {field: value}))
                review.review(self.root)
        evidence(self.root)
        (self.root/"changes.patch").write_bytes(PATCH + b"tampered")
        with self.assertRaisesRegex(ValueError, "match verification"):
            review.review(self.root)
        self.client.ask.assert_not_called()
        self.context.assert_not_called()

    def test_reject_inconsistent_reproduction_discovery_or_quality(self):
        for modify in (
            lambda v: v["environment"].update(commit="b"*40),
            lambda v: v["stages"][0].update(matched_failure="wrong"),
            lambda v: v["stages"][1].update(argv=["other"]),
            lambda v: v["stages"][-2]["after"]["tests"].pop("new"),
            lambda v: v["stages"][-1]["after"].update(returncode=1),
        ):
            data = evidence(self.root)
            modify(data)
            (self.root/"verification.json").write_text(json.dumps(data))
            with self.assertRaises(ValueError):
                review.review(self.root)
        self.client.ask.assert_not_called()

    def test_review_has_no_engineer_summary_and_preserves_evidence(self):
        original = {p: p.read_bytes() for p in self.root.iterdir()}
        report = review.review(self.root)
        self.assertTrue(report["approved"])
        self.assertEqual(report["patch_sha256"], self.verdict["patch_sha256"])
        self.assertEqual(report["usage"]["input_tokens"], 100)
        context = self.client.ask.call_args.args[1]
        self.assertEqual(context["patch"], PATCH.decode())
        self.assertNotIn("DO NOT SEND", json.dumps(context))
        self.assertEqual(context["checks"][0]["matched_failure"], PLAN.expected_failure)
        self.assertEqual(json.loads((self.root/"review.json").read_text()), report)
        for path, data in original.items():
            self.assertEqual(path.read_bytes(), data)
        with self.assertRaisesRegex(ValueError, "already"):
            review.review(self.root)
        self.client.ask.assert_called_once()

    def test_pinned_source_context(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            sha = write_tree(root, {"calc.py": "value = 3\n", "test_existing.py": "original test",
                                    "CONTRIBUTING.md": "guidance", "other.py": "unrelated"})
            ev, plan = review._evidence(self.root)
            ev.update(commit=sha)
            hunks = review._hunks(ev["patch"], plan)
            (root/"calc.py").write_text("uncommitted")
            with patch.object(runner, "checkout", return_value=nullcontext(root)):
                context = read_context(ev, plan, hunks)
            self.assertEqual(context["original_sources"], {"calc.py": "value = 3\n"})
            self.assertEqual(context["existing_tests"], {"test_existing.py": "original test"})
            self.assertEqual(context["project_guides"], {"CONTRIBUTING.md": "guidance"})

    def test_reject_invalid_or_contradictory_findings(self):
        for bad in (dict(APPROVAL, findings=[FINDING]), dict(APPROVAL, decision="REQUEST_CHANGES"),
                    dict(APPROVAL, summary=" "), dict(APPROVAL, decision="MERGE"),
                    dict(APPROVAL, decision="REQUEST_CHANGES", findings=[dict(FINDING, path="other.py")]),
                    dict(APPROVAL, decision="REQUEST_CHANGES", findings=[dict(FINDING, line=500)])):
            self.client.ask.return_value = bad
            with self.assertRaises(ValueError):
                review.review(self.root)
            self.assertFalse((self.root/"review.json").exists())

    def test_changes_requested_and_human_review_are_not_approval(self):
        for decision, findings in (("REQUEST_CHANGES", [FINDING]), ("NEEDS_HUMAN_REVIEW", [])):
            self.client.ask.return_value = dict(APPROVAL, decision=decision, findings=findings)
            self.assertEqual(review.main(["--run", str(self.root)]), 1)
            path = self.root/"review.json"
            self.assertFalse(json.loads(path.read_text())["approved"])
            path.unlink()

    def test_evidence_changed_in_flight(self):
        def mutate(*_):
            (self.root/"task.txt").write_text("different bug")
            return APPROVAL
        self.client.ask.side_effect = mutate
        with self.assertRaisesRegex(ValueError, "changed"):
            review.review(self.root)
        self.assertFalse((self.root/"review.json").exists())

    def test_isolated_codex_session_and_usage(self):
        def fake_run(command, cwd, input, **options):
            self.assertEqual(set(p.name for p in Path(cwd).iterdir()), {"schema.json"})
            self.assertNotIn("Expected 2", str(command))
            self.assertIn(b"Expected 2", input)
            self.assertIn("read-only", command)
            self.assertIn("--ignore-user-config", command)
            self.assertIn("--ephemeral", command)
            self.assertIn('model_reasoning_effort="high"', command)
            for tool in ("shell_tool", "unified_exec", "hooks", "apps", "plugins", "multi_agent"):
                self.assertIn(tool, command)
            Path(command[command.index("--output-last-message")+1]).write_text(json.dumps(APPROVAL))
            return Mock(returncode=0, stdout=b'{"type":"turn.completed","usage":{"input_tokens":40}}\n')
        client = Codex("codex", None, "strong", effort="high")
        with patch("evaluate.inspection.subprocess.run", side_effect=fake_run):
            self.assertEqual(client.ask(review.INSTRUCTIONS, {"issue": "Expected 2"}, review.SCHEMA), APPROVAL)
        self.assertEqual(client.usage, {"input_tokens": 40})

    def test_agent_review_requires_verification(self):
        args = ["--provider", "agy", "--model", "small", "--task", "fix",
                "--repo", "org/app", "--commit", "a"*40, "--review"]
        with patch("engineering.providers.agy.connect"), patch("sys.stderr"), \
             patch.object(agent, "execute", new_callable=AsyncMock) as execute, \
             patch.object(review, "review", return_value={"approved": False}) as run:
            with self.assertRaises(SystemExit):
                asyncio.run(agent.main(args))
            execute.assert_not_called()
            execute.side_effect = RuntimeError("verification failed")
            with self.assertRaises(SystemExit):
                asyncio.run(agent.main(args + ["--auto-plan"]))
            run.assert_not_called()

    def run_agent(self, decisions, patches=(PATCH,), *, failures=(), repairs=2, success=False):
        def prepare(*args, details, planner, **kwargs):
            details.update(self.verdict["environment"])
            planner(self.root, Mock(runtime="python"), None)
            return nullcontext(lambda: nullcontext(None))

        def verify_patch(fresh, data, plan, identity, **kwargs):
            status = "FAILED" if data in failures else "VERIFIED"
            return dict(self.verdict, reason="verification details", status=status,
                        verified=status == "VERIFIED", patch_sha256=hashlib.sha256(data).hexdigest())

        self.client.ask.side_effect = decisions
        provider = AsyncMock()
        provider.list_models.return_value = [Model("small", "Small")]
        provider.run.return_value = ModelResult("done", 1, 20, 10)
        tools = Mock()
        tools.call.side_effect = [p.decode() for p in patches]
        args = ["--provider", "agy", "--model", "small", "--task", "fix",
                "--repo", "org/app", "--commit", "a"*40, "--review", "--review-model", "reviewer",
                "--review-effort", "high", "--verify-plan", str(self.root/"plan.json"), "--repairs", str(repairs)]
        with patch("engineering.providers.agy.connect") as connect, patch("sys.stderr"), \
             patch.object(agent, "execute", partial(agent.execute, runs=self.root)), \
             patch.object(runner, "preflighted_repository", side_effect=prepare), \
             patch.object(repair, "AgentTools", return_value=tools), \
             patch.object(verification, "apply_patch", return_value=tools), \
             patch.object(verification, "verify", side_effect=verify_patch) as check, \
             patch.object(verify, "verification_slot", return_value=nullcontext()):
            connect.return_value.__aenter__.return_value = provider
            if success:
                asyncio.run(agent.main(args))
            else:
                with self.assertRaises(SystemExit) as stopped:
                    asyncio.run(agent.main(args))
                self.assertEqual(stopped.exception.code, 1)
        self.run_dir = next(self.root.glob("run-*"))
        self.result = json.loads((self.run_dir/"result.json").read_text())
        self.prompts = [c.args[1] for c in provider.run.await_args_list]
        self.assertEqual(len(self.prompts), len(patches))
        self.assertEqual(self.client.ask.call_count, len(decisions))
        return check

    def test_review_repair_and_verification_share_budget_and_keep_feedback(self):
        first = PATCH.replace(b"+value = 2", b"+value = 2.0")
        broken = PATCH.replace(b"+value = 2", b"+value = 4")
        request = dict(REQUEST, summary="private summary", findings=[
            dict(FINDING, problem="Float\n" + "x"*7000, recommendation="Return an int"),
            dict(FINDING, severity="advisory", problem="optional cleanup")])
        approval = dict(APPROVAL, findings=[dict(FINDING, severity="advisory")])
        patches = [first, broken, PATCH]
        check = self.run_agent([request, approval], patches, failures=[broken], success=True)
        self.assertEqual([c.args[1] for c in check.call_args_list], patches)
        for prompt in self.prompts[1:]:
            self.assertIn("untrusted", prompt)
            self.assertIn("byte-for-byte", prompt)
            self.assertNotIn("private summary", prompt)
            self.assertNotIn("optional cleanup", prompt)
            finding, = json.loads(prompt.splitlines()[-1])["blocking_findings"]
            self.assertEqual(finding["path"], "calc.py")
            self.assertEqual(finding["line"], 1)
            self.assertEqual(len(finding["problem"]), 400)
            self.assertEqual(finding["recommendation"], "Return an int")
        self.assertIn("verification details", self.prompts[-1])
        self.assertEqual([a["review_decision"] for a in self.result["attempts"]],
                         ["REQUEST_CHANGES", None, "APPROVE"])
        self.assertEqual(self.result["total_review_usage"], {"input_tokens": 200})
        self.assertEqual(self.result["total_usage"]["input_tokens"], 60)
        self.assertEqual(self.result["review_decision"], "APPROVE")
        self.assertFalse((self.run_dir/"attempt-2/review.json").exists())
        self.assertEqual((self.run_dir/"review.json").read_bytes(),
                         (self.run_dir/"attempt-3/review.json").read_bytes())
        for number, data in [(1, first), (3, PATCH)]:
            report = json.loads((self.run_dir/f"attempt-{number}"/"review.json").read_text())
            self.assertEqual(report["patch_sha256"], hashlib.sha256(data).hexdigest())
            self.assertEqual(report["effort"], "high")
        self.assertNotIn("Return an int", json.dumps(self.client.ask.call_args.args[1]))

    def test_no_budget_still_reviews_and_fails_on_requested_changes(self):
        self.run_agent([REQUEST], repairs=0)
        self.assertEqual(self.result["stop_reason"], "repair_limit")
        self.assertEqual(self.result["review_decision"], "REQUEST_CHANGES")
        self.assertFalse(json.loads((self.run_dir/"review.json").read_text())["approved"])

    def test_verification_consumes_last_repair_before_review(self):
        broken = PATCH.replace(b"+value = 2", b"+value = 4")
        self.run_agent([REQUEST], [broken, PATCH], failures=[broken], repairs=1)
        self.assertEqual(self.result["stop_reason"], "repair_limit")
        self.assertNotIn("blocking_findings", self.prompts[-1])

    def test_human_review_stops_without_repair(self):
        self.run_agent([dict(APPROVAL, decision="NEEDS_HUMAN_REVIEW")])
        self.assertEqual(self.result["stop_reason"], "needs_human_review")

    def test_request_only_for_locked_test_stops(self):
        self.run_agent([dict(REQUEST, findings=[dict(FINDING, path=PLAN.test)])])
        self.assertEqual(self.result["stop_reason"], "review_test_locked")

    def test_duplicate_after_review_skips_verification_and_discards_stale_review(self):
        check = self.run_agent([REQUEST], [PATCH, PATCH])
        check.assert_called_once()
        self.assertEqual(self.result["verification_status"], "DUPLICATE")
        self.assertNotIn("review_decision", self.result)
        self.assertFalse((self.run_dir/"review.json").exists())
        self.assertTrue((self.run_dir/"attempt-1/review.json").exists())

    def test_changing_proven_regression_after_review_is_rejected(self):
        check = self.run_agent([REQUEST], [PATCH, PATCH.replace(b"== 2", b"> 0")])
        check.assert_called_once()
        self.assertEqual(self.result["verification_status"], "REJECTED")

    def test_invalid_review_preserves_verification_and_stops(self):
        self.run_agent([dict(REQUEST, findings=[])])
        self.assertEqual(self.result["stop_reason"], "review_blocked")
        self.assertIn("Inconsistent", self.result["review_error"])
        self.assertFalse((self.run_dir/"review.json").exists())
        self.assertEqual(json.loads((self.run_dir/"verification.json").read_text())["reason"],
                         "verification details")
        review._evidence(self.run_dir)
