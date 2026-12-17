import asyncio
from contextlib import closing, nullcontext
from functools import partial
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import AsyncMock, Mock, patch

from engineering import agent, plan, runner, verify
from engineering.providers import Model, ModelResult
from engineering.test_environment import write_tree
from evaluate.evaluate_repos import open_state, store_evaluation


SHA = "1" * 40
FILES = {"src/calc.py": "value = 3\n",
         "pyproject.toml": '[project]\nname = "calc"\n',
         "tests/test_calc.py": "from calc import value\ndef test_positive(): assert value > 0\n",
         "tests/test_more.py": "def test_more(): pass\n",
         "tests/other/test_misc.py": "def test_misc(): pass\n",
         ".github/workflows/check.yml": "steps:\n  - run: python -m pytest -q tests\n"}
REPORT = dict(title="Wrong value", status="READY", issue_number=9, commit=SHA,
              actual="The function returns 3.", expected="It should return 2.",
              regression_test="Check the value.", evidence=[{"path": "src/calc.py"}])


def generate(report=REPORT, files=FILES, **kwargs):
    return plan.generate("org/repo", SHA, "python", dict.fromkeys(files, True),
                         lambda path: files[path].encode(), report, **kwargs)


class PlanTests(unittest.TestCase):
    def test_saved_evaluation_requires_ready_complete_matching_commit(self):
        with TemporaryDirectory() as tmp:
            state = Path(tmp) / "eval.db"
            with closing(open_state(state)) as db:
                for complete, status in ((0, "READY"), (1, "REJECTED"), (1, "READY")):
                    store_evaluation(db, "org/repo", complete, "", [dict(REPORT, status=status)])
                    db.commit()
                    if not complete or status != "READY":
                        with self.assertRaisesRegex(ValueError, "READY"):
                            plan.candidate("org/repo", 9, state=state)
                    else:
                        self.assertEqual(plan.candidate("ORG/repo", 9, state=state), REPORT)
                        with self.assertRaisesRegex(ValueError, "commit"):
                            plan.candidate("org/repo", 9, "2"*40, state=state)

    def test_pytest_plan_and_ci_are_bounded(self):
        files = dict(FILES)
        files[".github/workflows/check.yml"] += (
            "  - run: ruff check .\n  - run: pytest --ignore=tests\n  - run: black --check . && echo x\n")
        result = generate(files=files)
        self.assertEqual(result.sources, ["src/calc.py"])
        self.assertEqual(result.test, "tests/test_calc_regression.py")
        self.assertEqual(result.expected_failure, "assert 3 == 2")
        self.assertEqual(result.targeted[-1], "tests/test_calc.py")
        self.assertEqual(result.module[-2:], ["tests/test_calc.py", "tests/test_more.py"])
        self.assertEqual(result.full, ["python", "-m", "pytest", "-q", "--junitxml={junit}", "tests"])
        self.assertEqual(set(result.quality), {"syntax", "ruff"})
        wider = generate(files=files | {"integration/test_x.py": ""})
        self.assertNotIn("tests", wider.full)

    def test_phpunit_uses_cited_tests_for_large_directory(self):
        paths = ["src/A.php", "tests/Unit/ATest.php", "tests/Integration/ATest.php"]
        report = dict(REPORT, evidence=[{"path": p} for p in paths], actual="SQLSTATE[42883]")
        entries = dict.fromkeys(paths + [f"tests/Unit/X{i}Test.php" for i in range(50)], True)
        result = plan.generate("org/repo", SHA, "php", entries, Mock(), report)
        self.assertEqual(result.test, "tests/Unit/ARegressionTest.php")
        self.assertEqual(result.expected_failure, "SQLSTATE[42883]")
        self.assertEqual(result.module[-2:], paths[1:])
        self.assertEqual(result.full, ["php", "vendor/bin/phpunit", "--log-junit", "{junit}", "tests"])

    def test_task_and_failure_override(self):
        result = generate({"actual": "src/calc.py returns 3 instead of 2."})
        self.assertEqual(result.expected_failure, "assert 3 == 2")
        actual = {"actual": "src/calc.py raises ValueError: invalid length"}
        self.assertEqual(generate(actual).expected_failure, "ValueError: invalid length")
        for reason in ("unexplained", "assert 1 == 2 and assert 3 == 4"):
            with self.assertRaisesRegex(ValueError, "failure signature"):
                generate({"actual": "src/calc.py " + reason})
        result = generate({"actual": "src/calc.py"}, expected_failure="actual result: 45")
        self.assertEqual(result.expected_failure, "actual result: 45")

    def test_reject_unsafe_ambiguous_or_missing_evidence(self):
        for path in ("tests/test_calc.py", "tests/helper.py", "../calc.py", "-option.py",
                     "vendor/item.py", "setup.py", ".github/runner.py"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                generate(dict(REPORT, evidence=[{"path": path}]), FILES | {path: ""})
        with self.assertRaisesRegex(ValueError, "already exists"):
            generate(files=FILES | {"tests/test_calc_regression.py": ""})
        with self.assertRaisesRegex(ValueError, "ordinary files"):
            plan.generate("org/repo", SHA, "python", {"src/calc.py": False}, Mock(), REPORT)
        with self.assertRaisesRegex(ValueError, "manual plan"):
            plan.generate("org/repo", SHA, "node", {}, Mock(), REPORT)
        with self.assertRaisesRegex(ValueError, "scope"):
            generate({"actual": "assert 3 == 2"}, FILES | {"src/other.py": ""})

    def test_cli_generates_pinned_reusable_plan_without_docker(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            sha = write_tree(root, FILES)
            path = root / "plan.json"
            with patch.object(runner, "checkout", return_value=nullcontext(root)), \
                 patch.object(runner, "image_ids") as docker:
                plan.main(["--repo", "org/repo", "--commit", sha, "--task",
                           "src/calc.py assert 3 == 2", "--output", str(path)])
                docker.assert_not_called()
            saved = verify.load_plan(path)
            saved.check_target("org/repo", sha, "auto")
            for target in (("x/y", sha, "auto"), ("org/repo", SHA, "auto"), ("org/repo", sha, "php")):
                with self.assertRaisesRegex(ValueError, "different"):
                    saved.check_target(*target)
            with self.assertRaises(FileExistsError):
                plan.save(saved, path)

    def test_ambiguous_failure_stops_before_docker_or_inference(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            sha = write_tree(root, FILES)
            provider = AsyncMock()
            provider.list_models.return_value = [Model("small", "Small")]
            with patch.object(runner, "checkout", return_value=nullcontext(root)), \
                 patch("engineering.providers.agy.connect") as connect, \
                 patch.object(agent, "execute", partial(agent.execute, runs=root/"out")), \
                 patch.object(runner, "image_ids") as docker, patch("builtins.print"), \
                 patch("sys.stderr"), self.assertRaises(SystemExit) as stopped:
                connect.return_value.__aenter__.return_value = provider
                asyncio.run(agent.main(["--provider", "agy", "--model", "small", "--repo", "org/repo",
                                        "--commit", sha, "--task", "Fix src/calc.py", "--auto-plan"]))
            self.assertEqual(stopped.exception.code, 1)
            docker.assert_not_called()
            provider.run.assert_not_awaited()
            result = json.loads(next(root.glob("out/*/result.json")).read_text())
            self.assertEqual(result["status"], "blocked")
            self.assertIn("failure signature", result["preflight"]["reason"])

    @unittest.skipUnless(os.getenv("DAVID_DOCKER_TEST") == "1", "requires local Docker")
    def test_issue_to_verified_patch(self):
        from engineering.test_review import APPROVAL

        async def solve(model, task, call):
            self.assertIn("tests/test_calc_regression.py", task)
            call("edit_file", dict(path="tests/test_calc_regression.py",
                                   content="from calc import value\ndef test_calc(): assert value == 2\n"))
            call("edit_file", dict(path="src/calc.py", content="value = 2\n", expected="value = 3\n"))
            return ModelResult("done", 2, 1, 1)

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            sha = write_tree(root, FILES)
            provider = AsyncMock()
            provider.list_models.return_value = [Model("small", "Small")]
            provider.run.side_effect = solve
            with patch.object(runner, "checkout", side_effect=lambda *_: nullcontext(root)), \
                 patch.object(plan, "candidate", return_value=dict(REPORT, commit=sha)), \
                 patch("engineering.providers.agy.connect") as connect, \
                 patch("engineering.review.shutil.which", return_value="codex"), \
                 patch("engineering.review.Codex") as reviewer, \
                 patch.object(agent, "execute", partial(agent.execute, runs=root/"out")), \
                 patch.object(verify, "verification_slot", return_value=nullcontext(None)), \
                 patch("builtins.print"):
                connect.return_value.__aenter__.return_value = provider
                reviewer.return_value.model = "strong"
                reviewer.return_value.usage = {}
                reviewer.return_value.ask.return_value = APPROVAL
                try:
                    asyncio.run(agent.main(["--repo", "org/repo", "--issue", "9",
                                            "--provider", "agy", "--model", "small",
                                            "--review", "--review-model", "strong"]))
                except SystemExit:
                    result = next(root.glob("out/*/verification.json"), None)
                    if result is None:
                        raise
                    self.fail(result.read_text())
            provider.run.assert_awaited_once()
            saved = next(root.glob("out/*/plan.json"))
            self.assertEqual(verify.load_plan(saved).commit, sha)
            result = json.loads((saved.parent / "verification.json").read_text())
            self.assertTrue(result["verified"], result)
            reviewer.return_value.ask.assert_called_once()
            decision = json.loads((saved.parent / "review.json").read_text())
            self.assertTrue(decision["approved"])
            self.assertEqual(decision["patch_sha256"], result["patch_sha256"])
            self.assertIn("Wrong value", (saved.parent / "task.txt").read_text())
            self.assertEqual([s["name"] for s in result["stages"]],
                             ["regression", "targeted", "module", "full", "quality:syntax"])
