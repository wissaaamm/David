"""Regression cases for automatic discovery, using only pinned in-memory fixtures."""
from unittest import TestCase
from unittest.mock import Mock

from discovery import competition, leads, opportunities, retrieval
from engineering import plan
from orchestration import investigation
from tests.test_competition import REPO, SHA, pr
from tests.test_contracts import SOURCE, TEST
from tests.test_opportunities import github, tree


class EvidenceTests(TestCase):
    def test_historical_trace_for_a_different_class_is_prior_work(self):
        report = leads.Lead(REPO, SHA, "bug", "JsonLoader ignores the encoding", "src/io.py",
                            10, "_read_file", 18, "JsonLoader fails on decoded data", "Check JSON",
                            match=dict(test="tests/test_io.py", confidence="high"))
        old = pr(state="MERGED", title="Unicode paths in loader tests", paths=("old/tests/test_io.py",),
                 body="self = <io.PyLoader object at 0xabc>\n    def _read_file(self):")
        def classify(item):
            return competition.classify(REPO, report, item, "search")[0]

        self.assertEqual(classify(old), "prior")
        self.assertEqual(classify(dict(old, body="Partial fix")), "partial")
        for change in (dict(state="OPEN"), dict(body="Refs #18"), dict(body="JsonLoader._read_file()"),
                       dict(isDraft=True),
                       dict(files=pr(paths=("src/io.py",))["files"]),
                       dict(files=pr(paths=("tests/test_io.py",))["files"]),
                       dict(files=dict(old["files"], pageInfo=dict(hasNextPage=True)))):
            self.assertEqual(classify(old | change), "review")
        self.assertEqual(classify(dict(old, body="Fixes #18")), "competing")

    def test_configured_test_discovery_and_engineering_agree(self):
        files = {"limits.py": SOURCE, "tests/testlimits.py": TEST,
                 "pyproject.toml": '[tool.pytest.ini_options]\npython_files = "test*.py"'}
        rows, _ = opportunities.collect(REPO, github(), automatic=True, source_factory=tree(files))
        row, = [r for r in rows if r["symbol"] == "allocate"]
        self.assertEqual(row["status"], "ELIGIBLE", row["hold"])
        self.assertEqual(row["match"]["test"], "tests/testlimits.py")
        generated = plan.generate(REPO, SHA, "python", dict.fromkeys(files, True),
                                  lambda p: files[p].encode(), dict(actual="limits.py"),
                                  expected_failure="assert 1 == 2")
        self.assertEqual(generated.targeted[-1], "tests/testlimits.py")
        self.assertEqual(generated.sources, ["limits.py"])

    def test_reference_retrieves_late_rule_without_examples_or_ambiguous_names(self):
        text = ['def permutations(items):', '    """Enumerate choices.'] + ['    >>> example()'] * 34
        text.extend(['    result', '', '    Elements are distinct by position.', '    """', '    return items'])
        files = {"lib/other.py": text}
        index = retrieval.Index(files, {}, {"lib/other.py": retrieval.definitions("lib/other.py", text)}, False)
        claim = "Equivalent to choice(list(permutations(items)))."
        item, = retrieval.contract_references(index, "lib/random.py", "sample", claim)
        self.assertIn("distinct by position", item["excerpt"])
        self.assertEqual(item["path"], "lib/other.py")
        index.by_name["permutations"].append(("lib/second.py", 0, 1))
        self.assertFalse(retrieval.contract_references(index, "lib/random.py", "sample", claim))

    def test_patterns_never_expand_source_scope_or_inject_options(self):
        for name, data in (("pytest.ini", "[pytest]\npython_files = test*.py ../*.py *.py --collect-only"),
                           ("pyproject.toml", '[tool.pytest.ini_options]\npython_files = ["test*.py"]')):
            patterns = plan.pytest_patterns({name: True}, lambda _: data.encode())
            self.assertEqual(patterns, ("test*.py",))
            files = dict.fromkeys(["src/testing.py", "tests/testlimits.py", "tests/conftest.py"], True)
            result = plan._select(dict(actual="src/testing.py tests/testlimits.py"), files, True, patterns)
            self.assertEqual(result[0], ["src/testing.py"])
            self.assertEqual(result[-1], ["tests/testlimits.py"])
            with self.assertRaises(ValueError):
                plan._select(dict(actual="src/testing.py"), files, True)
        self.assertFalse(plan.pytest_patterns({"pyproject.toml": True}, lambda _: b"[invalid"))

    def test_linked_contract_in_automatic_review(self):
        files = {"limits.py": SOURCE.replace("Allocate entries.", "Equivalent to reserve(count)."),
                 "test_limits.py": TEST,
                 "storage.py": 'def reserve(count):\n    """At most ten items."""\n    return [0] * count'}
        rows, _ = opportunities.collect(REPO, github(), automatic=True, source_factory=tree(files))
        row, = [r for r in rows if r["symbol"] == "allocate"]
        self.assertEqual(row["match"]["referenced_definitions"][0]["path"], "storage.py")

    def test_lookup_prefers_declaration_over_mentions(self):
        source = Mock(spec=retrieval.DiscoverySource)
        source.safe_path = retrieval.DiscoverySource.safe_path
        source.files = ["a.py", "b.py", "c.py", "z.py"]
        source.blobs.side_effect = lambda paths: [(p, b"see choose()" if p != "z.py" else
                                                   b"def choose(items):\n    return items[0]") for p in paths]
        results = investigation.lookup(source, dict(path="a.py"), dict(scope="source", query="choose", path=""))
        self.assertEqual(results[0]["path"], "z.py")
        self.assertLessEqual(len(results), 3)
