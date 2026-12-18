import asyncio
from contextlib import closing
from datetime import date, timedelta
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

import david
from dashboard import data, server
from discovery import find_contributers as finder, find_repos as repos
from evaluate import evaluate_repos as evaluation
from orchestration.runs import Options, Target, expand, usage
from orchestration.state import state
from tests.test_contributor_resume import merge
from tests.test_evaluate_repos import report
from tests.test_pipeline import READY, SHA, USAGE


class DashboardTests(unittest.TestCase):
    def test_reopen_existing_dashboard_without_starting_worker(self):
        with patch.object(server, "HTTPConnection") as connection, patch.object(
                server, "application") as application, patch.object(server.webbrowser, "open") as launch:
            response = connection.return_value.getresponse.return_value.__enter__.return_value
            response.status = 200
            response.getheader.return_value = None
            response.read.return_value = (server.STATIC / "index.html").read_bytes()
            self.assertEqual(server.serve(self.root), 0)
            launch.assert_called_once_with(server.ORIGIN)
            response.getheader.return_value = "1"
            self.assertEqual(server.serve(self.root, browser=False), 0)
            launch.assert_called_once()
            application.assert_not_called()

    def test_probe_rejects_unrelated_or_absent_server(self):
        with patch.object(server, "HTTPConnection") as connection:
            response = connection.return_value.getresponse.return_value.__enter__.return_value
            response.status = 200
            response.getheader.return_value = None
            response.read.return_value = b"<title>Other</title>"
            self.assertFalse(server.dashboard_running())
            connection.return_value.request.side_effect = ConnectionRefusedError()
            self.assertFalse(server.dashboard_running())

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.root / "data").mkdir()
        self.path = data.database(self.root)
        self.repo_file = self.root / "repos.md"
        self.seed = self.root / "data/contributers.md"
        self.seed.write_text("seed\n")
        self.client = self.enterContext(patch.object(david, "github_client")).return_value
        self.eligible = self.enterContext(patch.object(david, "eligibility", return_value=None))
        self.engineer = self.enterContext(patch.object(david, "engineer", return_value=Path("changes.patch")))

    def add(self, *names):
        directory = self.root / "workspace/evaluation"
        directory.mkdir(parents=True, exist_ok=True)
        with closing(evaluation.open_state(directory / "state.sqlite3")) as db, db:
            for name in names:
                evaluation.store_evaluation(db, "org/" + name, True, "", [READY | report()])

    def run_for(self, **kwargs):
        config = Options(discover_repos=False, discover_contributors=False, **kwargs)
        with state(self.path) as db:
            return asyncio.run(david.run_target(self.root, db, config))

    def test_target_counts_only_distinct_new_approved(self):
        self.add("a", "b", "c", "d", "e", "f", "g")
        self.eligible.side_effect = ["taken", None, None, None, None, None]
        self.engineer.side_effect = [david.agent.RunStopped("repair_limit", "bad fix"),
                                    OSError("blocked"), *[Path("changes.patch")] * 3]
        self.assertEqual(self.run_for(target_patches=3), "COMPLETED")
        snap = data.snapshot(self.root)
        self.assertEqual(snap["runs"][0]["approved"], 3)
        self.assertCountEqual([j["status"] for j in snap["jobs"]],
                              ["SKIPPED", "FAILED", "BLOCKED", "APPROVED", "APPROVED", "APPROVED"])
        self.engineer.side_effect = None
        self.eligible.side_effect = None
        self.assertEqual(self.run_for(target_patches=2), "EXHAUSTED")
        self.assertEqual(data.snapshot(self.root)["runs"][0]["approved"], 1)

    def test_resume_preserves_budget_and_approval(self):
        self.add("a", "b", "c")
        pause = ""
        async def solve(root, args, repo, report, log):
            nonlocal pause
            log.begin("engineering", 1, [repo])
            log.finish({}, USAGE)
            pause = "pause"
            return Path("changes.patch")
        self.engineer.side_effect = solve
        config = Options(target_patches=3, max_calls=2, discover_repos=False, discover_contributors=False)
        with state(self.path) as db:
            status = asyncio.run(david.run_target(self.root, db, config, control=lambda: pause))
            self.assertEqual(status, "PAUSED")
        with state(self.path) as db:
            self.assertEqual(asyncio.run(david.run_target(self.root, db, config, resume=1)), "LIMIT")
            self.assertEqual(usage(db, 1)["tokens"], 40)
        self.assertEqual(data.snapshot(self.root)["runs"][0]["approved"], 2)
        self.assertEqual(self.engineer.await_count, 2)

    def test_target_retries_preflight_once_but_never_replays_model_calls(self):
        self.add("preflight", "pending", "answered")
        with state(self.path) as db:
            for name in ("preflight", "pending", "answered"):
                log = Target(db, Options())
                log.claim("org/" + name, READY["issue_number"], SHA)
                log.artifacts(Path("run-" + name))
                if name != "preflight":
                    log.begin("engineering", 1, [name])
                    if name == "answered":
                        log.finish({}, USAGE)
                log.outcome("BLOCKED", "setup failed")
                log.end("BLOCKED", "stopped")
        self.assertEqual(data.snapshot(self.root)["queue"]["ready"], 1)
        self.engineer.side_effect = RuntimeError("still missing dependency")
        self.assertEqual(self.run_for(target_patches=3), "EXHAUSTED")
        self.engineer.assert_awaited_once()
        self.assertEqual(self.engineer.await_args.args[2], "org/preflight")

    def test_interruption_never_replays_uncertain_calls(self):
        with state(self.path) as db:
            log = Target(db, Options())
            log.begin("evaluation", "org/repo", [])
        with state(self.path) as db:
            self.assertEqual(data.history(db)[0][0]["status"], "INTERRUPTED")
            with self.assertRaisesRegex(ValueError, "Unconfirmed"):
                Target(db, Options(), 1)

    def test_target_cli_starts_with_ready_and_stops_before_discovery(self):
        self.add("one")
        with patch.object(repos, "discover") as discover, patch.object(david.runner, "image_ids"):
            self.assertEqual(david.main(["run", "--target-patches", "1"], root=self.root), 0)
            discover.assert_not_called()
        config = data.snapshot(self.root)["runs"][0]["config"]
        self.assertEqual((config["model"], config["effort"]), ("gemini-4-hydrogen", "low"))
        self.assertEqual(config["max_tokens"], 200_000)

    def test_empty_expansion_terminates_and_never_starts_engineer(self):
        with patch.object(repos, "discover", return_value=([], 0)) as discover:
            config = Options(rounds=3)
            with state(self.path) as db:
                self.assertEqual(asyncio.run(david.run_target(self.root, db, config)), "EXHAUSTED")
            discover.assert_called_once()
        self.engineer.assert_not_called()

    def test_cli_requires_runtime_image_before_any_screening(self):
        with patch.object(david.runner, "image_ids", side_effect=OSError("docker offline")), \
                patch.object(david, "run_target") as run:
            self.assertEqual(david.main(["run", "--target-patches", "3"], root=self.root), 1)
            run.assert_not_called()

    def test_existing_queue_before_discovery_even_after_skipped_issue(self):
        self.add("taken")
        self.eligible.side_effect = ["assigned", None]
        repos.write_links(self.repo_file, ["https://github.com/org/first", "https://github.com/org/second"])
        with patch.object(david, "Screener"), patch.object(repos, "discover") as discover, \
                patch.object(evaluation, "evaluate_repository", side_effect=[
                    ("no bugs", []), ("ready", [READY | report()])]) as screen, state(self.path) as db:
            self.assertEqual(asyncio.run(david.run_target(self.root, db, Options())), "COMPLETED")
        self.assertEqual([call.args[0] for call in screen.call_args_list], ["org/first", "org/second"])
        self.assertEqual(self.engineer.await_args.args[2], "org/second")
        discover.assert_not_called()
        self.client.search_prs.assert_not_called()

    def test_three_patch_target_skips_unsupported_languages_without_spending_evaluation_budget(self):
        self.add("go-candidate")
        with closing(evaluation.open_state(self.root / "workspace/evaluation/state.sqlite3")) as db, db:
            unsupported = READY | report() | {"evidence": [{
                "path": "calc.go", "start": 1, "end": 2, "explanation": "Incorrect result",
            }]}
            evaluation.store_evaluation(db, "org/go-candidate", True, "", [unsupported])
        names = ["go-only", "first", "second", "third"]
        repos.write_links(self.repo_file, ["https://github.com/org/" + name for name in names])
        with patch.object(david, "GitHubEvidence") as github, patch.object(david, "Screener"), \
                patch.object(evaluation, "evaluate_repository", return_value=("ready", [READY | report()])) as screen, \
                state(self.path) as db:
            github.return_value.metadata.side_effect = [
                {"primaryLanguage": {"name": "Go"},
                 "languages": {"nodes": [{"name": "Go"}, {"name": "Python"}]}},
                *[{"primaryLanguage": {"name": "Python"}}] * 3,
            ]
            config = Options(target_patches=3, max_repos=3, discover_repos=False, discover_contributors=False)
            self.assertEqual(asyncio.run(david.run_target(self.root, db, config)), "COMPLETED")
            self.assertEqual(db.execute("SELECT done FROM screenings WHERE repo='org/go-only'").fetchone()[0], -1)
        self.assertEqual([call.args[0] for call in screen.call_args_list],
                         ["org/first", "org/second", "org/third"])
        self.assertEqual([call.args[2] for call in self.engineer.await_args_list],
                         ["org/first", "org/second", "org/third"])
        snap = data.snapshot(self.root)
        self.assertEqual(snap["runs"][0]["approved"], 3)
        self.assertEqual(snap["runs"][0]["screened"], 3)
        self.assertFalse(repos.read_repo_flags(self.repo_file)["org/go-only"][1])
        self.assertEqual(next(i for i in snap["queue"]["issues"] if i["repo"] == "org/go-candidate")["status"],
                         "NEEDS_MANUAL_PLAN")

    def test_failed_post_scan_keeps_new_repository_available_for_engineering(self):
        with patch.object(david, "Screener"), patch.object(repos, "discover",
                return_value=(["https://github.com/org/new"], 1)), patch.object(
                evaluation, "evaluate_repository", return_value=("ready", [READY | report()])), \
                state(self.path) as db, self.assertLogs(level="WARNING"):
            self.client.search_prs.side_effect = repos.GitHubUnavailable("rate limited")
            self.assertEqual(asyncio.run(david.run_target(self.root, db, Options())), "COMPLETED")
        self.assertEqual(repos.read_repo_flags(self.repo_file)["org/new"], (False, True))
        self.engineer.assert_awaited_once()
        events = data.snapshot(self.root)["runs"][0]["events"]
        self.assertTrue(any(ev["stage"] == "warning" and "rate limited" in ev["message"] for ev in events))

    def test_expansion_error_is_visible_and_does_not_loop(self):
        with patch.object(repos, "discover", side_effect=OSError("offline")) as discover, \
                state(self.path) as db, self.assertLogs(level="WARNING"):
            self.assertEqual(asyncio.run(david.run_target(self.root, db, Options())), "EXHAUSTED")
            self.assertIn("warnings", data.history(db)[0][0]["reason"])
        discover.assert_called_once()
        self.engineer.assert_not_called()

    def test_discovery_never_swallows_stop(self):
        from orchestration.runs import Stopped

        with patch.object(repos, "discover", side_effect=Stopped("stop")), state(self.path) as db:
            self.assertEqual(asyncio.run(david.run_target(self.root, db, Options())), "STOPPED")

    def test_stop_at_next_checkpoint(self):
        self.add("one", "two")
        request = ""
        async def solve(root, args, repo, report, log):
            nonlocal request
            log.begin("engineering", 1, [])
            log.finish({}, USAGE)
            request = "stop"
            log.begin("review", "hash", [])
            self.fail("Started a new model call after stop")
        self.engineer.side_effect = solve
        with state(self.path) as db:
            config = Options(target_patches=2, discover_repos=False)
            self.assertEqual(asyncio.run(david.run_target(self.root, db, config, control=lambda: request)), "STOPPED")
            self.assertEqual(usage(db, 1)["calls"], 1)
        self.assertEqual(self.engineer.await_count, 1)

    def test_invalid_catalog_selection_never_sends_a_task(self):
        with patch.object(server.agent, "connection") as connect:
            provider = connect.return_value.__aenter__.return_value
            provider.list_models.return_value = []
            with self.assertRaisesRegex(ValueError, "Unavailable model"):
                asyncio.run(server.models("agy", Options(model="unknown-model")))
            provider.check_model.assert_not_called()
            provider.run.assert_not_called()

    def test_migrate_existing_ledger_without_losing_checkpoint(self):
        import sqlite3
        self.path.parent.mkdir(parents=True)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("CREATE TABLE calls(id INTEGER PRIMARY KEY,job,phase,step,fingerprint,response,usage,started)")
            db.execute("INSERT INTO calls(phase,response) VALUES ('review','saved')")
        with state(self.path) as db:
            row = db.execute("SELECT response,run_id FROM calls").fetchone()
            self.assertEqual(tuple(row), ("saved", None))

    def test_screening_skips_failed_repo_and_obeys_cap(self):
        repos.write_links(self.repo_file, ["https://github.com/org/" + x for x in "abc"])
        with patch.object(david, "Screener"), patch.object(evaluation, "evaluate_repository",
                side_effect=[OSError("network"), ("no bugs", [])]) as screen:
            self.assertEqual(self.run_for(max_repos=2), "LIMIT")
            self.assertEqual([c.args[0] for c in screen.call_args_list], ["org/a", "org/b"])
            self.assertFalse(repos.read_repo_flags(self.repo_file)["org/a"][1])

    def test_contributor_thresholds_cache_window_and_dedup(self):
        repos.write_links(self.repo_file, ["https://github.com/org/a"])
        def activity(name, count, projects):
            return [dict(merge(name, f"org/{i % projects}"), id=f"{name}-{i}") for i in range(count)]
        people = {"many": activity("many", 10, 5), "few": activity("few", 10, 4),
                  "rare": activity("rare", 9, 5)}
        def search(q, field, start, end):
            self.assertEqual((end - start).days, 89)
            if q.startswith("repo:"):
                return [merge(n, "org/a") for n in [*people, "seed", "test-bot"]]
            results = people[q.split(":")[1].split()[0]]
            return results + results
        self.client.search_prs.side_effect = search
        with closing(finder.open_state(self.root / "scan.db", False)) as db:
            def scan(day, threshold=10):
                return finder.find_contributors(lambda: self.client, self.repo_file, {"seed"},
                                                day, 90, 5, 50, db, min_merges=threshold)
            today = date.today()
            self.assertEqual(scan(today), (["many"], 3, 3))
            self.assertEqual(scan(today, 11), ([], 0, 0))
            self.assertEqual(scan(today + timedelta(days=1)), (["many"], 3, 3))

    def test_bounded_expansion_prioritizes_new_seeds_and_preserves_flags(self):
        repos.write_links(self.repo_file, ["https://github.com/org/a"])
        repos.mark_repos(self.repo_file, ["org/a"], processed=True)
        self.client.search_prs.side_effect = [[merge("new", "org/a")], [merge("new", "org/a")],
                                              [merge("next", "org/b")], [merge("next", "org/b")]]
        with state(self.path) as db, patch.object(repos, "discover", return_value=(
                ["https://github.com/org/a", "https://github.com/org/b"], 2)) as discover:
            log = Target(db, Options(rounds=1, min_repos=1, min_merges=1))
            expand(self.root, self.client, log)
            expand(self.root, self.client, log)
            self.assertEqual(discover.call_count, 1)
            self.assertEqual(discover.call_args.args[1], ["new"])
        self.assertEqual(repos.read_repo_flags(self.repo_file), {"org/a": (True, True), "org/b": (True, False)})
        self.assertEqual(self.seed.read_text().splitlines(), ["seed", "new", "next"])

    def test_completion_during_snapshot_does_not_advertise_stale_idle_counts(self):
        worker = server.Worker(self.root)
        with patch.object(server, "Worker", return_value=worker), \
                TestClient(server.application(self.root), base_url=server.ORIGIN) as api:
            worker.active = 1
            def finish_during_read(root):
                worker.active = None
                return {"runs": [{"approved": 0}]}
            with patch.object(data, "snapshot", side_effect=finish_during_read):
                snap = api.get("/api/state").json()
                self.assertEqual(snap["active"], 1)

    def test_http_security_preflight_and_worker(self):
        self.add("a")
        with TestClient(server.application(self.root), base_url=server.ORIGIN) as api:
            self.assertEqual(api.get("/api/state", headers={"host": "evil.test"}).status_code, 403)
            headers = {"origin": server.ORIGIN, "x-david-token": api.get("/api/state").json()["token"]}
            self.assertEqual(api.post("/api/runs", json={}).status_code, 403)
            self.assertEqual(api.post("/api/runs", json={}, headers={**headers, "origin": "null"}).status_code, 403)
            self.assertEqual(api.post("/api/runs", json={"target_patches": 0}, headers=headers).status_code, 422)
            config = dict(discover_repos=False, discover_contributors=False)
            with patch.object(server, "diagnostics", return_value={"checks": {"model": False}}) as check:
                self.assertEqual(api.post("/api/runs", json=config, headers=headers).status_code, 409)
                self.engineer.assert_not_called()
                check.return_value = {"checks": {"model": True}}
                self.assertEqual(api.post("/api/preview", json=config, headers=headers).json()["config"]["max_calls"], 12)
                self.engineer.assert_not_called()
                self.assertEqual(api.post("/api/runs", json=config, headers=headers).json()["id"], 1)
                for _ in range(100):
                    snap = api.get("/api/state").json()
                    if snap["active"] is None:
                        break
                    time.sleep(.01)
                self.assertEqual(snap["runs"][0]["approved"], 1)
                self.assertEqual(api.get("/api/patch/1").status_code, 404)

    def test_patch_inspection_is_confined(self):
        with state(self.path) as db:
            log = Target(db, Options())
            log.claim("org/a", 1, SHA)
            db.execute("UPDATE run_jobs SET directory='../outside'")
            with self.assertRaises(FileNotFoundError):
                data.patch(self.root, 1, 1)
            folder = self.root / "workspace/engineering/run-test"
            folder.mkdir(parents=True)
            log.artifacts(folder)
            (folder / "changes.patch").write_text("+<script>alert(1)</script>")
            (folder / "verification.json").write_text(json.dumps({"stages": [
                {"name": "full", "after": {"tests": {"one": "passed"}}}]}))
            log.outcome("APPROVED")
        self.assertEqual(data.patch(self.root, 1, 1)["attempts"][0]["stages"][0]["after"], {"passed": 1})
