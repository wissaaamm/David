import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from dashboard import actions


def pull(number, state="OPEN", **fields):
    result = dict(number=number, title="Fix", createdAt="2026-12-19T00:00:00Z", state=state,
                  isDraft=False, author={"login": "sam"}, repository=dict(nameWithOwner="org/tool", isPrivate=False),
                  closingIssuesReferences=dict(nodes=[dict(repository=dict(nameWithOwner="org/tool"), number=42)]))
    return dict(result, **fields)


def page(nodes, cursor=None):
    return dict(data=dict(search=dict(nodes=nodes, issueCount=len(nodes),
                                      pageInfo=dict(hasNextPage=bool(cursor), endCursor=cursor))))


class Actions(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        auth = patch.object(actions.repos, "github_client")
        self.client = auth.start().return_value
        self.addCleanup(auth.stop)
        self.viewer = {"data": {"viewer": {"login": "sam"}}}

    def test_sync_keeps_public_upstream_only_and_distinguishes_closed(self):
        self.client.request.side_effect = [
            self.viewer, page([pull(1, "CLOSED"), pull(2, "MERGED"), pull(3, isDraft=True)], "next"),
            page([pull(2, "MERGED"), pull(4, author={"login": "other"}),
                  pull(5, repository=dict(nameWithOwner="sam/mine", isPrivate=False)),
                  pull(6, repository=dict(nameWithOwner="private/org", isPrivate=True))])]
        result = actions.sync_history(self.root)
        self.assertEqual([p["status"] for p in result["pulls"]], ["CLOSED", "MERGED", "DRAFT"])
        self.assertEqual(result["pulls"][0]["issues"], [42])
        self.assertEqual(json.loads(self.client.request.call_args.args[1])["variables"]["after"], "next")
        self.assertEqual(actions.history(self.root), result)
        self.client.request.side_effect = [self.viewer, page([pull(10)], "cursor"), {"errors": ["partial"]}]
        with self.assertRaises(OSError):
            actions.sync_history(self.root)
        self.assertEqual(actions.history(self.root), result)

    def test_find_by_login_preserves_queue_flags(self):
        queue = self.root / "repos.md"
        actions.repos.write_repo_flags(queue, {"org/app": (True, False)})
        links = ["https://github.com/org/app", "https://github.com/org/new"]
        with patch.object(actions.repos, "discover", return_value=(links, 2)) as search:
            message = actions.discover(self.root, "repositories", None, "sam", Mock())
            self.assertEqual(search.call_args.args[1], ["sam"])
        self.assertIn("Added 1", message)
        self.assertEqual(actions.repos.read_repo_flags(queue), {"org/app": (True, False), "org/new": (False, False)})

    def test_contributor_search_uses_limits_and_appends_only_new_logins(self):
        actions.repos.write_repo_flags(self.root / "repos.md", {"org/app": (False, False)})
        options = SimpleNamespace(scan_size=8, days=90, min_repos=5, min_merges=10, checks=50)
        with patch.object(actions.contributors, "find_contributors", return_value=(["sam"], 1, 1)) as search:
            for _ in range(2):
                actions.discover(self.root, "contributors", options, "", Mock())
            self.assertEqual(search.call_args.args[8], 8)
        self.assertEqual((self.root / "data/contributers.md").read_text().splitlines(), ["sam"])

    def test_rejects_bad_login_and_missing_inputs_before_api_calls(self):
        for kind, login in (("repositories", "bad login"), ("repositories", ""), ("contributors", "")):
            with self.assertRaises(ValueError):
                actions.discover(self.root, kind, None, login, Mock())
        self.client.request.assert_not_called()
