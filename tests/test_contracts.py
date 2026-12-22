"""Offline discovery through the production automatic screening path."""
import unittest
from unittest.mock import patch

from discovery import contracts, opportunities, retrieval, shortlist
from engineering import offline
from orchestration import automatic
from tests.test_opportunities import REPO, github, tree


SOURCE = '''def allocate(count):
    """Allocate entries.
    count must be at most 10.
    """
    if count >= 10:
        raise ValueError(count)
    return list(range(count))

def allocate_page():
    return allocate(10)
'''
TEST = "from limits import allocate\n\ndef test_allocate():\n    assert allocate(9) == list(range(9))"


def collect(code=SOURCE, test=TEST, **files):
    rows, reason = opportunities.collect(REPO, github(), automatic=True,
                                         source_factory=tree({"limits.py": code, "test_limits.py": test, **files}))
    assert not reason, reason
    return [r for r in rows if r["symbol"] == "allocate"]


class ContractTests(unittest.TestCase):
    def test_new_lead_compares_pinned_sources_before_investigation(self):
        row, = collect()
        self.assertEqual(row["status"], "ELIGIBLE")
        card = automatic.screening_card(row, 0)
        self.assertEqual(card["match"]["contract"]["line"], 2)
        self.assertIn("at most 10", card["match"]["contract"]["text"])
        self.assertIn("count >= 10", card["excerpt"])
        self.assertIn("assert allocate(9)", card["match"]["example"]["text"])
        self.assertEqual(card["possible_caller"]["call"], "return allocate(10)")
        self.assertIn("accept count=10", card["check"])
        self.assertIn("count=9", card["check"])
        self.assertEqual(automatic.select([row], {"python"})[0]["priority"], 6)

    def test_consistent_unrelated_or_ambiguous(self):
        for code in (SOURCE.replace(">=", ">"), SOURCE.replace("count must", "size must"),
                     SOURCE.replace("raise ValueError(count)", "return [count]"),
                     SOURCE.replace("10.", "10.5.")):
            self.assertFalse(collect(code))
        self.assertFalse(collect(**{"other.py": SOURCE}))
        self.assertFalse(collect(test="def test_stuff():\n    pass"))

    def test_prefer_counterevidence_over_a_happy_path(self):
        test = TEST + "\n\ndef test_limit():\n    with pytest.raises(ValueError):\n        allocate(10)"
        row, = collect(test=test)
        sample = row["match"]["example"]
        self.assertEqual(sample["line"], row["match"]["test_line"])
        self.assertEqual(sample["text"], "with pytest.raises(ValueError):\nallocate(10)")

    def test_real_calls_only_and_preserve_line_numbers(self):
        for path in ("file.cpp", "file.java", "file.ts", "file.rs", "file.go"):
            lines = ['0xAA, // c bytes (skipped)', '/* bytes(1)', 'bytes(2) */',
                     'log("bytes(3)");', 'check(reader.bytes(4));']
            code = retrieval.test_code(path, lines)
            self.assertEqual([i for i, line in enumerate(code) if "bytes" in retrieval.CALL.findall(line)], [4])
        self.assertFalse(collect(test='"""allocate(1)"""\ntext = "allocate(2)"  # allocate(3)'))
        row, = collect(SOURCE.replace("return allocate(10)", 'return "allocate(10)"'))
        self.assertNotIn("possible_callers", row)

    def test_callback_argument_does_not_define_a_named_function(self):
        lines = ["export function describe(entry) {",
                 "  const line = entry.comments.find((comment) => comment.length > 0);",
                 "  return line || 'no description';", "}",
                 "const convert = async (n: number): Promise<number> => n",
                 "const adjust = item => item.length"]
        self.assertEqual([name for _, _, name in retrieval.definitions("file.ts", lines)],
                         ["describe", "convert", "adjust"])

    def test_documented_strict_minimum_and_fingerprint(self):
        code = SOURCE.replace("count must be at most 10.", "").replace(">= 10", "< 2")
        claim = "For \x60allocate\x60, count must be greater than 2."
        row, = collect(code, **{"README.md": claim})
        alt, = collect(code, **{"docs/public.rst": claim})
        self.assertIn("reject count=2", row["check"])
        self.assertNotEqual(shortlist.fingerprint(row, "m"), shortlist.fingerprint(alt, "m"))
        for path in ("../README.md", "vendor/docs/README.md", "docs/fixtures/api.md"):
            self.assertFalse(collect(code, **{path: claim}))
        self.assertFalse(collect(code, **{"README.md": claim.replace("allocate", "other")}))
        self.assertFalse(collect(code, **{"README.md": "To allocate (optional), count must be greater than 2."}))

    def test_offline_gate_still_applies(self):
        with patch.object(offline, "PYTHON_MODULES", {"pytest"}):
            row, = collect(test="import missing_dependency\n" + TEST)
        self.assertEqual(row["status"], "HELD")
        self.assertFalse(automatic.select([row], {"python"}))

    def test_empty_input_return_compared_with_expected_literal(self):
        code = SOURCE.replace("count must be at most 10.", "Returns None if count is empty.").replace(
            "count >= 10", "len(count) == 0").replace("raise ValueError(count)", "return -1")
        row, = collect(code)
        self.assertIn("None", row["match"]["prediction"])
        for other in (code.replace("-1", "None"), code.replace("if count", "if name"),
                      code.replace("is empty", "is not empty")):
            self.assertFalse(any("prediction" in r["match"] for r in collect(other)))

    def test_partial_error_hypothesis_needs_an_explicit_claim(self):
        code = ["func ReadItems() []Item {", " if err != nil {", "  return items", " }", "}"]
        for spec in ("Returns all items.", "Never fails on error."):
            self.assertIsNone(contracts.discrepancy(spec, code, 0, len(code)))
        self.assertEqual(contracts.discrepancy("Fails hard in case of any error.", code, 0, len(code))[0], 1)
        code[2] = "  return items, err"
        self.assertIsNone(contracts.discrepancy("Fails on error.", code, 0, len(code)))

    def test_native_block_and_line_docs(self):
        for path, doc, action in (("x.go", "//", "return nil, errCount"),
                                  ("x.rs", "///", "return Err(Invalid);"),
                                  ("x.cpp", "/*", "throw Invalid();"),
                                  ("x.java", "/**", "throw new Invalid();"),
                                  ("x.ts", "//", "throw new Error();")):
            lines = [doc + " count must be at least 1 " + ("*/" if "*" in doc else ""),
                     "allocate(count) {", "if (count <= 1) {", action, "}", "}"]
            claim = contracts.attached(path, lines, 1, len(lines))
            self.assertIn("accept count=1", contracts.discrepancy(claim["text"], lines, 1, len(lines))[1])

    def test_merge_default_signal_with_specific_manual_claim(self):
        code = 'def allocate(count=None):\n    """Returns the effective count."""\n    return count or 5'
        row, = collect(code, **{"README.md": "For \x60allocate\x60, setting count to 0 disables retries."})
        self.assertIn("count=0", row["check"])
        self.assertEqual(row["match"]["contract"]["path"], "README.md")
        self.assertFalse(collect(code)[0]["match"].get("prediction"))

    def test_logged_error_after_partial_progress(self):
        code = """func DecodeAll() []Record {
    if err := stream.Err(); err != nil {
        if len(records) == 0 {
            panic(err)
        }
        log.Printf("%v", err)
    }
    return records
}"""
        def check(body):
            lines = body.splitlines()
            return contracts.discrepancy("Fails on any error.", lines, 0, len(lines))
        self.assertIn("partial progress", check(code)[1])
        for action in ("panic(err)", "log.Fatal(err)", "return nil, err", "log.Print(other)"):
            self.assertIsNone(check(code.replace('log.Printf("%v", err)', action)))
        self.assertIsNone(check(code.replace("return records", "return records, err")))
        self.assertIsNone(check(code.replace("return records", "panic(stream.Err())")))
