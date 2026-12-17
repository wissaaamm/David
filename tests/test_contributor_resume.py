import io
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from discovery import find_contributers as finder
from discovery.find_repos import REPO_PREFIX, mark_repos, read_repo_flags, write_links
from evaluate import evaluate_repos


def merge(login, repo):
    return {
        "id": f"{login}:{repo}", "repository_url": REPO_PREFIX + repo,
        "user": {"login": login, "type": "User"}, "author_association": "CONTRIBUTOR",
    }


class ResumeTests(unittest.TestCase):
    def test_evaluator_uses_processed_flag_and_leaves_failures_unprocessed(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            repos = root / "repos.md"
            write_links(repos, [f"https://github.com/org/{name}" for name in ("one", "two", "three")])
            mark_repos(repos, ["org/one"], processed=True)
            mark_repos(repos, ["org/two"], contributors_checked=True)
            with (
                closing(evaluate_repos.open_state(root / "evaluation.sqlite3")) as state,
                patch.object(evaluate_repos, "evaluate_repository", side_effect=[("Screened", []), OSError("offline")]) as evaluate,
                self.assertLogs(level="ERROR"),
            ):
                evaluate_repos.run_batch(state, [], 3, Mock(), Mock(), root, root / "report.md", repos)
            self.assertEqual([call.args[0] for call in evaluate.call_args_list], ["org/two", "org/three"])
            self.assertEqual(read_repo_flags(repos), {
                "org/one": (False, True), "org/two": (True, True), "org/three": (False, False),
            })

    def test_discovery_keeps_both_flags_and_initializes_new_repos(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "repos.md"
            path.write_text("- <https://github.com/org/one>\n", encoding="utf-8")
            mark_repos(path, ["ORG/ONE"], contributors_checked=True)
            mark_repos(path, ["org/one"], processed=True)
            write_links(path, ["https://github.com/org/two"])
            self.assertEqual(read_repo_flags(path), {"org/one": (True, True), "org/two": (False, False)})

    def test_scans_next_repo_and_drains_saved_candidates(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "repos.md").write_text(
                "- <https://github.com/org/one>\n- <https://github.com/org/two>\n", encoding="utf-8",
            )
            (root / "data").mkdir()
            seed = root / "data" / "contributers.md"
            seed.write_text("existing\n", encoding="utf-8")
            github = Mock()
            github.search_prs.side_effect = [
                [merge("alice", "org/one"), merge("bob", "org/one")], [],
                [], [merge("bob", "org/one")],
            ]
            options = ["--max-seed-repos", "1", "--max-candidates", "1", "--min-repos", "1", "--min-merges", "1"]
            with patch.object(finder, "ROOT", root), patch.object(finder, "github_client", return_value=github):
                with redirect_stdout(io.StringIO()):
                    self.assertEqual(finder.main(options), 0)
                    self.assertEqual(finder.main(options), 0)
                    self.assertEqual(finder.main(options), 0)
            self.assertEqual(seed.read_text(encoding="utf-8").splitlines(), ["existing", "bob"])
            self.assertEqual(read_repo_flags(root / "repos.md"), {"org/one": (True, False), "org/two": (True, False)})
            self.assertEqual([call.args[0] for call in github.search_prs.call_args_list], [
                "repo:org/one is:merged", "author:alice is:merged", "repo:org/two is:merged", "author:bob is:merged",
            ])

    def test_resumes_after_author_error_without_repeating_completed_checks(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "repos.md").write_text("https://github.com/org/one\n", encoding="utf-8")
            (root / "data").mkdir()
            seed = root / "data" / "contributers.md"
            seed.write_text("existing\n", encoding="utf-8")
            github = Mock()
            github.search_prs.side_effect = [
                [merge("alice", "org/one"), merge("bob", "org/one")],
                [merge("alice", "org/one")], OSError("GitHub unavailable"), [merge("bob", "org/one")],
            ]
            with patch.object(finder, "ROOT", root), patch.object(finder, "github_client", return_value=github):
                with redirect_stderr(io.StringIO()), redirect_stdout(io.StringIO()):
                    self.assertEqual(finder.main(["--min-repos", "1", "--min-merges", "1"]), 1)
                    self.assertEqual(seed.read_text(encoding="utf-8").splitlines(), ["existing"])
                    self.assertEqual(finder.main(["--min-repos", "1", "--min-merges", "1"]), 0)
            self.assertEqual(seed.read_text(encoding="utf-8").splitlines(), ["existing", "alice", "bob"])
            self.assertEqual([call.args[0] for call in github.search_prs.call_args_list], [
                "repo:org/one is:merged", "author:alice is:merged", "author:bob is:merged", "author:bob is:merged",
            ])
