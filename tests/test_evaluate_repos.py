import sqlite3
import unittest
from urllib.error import HTTPError
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from evaluate.evaluate_repos import (
    evaluate_repository, inspect_issue, next_repos, open_state, read_repos, run_batch,
)
from evaluate.github_evidence import GitHubEvidence
from evaluate.inspection import BareSource, TRIAGE, validate_json


REPO = "org/tool"
ISSUE = {
    "number": 12, "title": "Counter advances twice", "body": "Counter advances twice on reset",
    "url": "https://github.com/org/tool/issues/12", "state": "OPEN", "assigned": False,
    "closing_prs": [], "related_prs": [], "comments": [], "updated_at": "2026-12-01",
    "incomplete_pr_history": False,
}
METADATA = {"isPrivate": False, "isArchived": False, "isDisabled": False, "hasIssuesEnabled": True}


def report(status="READY"):
    return {
        "status": status, "expected": "Advance once", "actual": "Advances twice",
        "root_cause": "Calls advance twice", "fix": "Remove the second call",
        "regression_test": "Reset then check that the counter advanced once", "reason": "Reviewed the reset path",
        "evidence": [{"path": "counter.py", "start": 4, "end": 5, "explanation": "Both calls"}],
        "reproduction": "ISSUE_DISCUSSION", "reproduction_url": ISSUE["url"],
        "confidence": "high", "fix_size": "small",
    }


def source():
    result = Mock(
        commit="a" * 40, file_listing=Mock(return_value=["counter.py"]),
        excerpt=Mock(return_value={"path": "counter.py", "start": 3, "end": 5, "lines": ["", "advance()", "advance()"]}),
    )
    return result


class InspectionTests(unittest.TestCase):
    def test_inherited_guide_when_github_reports_a_missing_project_path(self):
        client = Mock()
        api = "https://api.github.com/repos/org/tool/contents/CONTRIBUTING.md"
        html = "https://github.com/org/.github/blob/main/CONTRIBUTING.md"
        guide = dict(url=api, html_url=html)
        profile = dict(files=dict(contributing=guide))
        missing = OSError("missing")
        missing.__cause__ = HTTPError(api, 404, "Not Found", {}, None)
        client.get.side_effect = [profile, missing, dict(encoding="base64", content="Z3VpZGU=")]
        self.assertEqual(GitHubEvidence(client).contribution_guide(REPO), "guide")
        client.get.assert_called_with("/repos/org/.github/contents/CONTRIBUTING.md", ref="main")
        for link, error in ((html.replace("org/", "other/"), missing),
                            (html.replace("github.com", "example.org"), missing),
                            (html.replace("CONTRIBUTING.md", "README.md"), missing),
                            (html, OSError("rate limited"))):
            guide["html_url"] = link
            client.get.reset_mock()
            client.get.side_effect = [profile, error]
            with self.assertRaises(OSError):
                GitHubEvidence(client).contribution_guide(REPO)
            self.assertEqual(client.get.call_count, 2)

    def test_unlabeled_reports_share_a_bounded_deduplicated_queue(self):
        github = GitHubEvidence(Mock())

        def issue(number, title="Broken output", body="To reproduce: call parse('x')", labels=()):
            return dict(number=number, createdAt=f"2026-12-{number:02d}", title=title, body=body,
                        assignees={"totalCount": 0}, labels={"nodes": [{"name": name} for name in labels],
                                                           "pageInfo": {"hasNextPage": False}})

        recent = [issue(10), issue(9, "Parser", "Minimal example: parse('x') raises ValueError: bad token"),
                  issue(8, "Outputs A", "Actual behavior: A. Expected behavior: B."),
                  issue(11, "Support request", "To reproduce a crash, use X"),
                  issue(12, labels=["enhancement"]), issue(13, body="To reproduce a SQL injection"),
                  issue(14, body="Please help"), issue(15, "New feature", "Expected behavior: A"),
                  dict(issue(16), assignees={"totalCount": 1})]
        with patch.object(github, "repository", return_value={"recent": {"nodes": recent}}) as query:
            self.assertEqual(github.recent_bugs(REPO, {"labels": {"nodes": []}}), [10, 9, 8])
            self.assertIn("recent: issues(first: 20", query.call_args.args[1])
        data = {"recent": {"nodes": recent}, "list0": {"nodes": [
            {"number": i, "createdAt": f"2026-12-{i:02d}"} for i in (10, 7, 6, 5)]}}
        with patch.object(github, "repository", return_value=data):
            self.assertEqual(github.recent_bugs(REPO, {"labels": {"nodes": [{"name": "bug"}]}}),
                             [10, 9, 8, 7, 6])

    def test_evaluation_clones_only_when_there_is_a_lead(self):
        github = Mock(spec=GitHubEvidence)
        github.metadata.return_value = METADATA
        github.contribution_guide.return_value = "AI-assisted contributions are prohibited."
        github.recent_bugs.return_value = [8, 9, 12]
        issues = {
            8: ISSUE | {"number": 8, "assigned": True},
            9: ISSUE | {"number": 9, "closing_prs": [{"state": "OPEN"}]},
            12: ISSUE,
        }
        github.issue.side_effect = lambda _, number: issues[number]
        codex = Mock()
        clone = Mock(return_value=source())

        with TemporaryDirectory() as directory:
            codex.ask.return_value = {
                "decision": "DISALLOWED", "policy_quote": github.contribution_guide.return_value,
                "reason": "Contribution policy", "leads": [],
            }
            reason, reports = evaluate_repository(REPO, github, codex, directory, clone)
            self.assertIn("disallows", reason)
            self.assertEqual(reports, [])
            clone.assert_not_called()
            self.assertEqual([issue["number"] for issue in codex.ask.call_args.args[1]["issues"]], [12])

            codex.ask.side_effect = [
                {"decision": "CONTINUE", "policy_quote": "", "reason": "No leads", "leads": []},
                {"decision": "CONTINUE", "policy_quote": "", "reason": "Inspect", "leads": [12]},
                {"report": report("REJECTED"), "requests": []},
            ]
            self.assertEqual(evaluate_repository(REPO, github, codex, directory, clone)[1], [])
            clone.assert_not_called()
            self.assertEqual(evaluate_repository(REPO, github, codex, directory, clone)[1][0]["issue_number"], 12)
            clone.assert_called_once()

    def test_statuses_and_final_availability(self):
        github = Mock(spec=GitHubEvidence)
        codex = Mock()
        request = {"path": "counter.py", "start": 3, "end": 5}
        for status, issue, expected in (
            ("READY", ISSUE, "READY"),
            ("READY", ISSUE | {"closing_prs": [{"state": "OPEN"}]}, "ALREADY_ADDRESSED"),
            ("READY", ISSUE | {"assigned": True}, "REJECTED"),
            ("READY", ISSUE | {"updated_at": "2026-12-02"}, "NEEDS_INVESTIGATION"),
            ("NEEDS_INVESTIGATION", ISSUE, "NEEDS_INVESTIGATION"),
            ("REJECTED", ISSUE, "REJECTED"),
            ("ALREADY_ADDRESSED", ISSUE, "ALREADY_ADDRESSED"),
        ):
            with self.subTest(status=status, expected=expected):
                github.reset_mock()
                github.issue.return_value = issue
                codex.ask.side_effect = [
                    {"report": None, "requests": [request]}, {"report": report(status), "requests": []},
                ]
                result = inspect_issue(github, codex, REPO, ISSUE, source())
                self.assertEqual(result["status"], expected)
                self.assertEqual(result["commit"], "a" * 40)
                self.assertEqual(result["reproduction"], "ISSUE_DISCUSSION")
                self.assertEqual(github.issue.call_count, int(status == "READY"))

    def test_unseen_evidence_cannot_make_issue_ready(self):
        github, codex = Mock(spec=GitHubEvidence), Mock()
        codex.ask.return_value = {
            "report": report() | {"reproduction_url": "https://example.org/other"},
            "requests": [],
        }
        result = inspect_issue(github, codex, REPO, ISSUE, source())
        self.assertEqual(result["status"], "NEEDS_INVESTIGATION")
        self.assertEqual(result["evidence"], [])
        self.assertEqual(result["reproduction"], "NEEDS_VERIFICATION")
        github.issue.assert_not_called()

    def test_missing_and_unsafe_paths_never_reach_git(self):
        bare = BareSource.__new__(BareSource)
        bare.directory = Path("not-used")
        bare.files = {"counter.py": "blob"}
        bare.git = Mock()
        for path in ("missing", "../private", "C:/private", "a\\b", "/absolute"):
            self.assertIn("error", bare.excerpt(path, 1, 4))
        self.assertIn("error", bare.excerpt("counter.py", 1, 121))
        bare.git.assert_not_called()
        bare.git.side_effect = [b"4", b"a\nb\n"]
        selected = bare.excerpt("counter.py", 1, 4)
        self.assertEqual(selected["end"], 2)
        self.assertEqual(selected["lines"], ["a", "b"])

    def test_rejects_invalid_model_shape_and_unscreened_lead(self):
        with self.assertRaises(ValueError):
            validate_json({"decision": "CONTINUE", "reason": "", "policy_quote": "", "leads": ["12"]}, TRIAGE)
        with self.assertRaises(ValueError):
            validate_json({"decision": "CONTINUE", "reason": "", "policy_quote": "", "leads": [12, 13, 14]}, TRIAGE)
        github, codex, clone = Mock(spec=GitHubEvidence), Mock(), Mock()
        github.metadata.return_value = METADATA
        github.contribution_guide.return_value = ""
        github.recent_bugs.return_value = [12]
        github.issue.return_value = ISSUE
        codex.ask.return_value = {"decision": "CONTINUE", "leads": [99]}
        with self.assertRaisesRegex(ValueError, "outside the eligible set"):
            evaluate_repository(REPO, github, codex, Path("."), clone)
        clone.assert_not_called()


class BatchTests(unittest.TestCase):
    def test_restarts_from_failures_and_ranks_saved_reports(self):
        saved = report() | {"issue_number": 12, "commit": "a" * 40, "title": ISSUE["title"]}
        with TemporaryDirectory() as directory, patch("evaluate.evaluate_repos.evaluate_repository") as evaluate:
            root = Path(directory)
            repo_list = root / "repos.md"
            repo_list.write_text("# Repos\n- <https://github.com/org/one>\n- <https://github.com/ORG/ONE>\n"
                                 "- <https://github.com/org/two>\n- <https://github.com/org/three>\n", encoding="utf-8")
            repos = read_repos(repo_list)
            output = root / "report.md"
            evaluate.side_effect = [OSError("temporary"), ("Found a candidate", [saved])]
            with closing(open_state(root / "state.sqlite3")) as state:
                with self.assertLogs(level="ERROR"):
                    self.assertEqual(run_batch(state, repos, 2, Mock(), Mock(), root, output), (1, 1, 1, 1))
                self.assertIn("Retry pending", output.read_text(encoding="utf-8"))

            with closing(sqlite3.connect(root / "state.sqlite3")) as state:
                self.assertEqual(next_repos(state, repos, 5), ["org/one", "org/three"])
                evaluate.side_effect = [
                    ("Found a candidate", [saved | {"confidence": "medium"}]),
                    ("No eligible issues", []),
                ]
                self.assertEqual(run_batch(state, repos, 5, Mock(), Mock(), root, output), (2, 0, 2, 2))
                text = output.read_text(encoding="utf-8")
                self.assertLess(text.index("READY · org/two"), text.index("READY · org/one"))
                self.assertNotIn("Retry pending", text)
                self.assertEqual(next_repos(state, repos, 5), [])


if __name__ == "__main__":
    unittest.main()
