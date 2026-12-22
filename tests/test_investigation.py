"""Regression tests for automatic evidence gathering. No live provider or network."""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from discovery import retrieval, test_signals
from orchestration import automatic, benchmark, investigation
from orchestration.state import Journal, state
from tests.test_benchmark import lead, options


class TestSignals(TestCase):
    def test_negative_case_in_another_argument_does_not_implicate_setup_calls(self):
        def sample(origin):
            return self.gaps("view.cpp", "test_view.cpp", "TEST(View, NegativeOrigin) {",
                             ["view.setScale(2);", f"view.setBounds({origin}, 0);", "EXPECT_TRUE(view.visible());"],
                             "void setScale(double scale) {")
        self.assertFalse(sample("-960"))
        self.assertFalse(self.gaps("drag.js", "test_drag.js", 'test("negative coordinates", () => {',
                                   ["location({ x: -1000 });", 'assert.equal(duration(600, "fast"), 80);'],
                                   "function duration(distance, speed) {"))
        self.assertTrue(self.gaps("math.py", "test_math.py", "def test_negative():",
                                  ["assert adjust(2) == 3"], "def adjust(x):"))

    def gaps(self, path, test, title, body, declaration, extra=None):
        files = {path: [declaration], **(extra or {})}
        idx = retrieval.Index(files, {test: [title, *body]},
                              {p: retrieval.definitions(p, lines) for p, lines in files.items()}, False)
        return list(test_signals.gaps("org/project", "a"*40, idx, set()))

    def test_literal_examples_in_each_runtime(self):
        for src, test, title, declaration, assertion in (
            ("x.py", "test_x.py", "def test_negative():", "def Adjust(n):", "assert Adjust(1) == 1"),
            ("x.go", "x_test.go", "func TestNegative(t *testing.T) {", "func Adjust(n int) int {",
             "if Adjust(1) != 1 { t.Fatal(1) }"),
            ("x.ts", "x.test.ts", "test('negative', () => {", "export function Adjust(n: number) {",
             "assert.equal(Adjust(1), 1)"),
            ("x.rs", "tests/x.rs", "fn negative() {", "pub fn Adjust(n: i32) -> i32 {",
             "assert_eq!(Adjust(1), 1);"),
            ("x.cpp", "test_x.cpp", "TEST(Adjust, Negative) {", "int Adjust(int n) {",
             "EXPECT_EQ(Adjust(1), 1);"),
            ("X.java", "XTest.java", "public void negative() {", "public int Adjust(int n) {",
             "assert Adjust(1) == 1;"),
        ):
            with self.subTest(path=src):
                item, = self.gaps(src, test, title, [assertion], declaration)
                self.assertEqual(item.match["test_gap"], "negative")
                self.assertEqual(item.path, src)
                self.assertFalse(self.gaps(src, test, title, [assertion.replace("(1)", "(-1)")], declaration))

    def test_bare_go_call_is_not_a_method_and_missing_case_is_only_a_lead(self):
        def sample(arg, name="DecodeObject"):
            return self.gaps("parser.go", "audit_test.go", "func TestMalformedTrailingComma(t *testing.T) {",
                             ["// Example: {x,}", f"err := {name}([]byte(\x60{arg}\x60))", "t.Fatal(err)"],
                             "func DecodeObject(data []byte) error {",
                             {"config.go": ["func (c Config) DecodeObject(data []byte) error {"]})
        item, = sample('{"x":1}')
        self.assertEqual(item.path, "parser.go")
        self.assertEqual(item.match["test_line"], 1)
        self.assertFalse(sample('{"x":1,}'))
        self.assertFalse(sample('{"x":1}', "c.DecodeObject"))

    def test_suite_name_setup_and_output_are_not_input_claims(self):
        for title in ("TEST(unicode_test, legacy_locale) {", "void test('make empty directory', () => {",
                      "def test_empty_document_returns_none(self):", "def test_returns_empty(self):",
                      "def test_formatting(self, empty_database):"):
            with self.subTest(title=title):
                self.assertFalse(list(test_signals.examples([title, "assert decode('x')"])))

    def test_avoid_ambiguous_calls_and_false_positives(self):
        def sample(body, extra=None):
            return self.gaps("x.py", "test_x.py", "def test_empty():", body, "def decode(x):", extra)
        self.assertFalse(sample(["decode('x')"]))
        self.assertFalse(sample(["assert decode(value)"]))
        self.assertFalse(sample(["assert decode('x')", "assert decode('')"]))
        self.assertFalse(sample(["assert decode('x', '')"]))
        self.assertFalse(sample(["assert decode('x')"], {"other.py": ["def decode(x):"]}))
        self.assertFalse(sample(["# assert decode('x')", "assert True"]))


def answer(decision, query="increment"):
    return dict(decision=decision, reason="check", question="What is promised?", scope="docs", query=query,
                path="", actual="1", expected="2", root_cause="off by one", regression_test="compare 0 and 1")


class InvestigationTests(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.db = self.enterContext(state(Path(temp.name) / "state.db"))
        self.log = Journal(self.db, options())
        self.log.args.max_tokens = 200_000
        self.log.claim("org/sample", 1, "a"*40)
        self.row = lead()
        self.source = Mock(spec=retrieval.DiscoverySource)
        self.source.safe_path = retrieval.DiscoverySource.safe_path
        self.source.files = ["README.md", "../unsafe.md", "vendor/readme.md", "source.py", "test_source.py"]
        self.source.blobs.side_effect = lambda paths: [(p, b"increment(1) returns two") for p in paths]

    def assess(self, *responses):
        self.ask = Mock(side_effect=responses)
        self.context = {}
        result = investigation.assess(self.source, self.row, self.context, self.log, self.ask)
        return result["decision"]

    def test_two_reads_at_most_and_no_repeated_requests(self):
        self.assertEqual(self.assess(answer("READ"), answer("READ", "limit"), answer("READ", "new")), "DEFER")
        self.assertEqual(self.ask.call_count, 3)
        self.assertEqual(self.source.blobs.call_count, 2)
        self.assertEqual(self.assess(answer("READ"), answer("READ")), "DEFER")
        self.assertEqual(self.ask.call_count, 2)
        self.assertEqual(self.assess(answer("PASS")), "PASS")
        self.assertEqual(self.ask.call_count, 1)

    def test_specific_evidence_before_probe_and_no_arbitrary_path(self):
        self.assertEqual(self.assess(answer("READ"), answer("PROBE")), "PROBE")
        self.source.blobs.assert_called_once_with(["README.md"])
        self.assertIn("returns two", self.context["checks"][0]["excerpts"][0]["excerpt"])
        for path in ("../unsafe.md", "vendor/readme.md", "not-there.md"):
            self.assertFalse(investigation.lookup(self.source, self.row, dict(answer("READ"), path=path)))
        self.assertFalse(investigation.lookup(self.source, self.row, answer("READ", ".*")))

    def test_test_gap_requires_an_available_control_slot(self):
        self.row["match"] = {"test_gap": "empty"}
        self.assertEqual(self.assess(answer("READY")), "PROBE")
        self.assertEqual(self.assess(answer("READ"), answer("READ", "limits"), answer("READY")), "DEFER")

    def test_last_read_can_end_in_a_complete_controlled_regression(self):
        reads = [answer("READ"), answer("READ", "limits")]
        self.assertEqual(self.assess(*reads, answer("PROBE")), "PROBE")
        self.assertEqual(self.ask.call_count, 3)
        self.assertEqual(self.source.blobs.call_count, 2)
        self.assertEqual(len(self.context["checks"]), 2)
        for field in ("root_cause", "actual", "expected", "regression_test"):
            self.assertEqual(self.assess(*reads, dict(answer("PROBE"), **{field: " "})), "DEFER")
        self.assertEqual(self.assess(*reads, dict(answer("PROBE"), actual="2")), "DEFER")
        self.log.calls = 9
        self.assertEqual(self.assess(*reads, answer("PROBE")), "DEFER")

    def test_keep_review_and_engineering_budget(self):
        self.log.calls = 9
        self.assertEqual(self.assess(), "DEFER")
        self.ask.assert_not_called()
        self.log.calls, self.log.tokens = 0, 160_000
        self.assertEqual(self.assess(), "DEFER")
        self.ask.assert_not_called()

    def test_checkpointed_decisions_reuse_usage_and_enforce_lead_limit(self):
        def run():
            def ask(phase, step, prompt, data, schema):
                return benchmark.ask(self.log, "test", phase, step, prompt, data, schema)
            return investigation.assess(self.source, self.row, {}, self.log, ask)["decision"]
        with patch.object(benchmark, "Codex") as client:
            client.return_value.ask.side_effect = [answer("READ"), answer("READ", "limits")]
            client.return_value.usage = dict(input_tokens=19_000, output_tokens=1_000)
            for _ in range(2):
                self.assertEqual(run(), "DEFER")
                self.assertEqual(self.log.tokens, 40_000)
                self.assertEqual(self.log.calls, 2)
            self.assertEqual(client.return_value.ask.call_count, 2)

    def test_defer_survives_dashboard_handoff(self):
        with patch.object(benchmark, "run_job") as run:
            run.side_effect = lambda *a, **kw: a[-1].update(status="DEFER", reason="unclear contract")
            automatic.investigate(Path.cwd(), Mock(), self.log, self.row, "test")
        row = self.db.execute("SELECT status,detail FROM jobs WHERE issue=?", (automatic.reference(self.row),)).fetchone()
        self.assertEqual(tuple(row), ("DEFERRED", "unclear contract"))
