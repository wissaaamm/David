import asyncio
from contextlib import nullcontext
from dataclasses import asdict, replace
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import AsyncMock, Mock, patch

from engineering import agent, review, runner, verification
from engineering.test_environment import write_tree
from engineering.test_verification import PATCH, PLAN
from evaluate.inspection import Codex


read_context = review._context
APPROVAL = dict(decision="APPROVE", summary="Small fix", correctness="Correct result",
                tests="Covers wrong value", scope="Focused", conventions="Matches style", findings=[])
FINDING = dict(severity="blocking", path="calc.py", line=1,
               problem="Wrong value", recommendation="Recompute")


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

    def test_agent_review_requires_verification_and_stops_on_rejection(self):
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
            execute.side_effect = None
            execute.return_value = self.root
            with self.assertRaises(SystemExit) as stopped:
                asyncio.run(agent.main(args + ["--auto-plan", "--review-model", "strong",
                                               "--review-effort", "high"]))
            self.assertEqual(stopped.exception.code, 1)
            run.assert_called_once_with(self.root, model="strong", effort="high")
