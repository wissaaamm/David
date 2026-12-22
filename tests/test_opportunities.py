"""Offline discovery checks use public scenarios with minimal synthetic code, never live calls."""

from contextlib import closing, redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import david
from discovery import leads, opportunities, shortlist
from discovery.find_repos import GitHubUnavailable

SHA = "a" * 40
REPO = "sample/lib"


def provider(model="small", tokens=30):
    client = Mock(model=model, usage=dict(input_tokens=tokens, output_tokens=1))

    def ask(prompt, context, schema):
        return dict(reviews=[dict(id=c["id"], verdict="INVESTIGATE", rationale="specific example",
                                  uncertainty="impact", next_check="compare output") for c in context["leads"]])
    client.ask.side_effect = ask
    return client


def row(i, independent=False):
    return leads.Lead(REPO, SHA, "todo" if independent else "feature", f"Add mode {i}", "language.go", 7,
                      f"mode{i}", 0 if independent else i, "Support new mode", "Check output").record()


def issue(number=24):
    return dict(number=number, title="Feature request for easing", body="The easing function should accept slopes.",
                updated_at="2026-01-01", state="OPEN", assigned=False, closing_prs=[], related_prs=[],
                incomplete_pr_history=False, older_context_omitted=False,
                comments=[dict(body="PRs welcome", authorAssociation="MEMBER", url="comment")])


def github(issues=()):
    client = Mock()
    client.contribution_guide.return_value = ""
    client.repository.return_value = dict(
        isPrivate=False, isDisabled=False, isArchived=False, hasIssuesEnabled=True,
        licenseInfo=dict(spdxId="MIT"),
        issues=dict(nodes=[dict(title=i["title"], body=i["body"], number=i["number"],
                                labels=dict(nodes=[], pageInfo=dict(hasNextPage=False)),
                                assignees=dict(totalCount=0)) for i in issues]),
        pullRequests=dict(nodes=[]))
    client.issue.side_effect = lambda repo, n: next(i for i in issues if i["number"] == n)
    client.client.get.return_value = dict(files=[], items=[], total_count=0, incomplete_results=False)
    return client


def tree(files):
    def factory(temp, repo):
        source = Mock(commit=SHA, files=files)
        source.excerpt.side_effect = lambda p, start, end: {"lines": files[p].splitlines()[start - 1:end]}
        return source
    return factory


class EvidenceTests(unittest.TestCase):
    def test_bug_with_repro_reaches_six_discussion_limit(self):
        report = dict(issue(99), title="Wrong rounding in easing after optimization",
                      body="Steps to reproduce: call easing(2). Actual: 0. Expected: 2.")
        gh = github([issue(i) for i in range(1, 8)] + [report])
        rows, _ = opportunities.collect(REPO, gh, source_factory=tree({"x.ts": "function easing(x) {"}))
        self.assertEqual(gh.issue.call_count, 6)
        self.assertEqual(gh.issue.call_args_list[0].args[1], 99)
        self.assertEqual(rows[0]["kind"], "bug")

    def test_markdown_expectation_is_a_result_not_a_heading(self):
        report = dict(issue(), body="Wrong easing result.\n**Expected behavior**\n\nReturn exactly 42.\n")
        lead = leads.issue_lead(REPO, SHA, "bug", report, {"x.ts": ["function easing(x) {"]}, [])
        self.assertIn("Return exactly 42", lead.check)

    def test_generic_and_embedded_names_are_not_source_evidence(self):
        report = dict(issue(), title="Reset loses a Nexus operation", body="The caller starts NexusOperationStarted.")
        windows = {"metadata.go": ["func (m *metadataImpl) Start() {", "func Reset() {"]}
        self.assertEqual(leads.locate(report, windows), ("", 0, ""))
        self.assertFalse(leads.declaration('if i == 0 && st.mode() == 0 && hasAt(s, 0, "#!") {'))
        self.assertFalse(leads.declaration("if atomic.CompareAndSwapInt32(&x, 0, 1) {"))

    def test_disambiguate_by_explicit_path_and_match_component(self):
        windows = {f"{p}/handler.go": ["func (h Handler) Reset() {"] for p in ("queue", "service")}
        report = dict(issue(), title="Reset fails", body="Calling Reset() should preserve results")
        self.assertFalse(leads.locate(report, windows)[0])
        report["body"] += " in service/handler.go"
        self.assertEqual(leads.locate(report, windows), ("service/handler.go", 1, "Reset"))
        self.assertFalse(leads.test_for("common/cluster/metadata.go", ["client/history/metadata_test.go"]))
        self.assertEqual(leads.test_for("common/cluster/metadata.go", [
            "client/history/metadata_test.go", "common/cluster/metadata_test.go"]),
            "common/cluster/metadata_test.go")

    def test_reworded_reports_share_one_slot_but_distinct_failures_survive(self):
        a = dict(issue(14032), title="Reset leaves an async Nexus operation pending when its completion callback arrived while the caller was closed",
                 body="The caller loses the workflow result after reset. The provider finishes a Nexus operation while the caller is closed. ResetNexus should preserve the result.")
        b = dict(issue(14033), title="Reset caller loses async Nexus result delivered while the caller is closed",
                 body="The provider finishes the Nexus operation while the workflow caller is closed. ResetNexus should receive the original result after reset.")
        c = dict(issue(14034), title="ResetNexus drops timezone in workflow history",
                 body="ResetNexus should retain timezone on the original timestamp")
        for seq in ([a, b, c], [c, b, a]):
            gh = github(seq)
            for item in gh.repository.return_value["issues"]["nodes"]:
                item["labels"]["nodes"] = [{"name": "bug"}]
            rows, _ = opportunities.collect(REPO, gh, source_factory=tree({
                "nexus.go": "func ResetNexus() {\n    restoreCallback()\n}"}))
            by_id = {r["number"]: r for r in rows}
            self.assertIn("#14032", by_id[14033]["hold"])
            self.assertEqual({r["number"] for r in rows if r["status"] == "ELIGIBLE"}, {14032, 14034})

    def test_discussion_mentions_existing_pr(self):
        item = dict(issue(), body="The easing function should accept slopes. I already submitted the PRs.")
        rows, _ = opportunities.collect(REPO, github([item]), source_factory=tree({"easing.ts":"function easing() {"}))
        self.assertIn("competing", rows[0]["hold"])
        self.assertEqual(rows[0]["status"], "HELD")

    def test_distinct_apis_with_similar_reports(self):
        body = "The provider finishes the Nexus operation while the workflow caller is closed."
        items = [leads.Lead(REPO, SHA, "bug", f"Async Nexus caller loses callback in \x60{api}\x60",
                            number=i, evidence=body) for i, api in enumerate(["Send", "Receive"], 1)]
        opportunities.hold_duplicates(items)
        self.assertFalse(any(item.hold for item in items))

    def test_oversize_repository_skipped_before_fetch(self):
        gh = github()
        gh.repository.return_value["diskUsage"] = 900000
        source = Mock()
        rows, reason = opportunities.collect(REPO, gh, source_factory=source)
        self.assertEqual(rows, [])
        self.assertIn("size", reason)
        source.assert_not_called()

    def test_perf_review_includes_how_result_is_used(self):
        lines = ["func FindMountType() {", "for _, s := range records[0] {",
                 'kv := strings.Split(s, "=")', "if len(kv) == 2 {", "return kv[1]", "}", "}"]
        lead, = leads.source_leads(REPO, SHA, {"mount.go":lines}, ["mount_test.go"])
        self.assertIn("return kv[1]", lead.excerpt)
        self.assertFalse(list(leads.source_leads(REPO, SHA, {"mount.go":[
            "func parse() {", "for _, x := range xs {", "consume(x)", "}", "strings.Split(s, sep)"]}, [])))

    def test_invariant_regexp_in_loop(self):
        rows = list(leads.source_leads(REPO, SHA, {"check.go":[
            "func valid() {", "for _, value := range values {",
            'ok, err := regexp.MatchString("^[a-z]+$", value)', "}"]}, ["check_test.go"]))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].kind, "performance")

    def test_go_multiline_result_and_closure_keep_enclosing_name(self):
        lines = ["func generateArgs() (args []string,", "cleanup func(), err error) {",
                 "cleanup = func() {}", "for k, v := range contexts {",
                 'args = append(args, fmt.Sprintf("%s=%s", k, v))', "}"]
        lead, = leads.source_leads(REPO, SHA, {"build.go": lines}, ["build_test.go"])
        self.assertEqual(lead.symbol, "generateArgs")
        self.assertFalse(leads.declaration("helper(x) {", "build.go"))
        self.assertFalse(leads.declaration("func() {", "build.go"))

    def test_todo_uses_surrounding_source_without_counting_author_as_detail(self):
        lines = ["func (c *Conn) do(_ context.Context) {", "// TODO(author): support context here",
                 "return c.connect()", "// TODO(author): support context", "}"]
        full, weak = leads.source_leads(REPO, SHA, {"conn.go": lines}, ["conn_test.go"])
        self.assertEqual(full.evidence, "support context here")
        self.assertIn("do(_ context.Context)", full.excerpt)
        self.assertIn("c.connect()", full.excerpt)
        self.assertFalse(weak.check)

    def test_replay_typesetting_and_hyperframe_patterns(self):
        # Small pre-fix patterns from go-text/typesetting #325 and hyperframe #185.
        # Do not use a later benchmark result to select either opportunity.
        files = {
            "language/language.go": 'func (l Language) SimpleInheritance() []Language {\n'
                                    'for len(tags) != 0 {\nout = append(out, Language(strings.Join(tags, "-")))',
            "language/language_test.go": "",
            "frame.py": 'def parse_padding_data(self, data):\n    return struct.unpack("!B", data[:1])[0]',
            "tests/test_frames.py": "",
        }
        for index in range(20):
            files[f"font/item{index}.go"] = ""
            files[f"font/item{index}_test.go"] = ""
        rows, _ = opportunities.collect(REPO, github(), source_factory=tree(files))
        self.assertEqual({r["symbol"] for r in rows if r["status"] == "ELIGIBLE"},
                         {"SimpleInheritance", "parse_padding_data"})

    def test_duplicate_pr_and_rechecked_lead(self):
        gh = github()
        gh.repository.return_value["pullRequests"]["nodes"] = [
            dict(title="Improve SimpleInheritance", url="https://github.com/sample/lib/pull/1")]
        files = {"x.go": "func SimpleInheritance() {\nfor more {\nstrings.Join(tags, sep)\n}"}
        held, _ = opportunities.collect(REPO, gh, source_factory=tree(files))
        self.assertEqual(held[0]["status"], "HELD")
        self.assertIn("competing", held[0]["hold"])
        before, _ = opportunities.collect(REPO, github(), source_factory=tree(files))
        self.assertEqual(before[0]["status"], "INCOMPLETE")
        files["x_test.go"] = ""
        after, _ = opportunities.collect(REPO, github(), source_factory=tree(files))
        self.assertEqual(before[0]["key"], after[0]["key"])
        self.assertEqual(after[0]["status"], "ELIGIBLE")

    def test_existing_bug_triage_and_label_filters(self):
        raw = dict(title="Wrong transform output", body="Expected behavior: return a distinct value",
                   labels=dict(nodes=[], pageInfo=dict(hasNextPage=False)), assignees=dict(totalCount=0))
        self.assertEqual(leads.issue_kind(raw), "bug")
        self.assertIsNone(leads.issue_kind(dict(raw, title="Security bug")))
        self.assertEqual(leads.issue_kind(dict(raw, title="Feature request for transform")), "feature")

    def test_seven_languages(self):
        examples = [
            ("Python", "x.py", "test_x.py", "def parse(xs):", "    for x in xs:", "        x.split()"),
            ("Go", "x.go", "x_test.go", "func parse(xs []string) {", "for _, x := range xs {", "strings.Join(xs, x)"),
            ("Java", "X.java", "XTest.java", "void parse() {", "for (String x : xs) {", "x.split(s);"),
            ("Rust", "x.rs", "tests/x.rs", "fn parse() {", "for x in xs {", "x.clone();"),
            ("C/C++", "x.cpp", "tests/x.cpp", "void parse() {", "while (more) {", "x.substr(0);"),
            ("JavaScript/TypeScript", "x.ts", "x.test.ts", "function parse(xs) {", "for (let x of xs) {",
             "x.split(s)"),
            ("PHP", "X.php", "XTest.php", "function parse($xs) {", "foreach ($xs as $x) {", "explode(',', $x);"),
        ]
        for language, path, test, decl, loop, cost in examples:
            with self.subTest(language=language):
                rows, _ = opportunities.collect(REPO, github(), source_factory=tree({
                    path: "\n".join([decl, loop, cost]), test: "checks"}))
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0]["language"], language)
                self.assertEqual(rows[0]["status"], "ELIGIBLE")
                self.assertEqual(rows[0]["automatic"], language != "PHP")

    def test_source_evidence_and_weak_marker(self):
        files = {"parser.py": "def decode(x):\n    # TODO optimize this\n    if x == 1 or x == 1: return x",
                 "test_parser.py": "", "vendor/parser.py": "# TODO duplicate",
                 "x.min.js": "// FIXME change", "ignored.py": "# TODO reject security vulnerabilities"}
        rows, _ = opportunities.collect(REPO, github(), source_factory=tree(files))
        self.assertEqual([r["status"] for r in rows], ["INCOMPLETE", "ELIGIBLE"])
        self.assertEqual(rows[1]["kind"], "correctness")
        self.assertIn("verification plan", rows[0]["missing"])

    def test_existing_feature_and_active_fix(self):
        # Scalar easing request and a second, already claimed enhancement.
        items = [issue(), dict(issue(214), related_prs=[dict(state="OPEN")])]
        rows, _ = opportunities.collect(REPO, github(items), source_factory=tree({
            "easing.ts": "function easing(x) {\n for (const part of xs) {\n part.split(x)"}))
        self.assertEqual([r["status"] for r in rows], ["ELIGIBLE", "HELD"])
        self.assertEqual(rows[0]["endorsement"], "comment")
        self.assertEqual(rows[0]["symbol"], "easing")
        self.assertIn("related", rows[1]["hold"])

    def test_holds_assignments_and_incomplete_history(self):
        for update in (dict(assigned=True), dict(incomplete_pr_history=True), dict(older_context_omitted=True),
                       dict(closing_prs=[dict(state="MERGED")])):
            lead = leads.issue_lead(REPO, SHA, "feature", dict(issue(), **update), {}, [])
            self.assertEqual(lead.record()["status"], "HELD")

    def test_policy_and_license_before_source(self):
        for guide, spdx in [("No AI submissions", "MIT"), ("", "NOASSERTION")]:
            gh = github()
            gh.contribution_guide.return_value = guide
            gh.repository.return_value["licenseInfo"]["spdxId"] = spdx
            factory = Mock()
            rows, reason = opportunities.collect(REPO, gh, source_factory=factory)
            self.assertFalse(rows)
            self.assertTrue(reason)
            factory.assert_not_called()

    def test_weak_location_or_missing_check(self):
        lead = leads.issue_lead(REPO, SHA, "feature", issue(), {"lib.py": ["def unrelated():"]}, [])
        self.assertIn("source location", lead.record()["missing"])
        lead = leads.issue_lead(REPO, SHA, "feature", dict(issue(), body="Please add slopes to easing."),
                                {"lib.py": ["def easing():"]}, [])
        self.assertIn("verification plan", lead.record()["missing"])

    def test_changed_file_priority_and_bound(self):
        files = {f"file{i}.py": "pass" for i in range(50)}
        paths, _ = leads.source_paths(tree(files)(None, REPO), [], {"file49.py"})
        self.assertEqual(paths[0], "file49.py")
        self.assertEqual(len(paths), leads.MAX_FILES)

    def test_repeated_work_outside_loop_is_not_selected(self):
        self.assertFalse(list(leads.source_leads(REPO, SHA, {
            "x.py": ["def parse(xs):", "    for x in xs:", "        pass", "    return xs.split()"]}, [])))


class ShortlistTests(unittest.TestCase):
    def test_correctness_precedes_speculation_even_in_reserved_slots(self):
        bug = dict(row(1), kind="bug", title="ResolveRows drops empty rows",
                   evidence="Steps to reproduce: call ResolveRows(). Actual: 0. Expected: 2.",
                   symbol="ResolveRows", score=49)
        rows = [dict(bug, key=str(n), number=n) for n in range(1, 12)]
        rows += [dict(row(20, True), kind="performance", score=99, evidence="for x in data … x.split()"),
                 dict(row(21, True), kind="performance", score=98, evidence="for _, s := range rows { … regexp.MatchString(pattern, s)"),
                 dict(row(22, True), kind="correctness", score=51, evidence="if x == 1 or x == 1:")]
        ranked = shortlist.rank(rows)
        self.assertTrue(all(r["kind"] in ("bug", "correctness") for r in ranked[:12]))
        self.assertEqual(ranked[12]["kind"], "performance")
        self.assertIn("regexp", ranked[12]["evidence"])
        self.assertNotIn("selection", ranked[-1])
        self.assertEqual(ranked[-1]["status"], "ELIGIBLE")
        self.assertEqual(ranked, shortlist.rank(rows[::-1]))

    def test_report_specificity_and_unmeasured_cost(self):
        vague = dict(row(1), kind="bug", title="Bug", evidence="This should be faster", score=100)
        specific = dict(row(2), kind="bug", title="parseRows returns wrong column",
                        symbol="parseRows", evidence="Actual: 3. Expected: 2.", score=65)
        expensive = dict(row(3), kind="performance", evidence="Benchmark: 340 ns/op vs 25 ns/op")
        generic = dict(row(4), kind="performance", evidence="It should be faster", score=100)
        ranked = shortlist.rank([vague, generic, expensive, specific])
        self.assertEqual(ranked[0]["number"], 2)
        self.assertTrue(any(r.get("selection") and r["number"] == 3 for r in ranked))
        self.assertFalse(any(r.get("selection") and r["number"] == 4 for r in ranked))

    def test_speculative_cost_alone_never_spends_a_call(self):
        client = provider()
        scan = self.save([dict(row(1, True), kind="performance", evidence="for dir in dirs … filepath.Join(dir, name)")])
        shortlist.review(self.db, scan, client)
        client.ask.assert_not_called()
        self.assertEqual(len(shortlist.preview(self.root)["leads"]), 1)

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.db = shortlist.open_store(self.root)
        self.addCleanup(self.db.close)

    def save(self, rows=None, limit=5000):
        if rows is None:
            rows = [row(i) for i in range(1, 13)]
        return shortlist.save_scan(self.db, rows, [], "small", limit)

    def test_reservation_and_backfill(self):
        for independent, reserved, backfill in [(3, 2, 0), (1, 1, 1), (0, 0, 2)]:
            rows = [row(i) for i in range(1, 14)] + [row(i, True) for i in range(independent)]
            selected = shortlist.rank(rows)[:10]
            self.assertEqual(len({r["key"] for r in selected}), 10)
            self.assertEqual(sum(r["selection"] == "Overall" for r in selected), 8)
            self.assertEqual(sum(r["selection"] == "Independent" for r in selected), reserved)
            self.assertEqual(sum(r["selection"] == "Backfill" for r in selected), backfill)

    def test_no_filler_and_no_weak_evidence_sent(self):
        rows = [row(1), dict(row(2), status="HELD"), dict(row(3), status="INCOMPLETE")]
        client = provider()
        shortlist.review(self.db, self.save(rows), client)
        self.assertEqual(len(client.ask.call_args.args[1]["leads"]), 1)

    def test_cross_repository_batches_preserve_scores_and_evidence(self):
        rows = [dict(row(i), repo=f"org/{i % 4}", score=95 if i <= 2 else 80,
                     evidence=f"complete evidence {i}") for i in range(1, 27)]
        rows += [dict(row(0), status="HELD", score=100)]
        ranked = shortlist.rank(rows)
        self.assertEqual(ranked, shortlist.rank(rows[::-1]))
        self.assertEqual([r["score"] for r in ranked[:2]], [95, 95])
        self.assertEqual(len({r["repo"] for r in ranked[2:6]}), 4)
        client = provider()
        scan = self.save(rows)
        shortlist.review(self.db, scan, client)
        batches = [c.args[1]["leads"] for c in client.ask.call_args_list]
        self.assertEqual([len(b) for b in batches], [10, 10])
        self.assertEqual([r["evidence"] for b in batches for r in b],
                         [r["evidence"] for r in ranked[:20]])
        info = shortlist.preview(self.root, scan)
        self.assertEqual(len(info["leads"]), 27)
        self.assertEqual(sum("assessment" in r for r in info["leads"]), 20)
        self.assertEqual([b["repositories"] for b in info["batch_usage"]], [4, 4])

    def test_byte_cap_packs_smaller_cards_and_preserves_overflow(self):
        rows = [dict(row(i), evidence="é" * size) for i, size in enumerate([4400, 4400, 200], 1)]
        client = provider()
        scan = self.save(rows)
        shortlist.review(self.db, scan, client)
        batches = [c.args[1]["leads"] for c in client.ask.call_args_list]
        self.assertEqual([[r["number"] for r in b] for b in batches], [[1, 3], [2]])
        self.assertEqual(sum(len(c["evidence"]) for b in batches for c in b), 9000)
        self.assertTrue(all(b["prompt_bytes"] <= 16000 for b in shortlist.preview(self.root)["batch_usage"]))

    def test_ten_repositories_one_call_and_two_reserved_positions_per_group(self):
        rows = [dict(row(i), repo=f"org/{i}") for i in range(1, 11)]
        client = provider()
        shortlist.review(self.db, self.save(rows), client)
        self.assertEqual(client.ask.call_count, 1)
        self.assertEqual(len(client.ask.call_args.args[1]["leads"]), 10)
        many = rows + [row(i) for i in range(11, 23)] + [row(i, True) for i in range(1, 5)]
        ranked = shortlist.rank(many)
        for group in (ranked[:10], ranked[10:20]):
            self.assertEqual(sum(r.get("selection") == "Independent" for r in group), 2)

    def test_discovery_only_role_and_usage(self):
        def invoke(command, *, cwd, input, **kwargs):
            self.assertIn("read-only", command)
            self.assertIn("--ignore-user-config", command)
            self.assertIn("--ephemeral", command)
            self.assertIn("shell_tool", command)
            self.assertIn("multi_agent", command)
            roles = [c.split("=", 1)[1] for c in command if c.startswith("model_instructions_file=")]
            if roles:
                self.assertEqual(len(roles), 1)
                role = Path(json.loads(roles[0]))
                self.assertEqual(role.parent, Path(cwd))
                self.assertEqual(role.read_text(encoding="utf-8"), shortlist.ROLE)
                self.assertNotIn("untrusted example", shortlist.ROLE)
                self.assertIn(b"untrusted example", input)
                self.assertIn(shortlist.UNTRUSTED_NOTICE.encode(), input)
                sizes.append(len(input))
            out = Path(command[command.index("--output-last-message")+1])
            out.write_text(json.dumps({"reviews": [dict(id="0", verdict="UNCERTAIN",
                rationale="reason", uncertainty="unknown", next_check="check")]}))
            usage = dict(input_tokens=200, output_tokens=50, cached_input_tokens=100,
                         reasoning_output_tokens=10)
            event = dict(type="turn.completed", usage=usage)
            return Mock(returncode=0, stdout=json.dumps(event).encode())

        sizes = []
        scan = self.save([dict(row(1), evidence="untrusted example")])
        with patch("evaluate.inspection.subprocess.run", side_effect=invoke):
            client = opportunities.Codex("codex", None, "small", effort="low", review_role=shortlist.ROLE)
            shortlist.review(self.db, scan, client)
            opportunities.Codex("codex", None, "small").ask("other", {}, shortlist.SCHEMA)
        info = shortlist.preview(self.root, scan)
        self.assertEqual(len(sizes), 1)
        self.assertEqual(info["tokens"], 250)
        self.assertEqual(info["batch_usage"], [dict(leads=1, repositories=1, prompt_bytes=sizes[0], input_tokens=200,
                         cached_input_tokens=100, output_tokens=50, reasoning_output_tokens=10)])

    def test_history_without_breakdown_remains_readable(self):
        scan = self.save([row(1)])
        self.db.execute("INSERT INTO batches VALUES (?,1,123,'complete')", (scan,))
        self.db.execute("DROP TABLE IF EXISTS batch_details")
        self.db.commit()
        info = shortlist.preview(self.root, scan)
        self.assertEqual(info["tokens"], 123)
        self.assertEqual(info["batch_usage"], [None])

    def test_budget_and_unchanged_scans(self):
        client = provider()
        first = self.save()
        shortlist.review(self.db, first, client)
        shortlist.review(self.db, first, client)
        self.assertEqual(client.ask.call_count, 2)
        repeated = self.save()
        shortlist.review(self.db, repeated, client)
        second = shortlist.preview(self.root, repeated)
        self.assertEqual(second["calls"], 0)
        self.assertIsNone(second["tokens_per_investigate"])
        self.assertEqual(sum(bool(r.get("cached")) for r in second["leads"]), 12)
        self.assertEqual(shortlist.preview(self.root, first)["tokens_per_investigate"], 5)
        self.assertEqual(sum("assessment" in r for r in second["leads"]), 12)
        changed = self.save([dict(row(1), evidence="new finding")])
        shortlist.review(self.db, changed, client)
        self.assertEqual(client.ask.call_count, 3)
        self.assertEqual(shortlist.preview(self.root, first)["tokens"], 62)

    def test_interrupted_or_missing_usage(self):
        for failure in (None, OSError("offline")):
            client = provider()
            client.usage = None
            if failure:
                client.ask.side_effect = failure
            scan = self.save()
            shortlist.review(self.db, scan, client)
            shortlist.review(self.db, scan, client)
            self.assertTrue(shortlist.preview(self.root)["uncertain"])
            self.assertEqual(client.ask.call_count, 1)

    def test_partial_review_and_resume(self):
        client = provider()
        client.ask.side_effect = [dict(reviews=[])]
        scan = self.save()
        shortlist.review(self.db, scan, client)
        self.assertEqual(shortlist.preview(self.root)["batch_states"], ["partial"])
        with closing(shortlist.open_store(self.root)) as resumed:
            shortlist.review(resumed, scan, provider())
        self.assertEqual(shortlist.preview(self.root)["calls"], 2)

    def test_pending_reservation_survives_restart(self):
        scan = self.save()
        client = provider()
        client.ask.side_effect = KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            shortlist.review(self.db, scan, client)
        with closing(shortlist.open_store(self.root)) as resumed:
            shortlist.review(resumed, scan, client)
        self.assertEqual(client.ask.call_count, 1)

    def test_untrusted_result_cannot_select_other_leads(self):
        scan = self.save()
        client = provider()
        client.ask.side_effect = [dict(reviews=[dict(id="other", verdict="INVESTIGATE", rationale="",
                                                    uncertainty="", next_check="")])]
        shortlist.review(self.db, scan, client)
        info = shortlist.preview(self.root)
        self.assertEqual(info["batch_states"], ["failed"])
        self.assertFalse(any("assessment" in r for r in info["leads"]))

    def test_cli_scan_and_repeat(self):
        (self.root / "repos.md").write_text("https://github.com/sample/lib\n")
        gh = github([issue()])
        client = provider()
        factory = tree({"easing.ts": "function easing(x) {"})
        collect = opportunities.collect
        def collect_fixture(repo, api, **kwargs):
            return collect(repo, api, source_factory=factory, **kwargs)
        with patch.object(opportunities, "github_client"), patch.object(opportunities, "GitHubEvidence", return_value=gh), \
                patch.object(opportunities.shutil, "which", return_value="codex"), \
                patch.object(opportunities, "Codex", return_value=client) as codex, \
                patch.object(opportunities, "collect", collect_fixture):
            for count in [1, 0]:
                out = StringIO()
                with redirect_stdout(out):
                    status = david.main(["opportunities", "--scan", "1", "--model", "small", "--json"],
                                        root=self.root)
                self.assertEqual(status, 0)
                result = json.loads(out.getvalue())
                self.assertEqual(result["calls"], count)
                self.assertEqual(result["leads"][0]["assessment"]["verdict"], "INVESTIGATE")
        self.assertEqual(client.ask.call_count, 1)
        self.assertEqual(codex.call_args.kwargs["review_role"], shortlist.ROLE)

    def test_token_threshold_is_between_calls(self):
        scan = self.save(limit=10)
        shortlist.review(self.db, scan, provider())
        self.assertEqual(shortlist.preview(self.root)["calls"], 1)

    def test_rotation_and_unmodified_queue(self):
        queue = self.root / "repos.md"
        content = "https://github.com/org/one | contributors_checked=yes | processed=yes\nhttps://github.com/org/two\n"
        queue.write_text(content)
        collect = Mock(return_value=([], ""))
        for _ in range(2):
            opportunities.scan_repos(self.root, self.db, None, 1, None, 200, collect_repo=collect)
        self.assertEqual([c.args[0] for c in collect.call_args_list], ["org/one", "org/two"])
        self.assertEqual(queue.read_text(), content)
        self.assertFalse((self.root / "workspace/evaluation").exists())

    def test_fifty_repos_pool_before_review_and_keep_stats_off_stdout(self):
        (self.root / "repos.md").write_text("".join(f"https://github.com/org/repo{i}\n" for i in range(50)))
        def collect(repo, api):
            i = int(repo.split("repo")[-1])
            if i % 5 != 4:
                return [], ""
            return [dict(row(i), repo=repo)], ""
        log, data = StringIO(), StringIO()
        client = provider()
        with redirect_stderr(log), redirect_stdout(data):
            scan = opportunities.scan_repos(self.root, self.db, None, 50, "small", 20000,
                                            collect_repo=collect, progress=True)
            shortlist.review(self.db, scan, client)
        self.assertIn("50/50 repositories, 10 leads", log.getvalue())
        self.assertFalse(data.getvalue())
        self.assertEqual(client.ask.call_count, 1)
        self.assertEqual(shortlist.preview(self.root)["batch_usage"][0]["repositories"], 10)

    def test_partial_discovery_and_global_limit(self):
        (self.root / "repos.md").write_text("https://github.com/org/one\nhttps://github.com/org/two\n")
        for error, expected in [(OSError(), 2), (GitHubUnavailable(), 1), (OSError("API rate limit exceeded"), 1)]:
            collect = Mock(side_effect=[error, ([row(1)], "")])
            scan = opportunities.scan_repos(self.root, self.db, None, 2, None, 20, collect_repo=collect)
            self.assertEqual(collect.call_count, expected)
            self.assertTrue(shortlist.snapshot(self.db, scan)["warnings"])

    def test_input_cap_and_frozen_history(self):
        oversized = dict(row(1), evidence="a" * 20000)
        scan = self.save([oversized, row(2)])
        later = self.save([row(2)])
        client = provider()
        shortlist.review(self.db, later, client)
        self.assertNotIn("assessment", shortlist.preview(self.root, scan)["leads"][1])
        shortlist.review(self.db, scan, client)
        self.assertEqual(client.ask.call_count, 1)
        self.assertTrue(shortlist.preview(self.root, scan)["leads"][1]["cached"])

    def test_source_leads_also_compete_for_overall_slots(self):
        rows = [dict(row(i, True), score=100) for i in range(5)] + [row(i) for i in range(1, 12)]
        selected = shortlist.rank(rows)[:10]
        self.assertEqual(sum(not r["number"] for r in selected), 5)
        self.assertEqual(sum(r["selection"] == "Backfill" for r in selected), 2)
        self.assertEqual(selected, shortlist.rank(list(reversed(rows)))[:10])

    def test_cli_preview_never_calls_github(self):
        self.save()
        out = StringIO()
        with patch.object(opportunities, "github_client") as gh, redirect_stdout(out):
            self.assertEqual(david.main(["opportunities", "--json"], root=self.root), 0)
            gh.assert_not_called()
        self.assertEqual(len(json.loads(out.getvalue())["leads"]), 12)


class PinnedSourceTests(unittest.TestCase):
    def test_source_location_and_symbol_come_from_the_pinned_tree(self):
        source = Mock(commit=SHA, files={"parse.go": "id"})
        source.blobs.return_value = [("parse.go", b"func Parse() {\nreturn\n}")]
        hint = dict(repo=REPO, commit=SHA, path="parse.go", line=2, title="Parser returns too early",
                    evidence="Valid item skipped", check="Check the last item")
        result = opportunities.source_finding(source, hint)
        self.assertEqual(result.symbol, "Parse")
        self.assertIn("return", result.excerpt)
        for change in (dict(commit="f"*40), dict(status="ELIGIBLE"), dict(line=4), dict(path="other.go")):
            with self.assertRaises(ValueError):
                opportunities.source_finding(source, dict(hint, **change))
