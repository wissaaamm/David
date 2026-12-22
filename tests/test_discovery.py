"""Offline reproductions of GitHub discovery failures and recovery."""

from contextlib import closing
from datetime import date, timedelta
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from discovery import find_contributers as finder, find_repos as repos
from tests.test_contributor_resume import merge


START = date(2026, 6, 21)
END = date(2026, 12, 17)
LIMIT = {"errors": [{"message": "Resource limits for this query exceeded."}] * 7}


def page(identifier, cursor=None):
    node = dict(id=identifier, author={"__typename": "User", "login": "dev"},
                authorAssociation="CONTRIBUTOR", repository=dict(
                    nameWithOwner="org/app", isPrivate=False, isArchived=False,
                    isDisabled=False, url="https://github.com/org/app"))
    return {"data": {"search": dict(issueCount=1, nodes=[node], pageInfo={
        "hasNextPage": bool(cursor), "endCursor": cursor})}}


class DiscoverySearchTests(unittest.TestCase):
    def test_truncated_github_response_retries_without_accepting_partial_data(self):
        client = repos.AuthenticatedGitHub()
        client.read_response = Mock(side_effect=[b'{"data": [1', b'{"data":[1,2]}'])
        with patch.object(repos.time, "sleep"):
            self.assertEqual(client.request("/graphql", b"{}"), {"data": [1, 2]})
            client.read_response = Mock(return_value=b'{"data":')
            with self.assertRaisesRegex(OSError, "incomplete JSON"):
                client.request("/graphql", b"{}")
            self.assertEqual(client.read_response.call_count, 3)

    def test_auth_retry_only_on_timeout(self):
        timeout = repos.subprocess.TimeoutExpired("gh", 15)
        with patch.object(repos.shutil, "which", return_value="gh"), patch.dict(repos.os.environ, {}, clear=True), \
                patch.object(repos.subprocess, "run") as check:
            check.side_effect = [timeout, Mock(returncode=0)]
            self.assertIsInstance(repos.github_client(require_auth=True), repos.AuthenticatedGitHub)
            self.assertEqual(check.call_count, 2)
            check.reset_mock()
            check.side_effect = [Mock(returncode=1)]
            with self.assertRaisesRegex(OSError, "Sign in"):
                repos.github_client(require_auth=True)
            self.assertEqual(check.call_count, 1)
            check.side_effect = [timeout, timeout]
            with self.assertRaisesRegex(OSError, "timed out"):
                repos.github_client(require_auth=True)

    def test_expensive_late_page_discards_partial_data_and_restarts_each_half(self):
        client = repos.AuthenticatedGitHub()
        client.request = Mock(side_effect=[
            page("stale", "next"), {**LIMIT, **page("partial")}, page("first"), LIMIT,
            page("second"), page("third")])
        scope = "author:busy is:closed is:unmerged"
        hits = list(client.search_prs(scope, "closed", START, END))
        self.assertEqual([row["id"] for row in hits], ["first", "second", "third"])
        variables = [json.loads(c.args[1])["variables"] for c in client.request.call_args_list]
        self.assertEqual([v["cursor"] for v in variables], [None, "next", None, None, None, None])
        self.assertEqual([v["filter"] for v in variables], [
            f"is:pr is:public {scope} closed:{span}" for span in (
                "2026-06-21..2026-12-17", "2026-06-21..2026-12-17", "2026-06-21..2026-09-18",
                "2026-09-19..2026-12-17", "2026-09-19..2026-11-02", "2026-11-03..2026-12-17")])

    def test_one_bad_author_does_not_lose_other_candidates_or_successful_searches(self):
        client = repos.AuthenticatedGitHub()
        def answer(endpoint, body):
            query = json.loads(body)["variables"]["filter"]
            if "author:busy" in query and "is:unmerged" in query:
                return LIMIT
            response = page("pr")
            if "author:busy" in query:
                response["data"]["search"]["nodes"][0]["repository"]["nameWithOwner"] = "org/first"
            return response
        client.request = Mock(side_effect=answer)
        warnings = []
        links, seen = repos.discover(client, ["busy", "dev"], END, 180, 90, 1, 1, warn=warnings.append)
        self.assertEqual((links, seen), (["https://github.com/org/app"], 2))
        self.assertEqual(len(warnings), 1)
        self.assertIn("author:busy", warnings[0])
        self.assertEqual(warnings[0].count("resource limit"), 1)
        self.assertLess(client.request.call_count, 16)

    def test_split_budget_and_global_errors_are_bounded(self):
        client = repos.AuthenticatedGitHub()
        client.request = Mock(return_value=LIMIT)
        with patch.object(repos, "MAX_SEARCH_SPLITS", 2), self.assertRaises(repos.SearchError):
            list(client.search_prs("author:dev", "merged", START, END))
        self.assertEqual(client.request.call_count, 3)
        client.request = Mock(return_value={"errors": [{"type": "RATE_LIMITED", "message": "slow down"}]})
        with self.assertRaises(repos.GitHubUnavailable):
            repos.discover(client, ["dev", "next"], END, 180, 90, 1, 1)
        client.request.assert_called_once()

    def test_rest_incomplete_page_never_duplicates_hits(self):
        client = repos.GitHub()
        def response(value, count=1, incomplete=False):
            return dict(items=[value], total_count=count, incomplete_results=incomplete)
        client.get = Mock(side_effect=[response(1, 101), response(2, incomplete=True),
                                       response(1), response(2)])
        self.assertEqual(list(client.search_prs("is:merged", "merged", START, START + timedelta(days=1))), [1, 2])

    def test_failed_batches_and_authors_remain_retryable(self):
        with TemporaryDirectory() as tmp, closing(finder.open_state(":memory:", False)) as db:
            path = Path(tmp) / "repos.md"
            repos.write_links(path, ["https://github.com/org/app"])
            client = Mock()
            client.search_prs.side_effect = [
                repos.SearchError("batch incomplete"),
                [merge("alice", "org/app"), merge("bob", "org/app")],
                repos.SearchError("author incomplete"), [merge("bob", "org/app")],
                [merge("alice", "org/app")]]
            warnings = []
            def scan(existing):
                return finder.find_contributors(lambda: client, path, existing, END, 90, 1, 10, db,
                                                min_merges=1, warn=warnings.append)[0]
            self.assertEqual(scan(set()), [])
            self.assertEqual(repos.read_repo_flags(path)["org/app"], (False, False))
            self.assertEqual(scan(set()), ["bob"])
            self.assertEqual(repos.read_repo_flags(path)["org/app"], (True, False))
            self.assertEqual(scan({"bob"}), ["alice"])
            self.assertEqual(len(warnings), 2)
