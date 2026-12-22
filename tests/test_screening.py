"""Decision boundaries from the repository-only automatic discovery workflow."""
from unittest import TestCase

from discovery import competition, leads, opportunities, retrieval, shortlist, signals
from orchestration import automatic
from tests.test_benchmark import lead
from tests.test_competition import pr
from tests.test_opportunities import REPO, SHA, github, issue, tree
from tests.test_retrieval import report, search


class ScreeningTests(TestCase):
    def test_screening_includes_multiline_arguments_and_assertions(self):
        path, test = "view.js", "test_view.js"
        lines = ["function hasChoices(values) {", "  if (values.length < 2) return false;", "}"]
        sample = ["const result = hasChoices([", "  'red', 'blue',", "]);",
                  "assert.equal(result, true);", "assert.equal(hasChoices(['red']), false);",
                  "test('unrelated', () => {", "  assert.ok(other());"]
        idx = retrieval.Index({path: lines}, {test: sample}, {path: retrieval.definitions(path, lines)}, False)
        item, = signals.boundaries(REPO, SHA, idx, set())
        self.assertIn("'red', 'blue'", item.evidence)
        self.assertIn("hasChoices(['red']), false", item.evidence)
        self.assertNotIn("unrelated", item.evidence)
        self.assertLess(len(item.evidence), 640)

    def test_evidence_centers_on_assertions_instead_of_import(self):
        path, test = "parser.py", "test_parser.py"
        lines = ["def split_name(parts):", "    if len(parts) < 2:", "        return None"]
        sample = ["from parser import split_name"] + [""] * 90 + ["assert split_name([]) is None"]
        idx = retrieval.Index({path: lines}, {test: sample}, {path: retrieval.definitions(path, lines)}, False)
        item, = signals.boundaries(REPO, SHA, idx, set())
        self.assertEqual(item.match.get("test_line"), 92)

    def test_import_path_is_not_a_diagnostic_literal(self):
        files = {"package.go": 'func packageName(pkg string) bool {\n return pkg == "go.example.org/codec/v3"\n}',
                 "number.go": "func resolve(value string) {}"}
        version = "Measured on go.example.org/codec/v3."
        self.assertIsNone(search(files, report(version)))
        match = search(files, report(version + " Check the signed range in \x60resolve\x60."))
        self.assertEqual(match.symbol, "resolve")
        self.assertEqual(match.reason, "Explicit symbol")

    def test_linked_fixes_do_not_crowd_out_the_only_available_report(self):
        reports = [dict(issue(i), title="Wrong rounding in easing",
                        body="Steps to reproduce: call easing(2). Actual: 0. Expected: 2.")
                   for i in range(1, 8)]
        gh = github(reports)
        for item in gh.repository.return_value["issues"]["nodes"][:6]:
            item["closedByPullRequestsReferences"] = dict(totalCount=1)
        opportunities.collect(REPO, gh, automatic=True, source_factory=tree({}))
        self.assertEqual(gh.issue.call_count, 6)
        self.assertEqual(gh.issue.call_args_list[0].args[1], 7)

    def test_plain_go_read_guard_takes_priority_over_generic_length_guard(self):
        path = "rows.go"
        lines = ["func LoadRows(buf []byte) int {", "if len(buf) == 0 { return 0 }",
                 "n, err := reader.Read(buf)", "if err != nil {", "return 0", "}", "return n", "}"]
        idx = retrieval.Index({path: lines}, {"rows_test.go": ["got := LoadRows(buf)"]},
                              {path: retrieval.definitions(path, lines)}, False)
        item, = signals.boundaries(REPO, SHA, idx, set())
        self.assertIn("EOF", item.check)
        self.assertEqual(item.line, 4)

    def test_go_program_in_test_data_is_not_a_direct_call(self):
        lines = ["var cases = []string{\x60", "print render(x)", "\x60}",
                 "/* example", "render(x)", "*/",
                 'got := Evaluate("render(x)") // render(x)', 'other := RenderText("render(x)")']
        idx = retrieval.Index({}, {"sample_test.go": lines}, {}, False)
        calls = signals.test_calls(idx)
        self.assertNotIn("render", calls)
        self.assertIn("Evaluate", calls)
        self.assertIn("RenderText", calls)

    def test_branch_includes_contract_and_fallback(self):
        lines = ["// LoadRows stops on every reader error.", "func LoadRows() []string {",
                 "    rows := []string{}", "    for scanner.Scan() {",
                 "        rows = append(rows, scanner.Text())", "    }",
                 "    if err := scanner.Err(); err != nil {", "        if len(rows) == 0 {",
                 "            report(err)", "            exit(1)", "        }", "",
                 "        warn(err)", "    }", "    return rows", "}", "func Other() {}"]
        path = "rows.go"
        idx = retrieval.Index({path: lines}, {"rows_test.go": ["got := LoadRows()"]},
                              {path: retrieval.definitions(path, lines)}, False)
        item, = signals.boundaries(REPO, SHA, idx, set())
        self.assertIn("every reader error", item.excerpt)
        self.assertIn("return rows", item.excerpt)
        self.assertNotIn("Other", item.excerpt)
        self.assertLessEqual(len(item.excerpt), 1200)

    def test_long_functions_keep_the_relevant_branch(self):
        lines = ["func Render() {"] + ["a" * 280] * 60 + ["if limit > len(s) {", "    return nil", "}"]
        sample = retrieval.excerpt(lines, 0, len(lines), 61)
        self.assertIn("if limit", sample)
        self.assertIn("return nil", sample)
        self.assertLessEqual(len(sample), 1200)

    def test_only_actionable_uncertainty_gets_a_second_look(self):
        check = dict(verdict="UNCERTAIN", uncertainty="Partial read behavior is unclear",
                     next_check="Inspect the error branch and test a read failure after a valid record")
        item = dict(lead(), match=dict(test="counter_test.py", direct_test=True), assessment=check,
                    excerpt="if len(rows) == 0: ...")
        priority = dict(item, key="other", assessment={"verdict": "INVESTIGATE"})
        self.assertEqual(automatic.ready([item, priority]), [priority, item])
        for change in (dict(assessment=dict(check, verdict="PASS_OVER")), dict(assessment={}),
                       dict(assessment=dict(check, next_check="")), dict(assessment=dict(check, uncertainty="")),
                       dict(hold="Possible overlap"), dict(status="HELD"), dict(missing=["source location"]),
                       dict(match={}), dict(excerpt=""), dict(match={"test": "t.py"})):
            self.assertEqual(automatic.ready([dict(item, **change)]), [])

    def test_prior_merged_edit_retained_as_evidence_for_source_checks(self):
        item = leads.Lead(REPO, SHA, "correctness", "ReadTotals · Check the length guard",
                          "total.go", 8, "ReadTotals", evidence="if len(rows) == 0", check="Check empty input",
                          match={"test": "total_test.go", "direct_test": True})
        old = pr(state="MERGED", paths=("total.go",), title="Rename parameters in ReadTotals")
        self.assertEqual(competition.classify(REPO, item, old, "search")[0], "prior")
        for other in (dict(old, state="OPEN"), dict(old, title=item.title),
                      dict(old, title="ReadTotals fixes empty input"),
                      dict(old, body="Partial fix for ReadTotals"),
                      dict(old, files={"nodes": [], "pageInfo": {"hasNextPage": True}})):
            self.assertNotIn(competition.classify(REPO, item, other, "search")[0], {"context", "prior"})
        self.assertNotEqual(competition.classify(REPO, item, old, "timeline")[0], "prior")
        note = dict(number=81, state="MERGED", decision="prior", title=old["title"])
        card = shortlist.card(dict(item.record(), competition=[note]), 0)
        self.assertEqual(card["prior_work"][0]["title"], old["title"])

    def test_test_method_declaration_is_not_a_call(self):
        path = "app.go"
        lines = ["func (s App) WithNames(names []string) {", "if len(names) == 0 {", "}", "}"]
        idx = retrieval.Index({path: lines}, {"app_test.go": ["func (m Mock) WithNames(n []string) {}"]},
                              {path: retrieval.definitions(path, lines)}, False)
        item, = signals.boundaries(REPO, SHA, idx, set())
        self.assertFalse(item.match["direct_test"])
