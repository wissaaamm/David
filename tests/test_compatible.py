"""Recovery after all queued projects require a manual plan."""
from datetime import date
import sqlite3
import unittest
from unittest.mock import Mock, patch

from discovery import compatible


def project(name, **values):
    return dict(dict(full_name=name, language="Python", private=False, archived=False, disabled=False,
                     fork=False, has_issues=True, license={"spdx_id": "MIT"}), **values)


def merges(name, external, count=10):
    for i in range(count):
        yield dict(id=f"{name}/{i}", repository_url="https://api.github.com/repos/"+name,
                   user=dict(type="User", login=f"person{i%5}"),
                   author_association="CONTRIBUTOR" if i < external else "MEMBER",
                   repository=dict(private=False, archived=False, disabled=False, html_url="https://github.com/"+name))


class RecoveryTests(unittest.TestCase):
    def test_recovery_filters_before_ranking_and_honors_external_merges_and_policy(self):
        client = Mock()
        client.get.return_value = dict(items=[
            project("org/app"), project("org/known"), project("org/restricted"), project("org/internal"),
            project("org/few"), project("org/go", language="Go"), project("org/nolicense", license=None),
            project("org/fork", fork=True)])
        client.search_prs.return_value = [*merges("org/app", 2), *merges("org/internal", 1),
                                          *merges("org/few", 5, 9), *merges("org/restricted", 5)]
        with (patch.object(compatible.GitHubEvidence, "contribution_guide",
                           side_effect=lambda name: "No AI assistance" if name == "org/restricted" else ""),
              patch.object(compatible, "has_available_report", return_value=True) as available):
            result = compatible.find_compatible(client, ["Org/Known"], date.today(), runtime="python")
        self.assertEqual(result, ["https://github.com/org/app"])
        available.assert_called_once_with(unittest.mock.ANY, "org/app")
        scope = client.search_prs.call_args.args[0]
        for name in ("org/known", "org/go", "org/nolicense", "org/fork"):
            self.assertNotIn(name, scope)

    def test_compatible_search_covers_six_families(self):
        client = Mock()
        client.get.return_value = {"items": []}
        self.assertEqual(compatible.find_compatible(client, [], date.today()), [])
        self.assertEqual({call.kwargs["q"].split("language:")[1] for call in client.get.call_args_list},
                         {"python", "c", "c++", "go", "java", "javascript", "typescript", "rust"})

    def test_reports_need_complete_context_and_no_assignment_or_linked_fix(self):
        github = Mock()
        report = dict(state="OPEN", assigned=False, closing_prs=[], incomplete_pr_history=False,
                      older_context_omitted=False)
        github.recent_bugs.return_value = [1, 2, 3, 4]
        github.issue.side_effect = [None, dict(report, assigned=True), dict(report, older_context_omitted=True),
                                    dict(report, closing_prs=[{"state": "OPEN"}])]
        self.assertFalse(compatible.has_available_report(github, "org/app"))
        github.issue.side_effect = [dict(report, state="CLOSED"), report]
        self.assertTrue(compatible.has_available_report(github, "org/app"))

    def test_failure_to_confirm_policy_does_not_enqueue_a_project(self):
        client = Mock()
        client.get.return_value = dict(items=[project("org/app")])
        client.search_prs.return_value = list(merges("org/app", 5))
        warnings = []
        with patch.object(compatible.GitHubEvidence, "contribution_guide", side_effect=OSError):
            self.assertFalse(compatible.find_compatible(client, [], date.today(), warn=warnings.append))
        self.assertEqual(len(warnings), 1)

    def test_cached_deferrals_expire_and_do_not_mask_new_or_previously_supported_projects(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.executescript("""
            CREATE TABLE events(run INTEGER, stage TEXT, message TEXT);
            INSERT INTO events VALUES (1,'offline_runtimes','go,python'),(2,'offline_runtimes','python');
            CREATE TABLE runs(id INTEGER, config TEXT, started INTEGER);
            CREATE TABLE screenings(run INTEGER, repo TEXT, done INTEGER, PRIMARY KEY(run,repo));
            INSERT INTO runs VALUES (1,'{"runtime":"auto"}',unixepoch()-100),
                (2,'{"runtime":"php"}',unixepoch()),(3,'{"runtime":"python"}',unixepoch());
            INSERT INTO screenings VALUES (1,'Org/Go',-1),(1,'Org/Done',1),(2,'Org/Python',-1);
        """)
        pending = ["org/go", "Org/Python", "Org/Done", "org/new"]
        self.assertEqual(compatible.reuse_deferrals(db, 3, pending, "go,java,python"), 0)
        self.assertEqual(compatible.reuse_deferrals(db, 3, pending, "go,python"), 1)
        self.assertEqual(db.execute("SELECT repo,done FROM screenings WHERE run=3").fetchall(), [("org/go", -2)])
        db.execute("UPDATE runs SET started=unixepoch()-86401 WHERE id=1")
        self.assertEqual(compatible.reuse_deferrals(db, 4, pending, "go,python"), 0)
