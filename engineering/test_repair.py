import asyncio
from contextlib import nullcontext
from functools import partial
import hashlib
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import AsyncMock, Mock, patch

from engineering import agent, repair, runner, verification, verify
from engineering.providers import Model, ModelResult
from engineering.test_environment import write_tree
from engineering.test_plan import FILES
from engineering.test_verification import PATCH, PLAN


def proposal(n):
    return PATCH.replace(b"+value = 2", f"+value = {n}".encode())


def verdict(status, data, *, state="failed"):
    return dict(status=status, reason="reason", verified=status == "VERIFIED",
                patch_sha256=hashlib.sha256(data).hexdigest(),
                failure_excerpt="diagnostic " + "z"*5000, private_log="do not forward",
                stages=[dict(name="regression", before={"tests": {"calc": state}})])


class RepairTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.report = dict(repository="org/repo", commit="a"*40, postgres=False,
                           preflight=dict(runtime="python", profile="pip", images={"python": "id"},
                                          dependencies_sha256="digest"),
                           model="small-low", effort="low", status="incomplete")
        self.provider = AsyncMock()
        self.provider.run.return_value = ModelResult("done", 3, 100, 20)
        self.tools = Mock()
        self.fresh = Mock(side_effect=lambda: nullcontext(object()))
        self.apply = self.enterContext(patch.object(verification, "apply_patch", return_value=self.tools))
        self.enterContext(patch.object(repair, "AgentTools", return_value=self.tools))
        self.slot = self.enterContext(patch.object(verify, "verification_slot", return_value=nullcontext()))
        self.check = self.enterContext(patch.object(verification, "verify"))
        self.enterContext(patch("builtins.print"))

    async def run_loop(self, patches, outcomes, repairs=2):
        self.tools.call.side_effect = [p.decode() for p in patches]
        self.check.side_effect = outcomes
        return await repair.run(self.provider, "original task", PLAN, self.fresh, self.root,
                                self.report, repairs=repairs, use_cache=False)

    async def test_two_retries_then_limit_and_bounded_feedback(self):
        patches = [proposal(i) for i in (4, 5, 6)]
        result = await self.run_loop(patches, [verdict("FAILED", p) for p in patches])
        self.assertFalse(result["verified"])
        self.assertEqual(self.report["stop_reason"], "repair_limit")
        self.assertEqual(self.report["total_usage"], dict(tool_calls=9, input_tokens=300, output_tokens=60))
        self.assertEqual(self.provider.run.await_count, 3)
        self.assertEqual(self.fresh.call_count, 3)
        self.assertEqual([c.args[1] for c in self.apply.call_args_list], patches[:-1])
        self.assertEqual([c.args[1] for c in self.check.call_args_list], patches)
        self.assertTrue(all(c.args[2] is PLAN for c in self.check.call_args_list))
        self.assertTrue(all(c.kwargs == {"use_cache": False} for c in self.slot.call_args_list))
        for i, call in enumerate(self.provider.run.await_args_list, 1):
            model, task, tool = call.args
            self.assertEqual(model, "small-low")
            self.assertIs(tool, self.tools.call)
            self.assertIn("original task", task)
            self.assertNotIn("do not forward", task)
            if i > 1:
                self.assertIn("untrusted", task)
                self.assertIn("diagnostic", task)
                self.assertLessEqual(len(json.loads(task.splitlines()[-1])["diagnostic"]), 2000)
            work = self.root / f"attempt-{i}"
            self.assertEqual((work / "changes.patch").read_bytes(), patches[i-1])
            self.assertEqual(json.loads((work / "result.json").read_text())["effort"], "low")
        self.assertEqual((self.root / "changes.patch").read_bytes(), patches[-1])

    async def test_duplicate_across_nonconsecutive_attempts(self):
        first, second = proposal(4), proposal(5)
        result = await self.run_loop([first, second, first],
                                     [verdict("FAILED", first), verdict("REGRESSION", second)])
        self.assertEqual(result["status"], "DUPLICATE")
        self.assertIn("attempt 1", result["reason"])
        self.assertEqual(self.check.call_count, 2)

    async def test_proven_test_is_locked(self):
        result = await self.run_loop([proposal(4), PATCH.replace(b"== 2", b"!= 3")],
                                     [verdict("FAILED", proposal(4))])
        self.assertEqual(result["status"], "REJECTED")
        self.assertEqual(self.check.call_count, 1)

    async def test_passing_original_test_can_be_tightened(self):
        weak = PATCH.replace(b"== 2", b"> 0")
        result = await self.run_loop([weak, PATCH], [verdict("NO_REPRODUCTION", weak, state="passed"),
                                                     verdict("VERIFIED", PATCH)])
        self.assertTrue(result["verified"])
        self.assertIn("passed on the original", self.provider.run.await_args.args[1])

    async def test_inconsistent_baseline_does_not_unlock_proven_test(self):
        result = await self.run_loop([proposal(4), PATCH], [verdict("FAILED", proposal(4)),
                                     verdict("NO_REPRODUCTION", PATCH, state="passed")])
        self.assertEqual(result["status"], "NO_REPRODUCTION")
        self.assertEqual(self.provider.run.await_count, 2)

    async def test_no_retries_for_environment_or_invalid_evidence(self):
        for status in ("BLOCKED", "PARTIAL", "REJECTED", "VERIFIED", "NO_REPRODUCTION"):
            self.assertFalse(repair.retryable(verdict(status, PATCH)))
        self.slot.side_effect = RuntimeError("Another verification is running")
        result = await self.run_loop([PATCH], [])
        self.assertEqual(result["status"], "BLOCKED")
        self.provider.run.assert_awaited_once()
        self.apply.assert_not_called()

    async def test_no_retry_on_empty_patch(self):
        result = await self.run_loop([b""], [])
        self.assertEqual(result["status"], "REJECTED")
        self.provider.run.assert_awaited_once()
        self.check.assert_not_called()

    async def test_no_retry_on_out_of_scope_patch(self):
        result = await self.run_loop([PATCH + b"diff --git a/extra b/extra\n"], [])
        self.assertEqual(result["status"], "REJECTED")
        self.provider.run.assert_awaited_once()
        self.check.assert_not_called()

    async def test_provider_failure_preserves_partial_patch_and_previous_verdict(self):
        self.provider.run.side_effect = [ModelResult("done", 1, 20, 10), RuntimeError("model error")]
        with self.assertRaisesRegex(RuntimeError, "model error"):
            await self.run_loop([proposal(4), PATCH], [verdict("FAILED", proposal(4))])
        self.assertEqual(self.check.call_count, 1)
        self.assertEqual(self.report["status"], "incomplete")
        self.assertEqual(self.report["verification_status"], "NOT_RUN")
        self.assertEqual((self.root / "attempt-2/changes.patch").read_bytes(), PATCH)
        self.assertEqual(json.loads((self.root / "attempt-1/verification.json").read_text())["status"], "FAILED")

    async def test_zero_budget_and_cli_limits(self):
        result = await self.run_loop([PATCH], [verdict("FAILED", PATCH)], repairs=0)
        self.assertEqual(result["status"], "FAILED")
        self.provider.run.assert_awaited_once()
        for value in ("-1", "3", "1"):
            with self.subTest(value=value), patch("sys.stderr"), self.assertRaises(SystemExit) as stopped:
                await agent.main(["--task", "fix", "--repo", "org/repo", "--commit", "a"*40,
                                  "--repairs", value])
            self.assertEqual(stopped.exception.code, 2)


@unittest.skipUnless(os.getenv("DAVID_DOCKER_TEST") == "1", "requires local Docker")
class RepairDockerTests(unittest.TestCase):
    def test_review_catches_type_change_then_reverify_and_approve(self):
        from engineering.test_review import APPROVAL, FINDING, REQUEST

        provider = AsyncMock()
        provider.list_models.return_value = [Model("small-low", "Small", "low")]
        finding = dict(FINDING, path="src/calc.py", problem="Changed the integer type",
                       recommendation="Keep value an integer")

        async def solve(model, task, call):
            self.assertEqual(model, "small-low")
            if provider.run.await_count == 1:
                call("edit_file", dict(path="tests/test_calc_regression.py",
                                       content="from calc import value\ndef test_bug(): assert value == 2\n"))
                old, new = "3", "2.0"
            else:
                self.assertIn("Keep value an integer", task)
                self.assertIn("+value = 2.0", call("get_diff", {}))
                old, new = "2.0", "2"
            call("edit_file", dict(path="src/calc.py", expected=f"value = {old}\n", content=f"value = {new}\n"))
            return ModelResult("done", 2, 50, 10)

        provider.run.side_effect = solve
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            sha = write_tree(root, FILES)
            with patch.object(runner, "checkout", return_value=nullcontext(root)) as checkout, \
                 patch("engineering.providers.agy.connect") as connect, \
                 patch("engineering.review.shutil.which", return_value="codex"), \
                 patch("engineering.review.Codex") as reviewer, \
                 patch.object(agent, "execute", partial(agent.execute, runs=root/"runs")), \
                 patch.object(verify, "verification_slot", partial(verify.verification_slot, root=root)), \
                 patch("builtins.print"):
                connect.return_value.__aenter__.return_value = provider
                reviewer.return_value.model = "strong"
                reviewer.return_value.usage = {"input_tokens": 100}
                reviewer.return_value.ask.side_effect = [dict(REQUEST, findings=[finding]), APPROVAL]
                asyncio.run(agent.main(["--provider", "agy", "--model", "small", "--effort", "low",
                                        "--repo", "org/repo", "--commit", sha, "--auto-plan",
                                        "--task", "src/calc.py returns 3 instead of 2.",
                                        "--repairs", "1", "--review", "--review-model", "strong",
                                        "--review-effort", "high"]))
            checkout.assert_called_once()
            provider.list_models.assert_awaited_once()
            self.assertEqual(reviewer.call_count, 2)
            for call in reviewer.call_args_list:
                self.assertEqual(call.args, ("codex", None, "strong"))
                self.assertEqual(call.kwargs, {"effort": "high"})
            run = next((root / "runs").iterdir())
            for n, decision in enumerate(("REQUEST_CHANGES", "APPROVE"), 1):
                work = run / f"attempt-{n}"
                verdict = json.loads((work / "verification.json").read_text())
                review = json.loads((work / "review.json").read_text())
                self.assertTrue(verdict["verified"])
                self.assertEqual(review["decision"], decision)
                self.assertEqual(review["patch_sha256"], verdict["patch_sha256"])
                self.assertFalse(verdict["stages"][0]["before"].get("cached"))
            self.assertTrue(verdict["stages"][1]["before"]["cached"])
            self.assertEqual(json.loads((run / "review.json").read_text()), review)
            self.assertNotIn(b"2.0", (run / "changes.patch").read_bytes())

    def test_wrong_fix_then_existing_regression_then_verified(self):
        provider = AsyncMock()
        provider.list_models.return_value = [Model("small-low", "Small", "low")]
        test = "tests/test_calc_regression.py"

        async def solve(model, task, call):
            self.assertEqual(model, "small-low")
            if provider.run.await_count == 1:
                call("edit_file", dict(path=test, content="from calc import value\ndef test_bug(): assert value == 2\n"))
                old, new = 3, 4
            else:
                self.assertIn(test, call("get_diff", {}))
                self.assertIn("byte-for-byte", task)
                self.assertIn("untrusted", task)
                if provider.run.await_count == 2:
                    self.assertIn("assert 4 == 2", task)
                    old, new = 4, 2
                else:
                    self.assertIn("test_positive", task)
                    self.assertIn("targeted", task)
                    old, new = 2, 2
            original = f"value = {old}\nlegacy = {0 if old == 2 else 1}\n"
            replacement = f"value = {new}\nlegacy = {0 if old == 4 else 1}\n"
            call("edit_file", dict(path="src/calc.py", expected=original, content=replacement))
            return ModelResult("done", 2, 50, 10)

        provider.run.side_effect = solve
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            sha = write_tree(root, FILES | {
                "src/calc.py": "value = 3\nlegacy = 1\n",
                "tests/test_calc.py": "from calc import legacy\ndef test_positive(): assert legacy == 1\n"})
            with patch.object(runner, "checkout", return_value=nullcontext(root)) as checkout, \
                 patch("engineering.providers.agy.connect") as connect, \
                 patch.object(agent, "execute", partial(agent.execute, runs=root/"runs")), \
                 patch.object(verify, "verification_slot", partial(verify.verification_slot, root=root)), \
                 patch("builtins.print"):
                connect.return_value.__aenter__.return_value = provider
                asyncio.run(agent.main(["--provider", "agy", "--model", "small", "--effort", "low",
                                        "--repo", "org/repo", "--commit", sha, "--auto-plan",
                                        "--task", "src/calc.py returns 3 instead of 2."]))
            checkout.assert_called_once()
            provider.list_models.assert_awaited_once()
            run = next((root / "runs").iterdir())
            result = json.loads((run / "result.json").read_text())
            self.assertEqual([a["status"] for a in result["attempts"]], ["FAILED", "REGRESSION", "VERIFIED"])
            self.assertEqual(result["total_usage"]["input_tokens"], 150)
            final = json.loads((run / "verification.json").read_text())
            self.assertTrue(final["verified"])
            self.assertTrue(final["stages"][1]["before"]["cached"])
            patch_bytes = (run / "changes.patch").read_bytes()
            self.assertEqual(hashlib.sha256(patch_bytes).hexdigest(), final["patch_sha256"])
            self.assertIn(b"-value = 3", patch_bytes)
            self.assertIn(b"+value = 2", patch_bytes)
            self.assertIn(test.encode(), patch_bytes)
