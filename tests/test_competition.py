"""Offline examples of competing, historical and incidental references."""

import unittest
from unittest.mock import Mock

from discovery import competition, leads, opportunities, shortlist
from tests.test_opportunities import REPO, SHA, github, issue, tree


def pr(n=81, state="OPEN", title="Add shell completions", paths=("cli/main.go",), **fields):
    return dict(number=n, url=f"https://github.com/{REPO}/pull/{n}", title=title, state=state,
                files=dict(nodes=[dict(path=p) for p in paths], pageInfo=dict(hasNextPage=False)),
                closingIssuesReferences=dict(nodes=[], pageInfo=dict(hasNextPage=False))) | fields


class CompetitionTests(unittest.TestCase):
    def assess(self, *prs, recent=(), body="", **kwargs):
        report = dict(issue(17), title="DecodeRows drops blank records", body=body,
                      related_prs=list(prs)) | kwargs
        row = leads.Lead(REPO, SHA, "bug", report["title"], "csv/read.go", 42, "DecodeRows", 17,
                         "Empty records disappear", "Check blank rows", hold=leads.availability(report))
        api = Mock()
        api.client.get.return_value = dict(items=[], total_count=0, incomplete_results=False)
        api.repository.return_value = {f"p{p['number']}": p for p in (*prs, *recent)}
        decisions = competition.assess(REPO, api, [row], {17:report}, list(recent))
        return row.hold, decisions.get(row.number, [])

    def test_context_only_needs_complete_disjoint_files(self):
        hold, notes = self.assess(pr())
        self.assertFalse(hold)
        self.assertEqual(notes[0]["decision"], "context")
        incomplete = pr()
        incomplete["files"]["pageInfo"]["hasNextPage"] = True
        self.assertTrue(self.assess(incomplete)[0])
        self.assertTrue(self.assess(pr(paths=()))[0])
        self.assertTrue(self.assess(pr(paths=("csv/read.go",)))[0])

    def test_referenced_issue_requires_comparison_even_in_different_files(self):
        for body in ("Refs #17.", "Ref: sample/lib#17", "References https://github.com/sample/lib/issues/17"):
            hold, notes = self.assess(recent=[pr(state="MERGED", body=body)])
            self.assertTrue(hold)
            self.assertEqual(notes[0]["decision"], "review")
        for body in ("Refs #170", "Refs other/lib#17", "Refs #18"):
            self.assertFalse(self.assess(pr(state="MERGED", body=body))[0])

    def test_explicit_fixes_never_released(self):
        for state in ("OPEN", "MERGED"):
            self.assertTrue(self.assess(pr(), closing_prs=[pr(state=state)])[0])
            self.assertTrue(self.assess(pr(state=state, body="Fixes #17"))[0])
        self.assertTrue(self.assess(pr(body="Resolves sample/lib#17"))[0])
        self.assertFalse(self.assess(pr(body="Fixes other/lib#17"))[0])
        self.assertFalse(self.assess(pr(body="Fixes #170"))[0])

    def test_closed_unmerged_and_mixed_history(self):
        old = pr(state="CLOSED", title="Fix blank records in DecodeRows", paths=("csv/read.go",))
        self.assertFalse(self.assess(old, body="Previously submitted a PR #81")[0])
        hold, notes = self.assess(old, pr(82, title="Preserve blank records in DecodeRows"))
        self.assertTrue(hold)
        self.assertEqual(len(notes), 2)

    def test_partial_draft_and_dormant_work_is_held(self):
        for fields in (dict(body="Partial fix for #17"), dict(isDraft=True),
                       dict(updatedAt="2020-01-01T00:00:00Z")):
            hold, _ = self.assess(pr(paths=("csv/read.go",), **fields))
            self.assertTrue(hold)
        self.assertTrue(self.assess(pr(state="MERGED", body="Partially addresses #17"))[0])

    def test_competing_pr_without_timeline_and_reference_resolution(self):
        self.assertTrue(self.assess(recent=[pr(body="Closes #17")])[0])
        self.assertTrue(self.assess(body="See PR #999")[0])
        self.assertTrue(self.assess(body="I submitted a PR.")[0])
        self.assertFalse(self.assess(body="I have not submitted a PR.")[0])
        self.assertTrue(self.assess(pr(), assigned=True)[0])
        self.assertTrue(self.assess(pr(), incomplete_pr_history=True)[0])

    def test_older_symbol_search_checks_real_pr_state_and_paths(self):
        client = Mock()
        client.client.get.return_value = dict(total_count=1, incomplete_results=False, items=[
            dict(title="Preserve DecodeRows results", html_url=pr()["url"], state="closed")])
        client.repository.return_value = {"p81": pr(state="MERGED", paths=("csv/read.go",))}
        lead = leads.Lead(REPO, SHA, "bug", "CSV rows", "csv/read.go", 1, "DecodeRows", 17,
                          "Wrong output", "Check count")
        notes = competition.assess(REPO, client, [lead], {17:issue(17)}, [])
        self.assertIn("competing", lead.hold)
        self.assertEqual(notes[17][0]["state"], "MERGED")
        self.assertIn("repo:sample/lib", client.client.get.call_args.kwargs["q"])

    def test_incomplete_search_never_releases(self):
        client = Mock()
        client.client.get.return_value = dict(total_count=40, incomplete_results=False, items=[])
        lead = leads.Lead(REPO, SHA, "bug", "CSV rows", "csv/read.go", 1, "DecodeRows", 17,
                          "Wrong output", "Check count")
        competition.assess(REPO, client, [lead], {17:issue(17)}, [])
        self.assertIn("incomplete", lead.hold)

    def test_untrusted_reference_does_not_redirect_queries(self):
        self.assertTrue(self.assess(body="See https://github.com/other/tool/pull/81")[0])
        self.assertTrue(self.assess(pr(url="https://github.com/other/tool/pull/81"))[0])

    def test_maintainer_duplicate_outside_six_discussions(self):
        item = dict(issue(100), comments=[dict(body="Duplicate of #90", authorAssociation="MEMBER", url="u")])
        gh = github([item])
        rows, _ = opportunities.collect(REPO, gh, source_factory=tree({"easing.ts":"function easing() {}"}))
        self.assertIn("#90", rows[0]["hold"])
        item["comments"][0]["body"] = "Not a duplicate of #90"
        rows, _ = opportunities.collect(REPO, gh, source_factory=tree({"easing.ts":"function easing() {}"}))
        self.assertEqual(rows[0]["status"], "ELIGIBLE")

    def test_duplicate_cannot_evade_a_linked_fix(self):
        first = dict(issue(501), closing_prs=[pr()])
        rows, _ = opportunities.collect(REPO, github([first, issue(502)]),
                                       source_factory=tree({"easing.ts":"function easing() {}"}))
        self.assertTrue(all(r["status"]=="HELD" for r in rows))

    def test_no_duplicate_just_for_same_boilerplate(self):
        a = leads.Lead(REPO, SHA, "bug", "Bug report", number=1, evidence="Timezones parse incorrectly")
        b = leads.Lead(REPO, SHA, "bug", "Bug report", number=2, evidence="Cannot open the menu")
        self.assertFalse(opportunities.similar(a, b))

    def test_merged_symbol_edit_is_not_necessarily_the_same_operation(self):
        lead = leads.Lead(REPO, SHA, "performance", "preflight_response calls split near a loop",
                           "csv/read.go", 20, "preflight_response", evidence="for h in [h.lower() for h in headers]")
        old = pr(state="MERGED", paths=(lead.path,), title="CORS: preflight_response: cookie is not used here")
        self.assertEqual(competition.classify(REPO, lead, old, "search")[0], "context")
        for other in (dict(old, state="OPEN"), dict(old, title="Reduce allocations in preflight_response"),
                      dict(old, title="Avoid list comprehension in preflight_response")):
            self.assertNotEqual(competition.classify(REPO, lead, other, "search")[0], "context")
        self.assertNotEqual(competition.classify(REPO, lead, old, "timeline")[0], "context")
        before = lead.record()
        after = dict(before, competition=[dict(number=1, decision="context")])
        self.assertEqual(shortlist.fingerprint(before, "a"), shortlist.fingerprint(after, "a"))
        self.assertEqual(shortlist.card(before, 0), shortlist.card(after, 0))
        after["competition"][0]["decision"] = "historical"
        self.assertNotEqual(shortlist.fingerprint(before, "a"), shortlist.fingerprint(after, "a"))

    def test_duplicate_outside_the_detailed_discussion_sample(self):
        row = leads.Lead(REPO, SHA, "bug", "DecodeRows drops blank records", number=22)
        opportunities.hold_duplicates([row], [dict(number=4, title=row.title)])
        self.assertIn("#4", row.hold)
