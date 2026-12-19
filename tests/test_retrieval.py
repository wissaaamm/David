"""Offline retrieval checks. Source is always treated as data."""

from pathlib import Path
from contextlib import closing
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from discovery import opportunities, retrieval, shortlist
from tests.test_opportunities import github, issue, tree, REPO


def report(text, title="Incorrect invoice totals"):
    return dict(issue(), title=title, body=text + "\nExpected: total should include tax.")


def search(files, item, cache=None):
    source = tree(files)(None, REPO)
    return retrieval.build(source, REPO, [("bug", item)], set(), cache)[0].match(item)


class RetrievalTests(unittest.TestCase):
    def test_same_repos_rechecks_and_never_changes_queue(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            text = "https://github.com/org/a\nhttps://github.com/org/b\n"
            (root/"repos.md").write_text(text)
            with closing(shortlist.open_store(root)) as db:
                first = shortlist.save_scan(db, [], [], None, 10, ["org/b", "org/a"])
                visits = []
                def collect(repo, github):
                    visits.append(repo)
                    return [], ""
                second = opportunities.scan_repos(root, db, None, 2, None, 10,
                                                  collect_repo=collect, same_as=first)
                self.assertNotEqual(first, second)
                self.assertEqual(visits, ["org/b","org/a"])
                self.assertEqual((root/"repos.md").read_text(), text)
                with self.assertRaises(ValueError):
                    opportunities.scan_repos(root, db, None, 1, None, 10, collect_repo=collect, same_as=first)

    def test_batch_reads_only_known_small_blobs(self):
        source = retrieval.DiscoverySource.__new__(retrieval.DiscoverySource)
        a, b = "a"*40, "b"*40
        source.files = {"small.go": a, "large.go": b}
        headers = f"{a} blob 4\n{b} blob 600001\n".encode()
        with patch.object(source, "batch", side_effect=[headers, f"{a} blob 4\na\nb\n\n".encode()]) as batch:
            self.assertEqual(list(source.blobs(list(source.files))), [("small.go", b"a\nb\n")])
            self.assertEqual(batch.call_args.args[1], [a])

    def test_symbol_beyond_sample_with_caller_callee_and_related_test(self):
        files = {f"a{i}.go": "func parse() {}" for i in range(20)}
        files["z/store.go"] = "\n"*600 + (
            "func ReadTotals() int {\n return IncludeTax()\n}\n"
            "func IncludeTax() int {\n return 42\n}\n"
            "func Generate() int {\n return ReadTotals()\n}\n")
        files["z/e2e_test.go"] = "func TestTotals() { ReadTotals() }"
        files["other/store_test.go"] = "func TestOther() { ReadTotals() }"
        item = report("ReadTotals() returns 0 instead of 42.")
        hit = search(files, item)
        self.assertEqual((hit.path, hit.line, hit.symbol), ("z/store.go", 601, "ReadTotals"))
        self.assertIn("return IncludeTax()", hit.excerpt)
        self.assertNotIn("func Generate", hit.excerpt)
        self.assertEqual(hit.test, "z/e2e_test.go")
        self.assertIn("Generate", str(hit.callers))
        self.assertIn("IncludeTax", str(hit.callees))
        gh = github([item])
        gh.repository.return_value["issues"]["nodes"][0]["labels"]["nodes"] = [{"name":"bug"}]
        rows, _ = opportunities.collect(REPO, gh, source_factory=tree(files))
        row = next(r for r in rows if r["number"])
        self.assertEqual(row["status"], "ELIGIBLE")
        self.assertIn("e2e_test.go", row["check"])
        self.assertIn("match", shortlist.card(row, 0))

    def test_stack_frame_selects_containing_function_and_focus(self):
        files = {"pkg/calc.py": "def work():\n"+"    pass\n"*580+
                 "    return 17\n\ndef other():\n    pass\n"}
        for frame in ('File "/work/pkg/calc.py", line 582, in work', "pkg/calc.py:582:3",
                      "https://github.com/org/app/blob/main/pkg/calc.py#L582"):
            with self.subTest(frame=frame):
                hit = search(files, report(frame))
                self.assertEqual(hit.symbol, "work")
                self.assertEqual(hit.confidence, "high")
                self.assertIn("return 17", hit.excerpt)
                self.assertNotIn("def other", hit.excerpt)
        self.assertIsNone(search(files, report("pkg/calc.py:8000")))

    def test_distinct_error_and_equal_matches(self):
        content = 'func compute() error {\n return errors.New("missing invoice currency")\n}'
        item = report('Error: missing invoice currency')
        hit = search({"a.go": content}, item)
        self.assertEqual(hit.symbol, "compute")
        self.assertIsNone(search({"a.go": content, "b.go": content}, item))
        self.assertIsNone(search({"a.go": 'func compute() { panic("error") }'}, report("error")))

    def test_ambiguous_generic_names_and_untrusted_paths_are_not_matches(self):
        item = report("Start() is incorrect")
        self.assertIsNone(search({"a.go": "func Start() {}"}, item))
        files = {name: "func UniqueEval() {}" for name in
                 ("../other.go", "vendor/pkg/calc.go", "calc_test.go", "auto.pb.go")}
        files["gen.go"] = "// Code generated by xyz. DO NOT EDIT.\nfunc UniqueEval() {}"
        self.assertIsNone(search(files, report("UniqueEval() is incorrect")))
        self.assertIsNone(search({"a.go":"func UniqueEval() {}","b.go":"func UniqueEval() {}"},
                                 report("UniqueEval() is incorrect")))

    def test_cache_is_pinned_and_corrupt_cache_is_rebuilt(self):
        with TemporaryDirectory() as tmp:
            cache = Path(tmp)
            item = report("Recalculate() returns 0")
            source = tree({"math.go": "func Recalculate() {}"})(None, REPO)
            def build():
                return retrieval.build(source, REPO, [("bug", item)], set(), cache)[0]
            self.assertFalse(build().cached)
            self.assertTrue(build().cached)
            next(cache.glob("*.json")).write_text("{")
            self.assertFalse(build().cached)
            source.commit = "b"*40
            self.assertFalse(build().cached)

    def test_multilingual_declarations_and_trace(self):
        examples = {"a.cpp":"int ComputeTax(int x) {", "a.ts":"export function ComputeTax(x) {",
                    "a.java":"public int ComputeTax(int x) {", "a.rs":"pub fn ComputeTax(x: i32) {",
                    "a.php":"public function ComputeTax($x) {", "a.go":"func ComputeTax() {",
                    "a.py":"def ComputeTax(x):"}
        for path, decl in examples.items():
            with self.subTest(path=path):
                hit = search({path:"\n"*500+decl+"\n    return 0;\n"}, report("ComputeTax() returned 0"))
                self.assertEqual((hit.symbol, hit.line), ("ComputeTax",501))
