"""Pinned repositories and model responses for the automatic fallback path."""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from discovery import opportunities, retrieval
from orchestration import automatic
from orchestration.state import state, Journal
from tests.test_benchmark import options
from tests.test_opportunities import REPO, github, issue, tree


CODE = '''def encode(value):
    """Encode using uppercase hexadecimal."""
    if value < 16:
        return format(value, "x")
    return format(value, "X")
'''
TEST = 'def test_encode():\n    assert encode(32) == "20"\n'


def collect(files, issues=()):
    api = github(issues)
    for item in api.repository.return_value["issues"]["nodes"]:
        item["labels"]["nodes"] = [dict(name="bug")]
    rows, reason = opportunities.collect(REPO, api, automatic=True, explore=True,
                                         source_factory=tree(files))
    assert not reason
    return rows


def modules(count):
    files = {}
    for n in range(count):
        files[f"part{n}.py"] = CODE.replace("encode", f"encode{n}")
        files[f"test_part{n}.py"] = TEST.replace("encode", f"encode{n}")
    return files


def proposal():
    return dict(id="0", title="Lowercase hexadecimal below sixteen", requirement="uppercase hexadecimal",
                implementation='return format(value, "x")', control="encode0(32)", counterexample="encode0(12)",
                actual="c", expected="C")


class ExplorationTests(TestCase):
    def test_real_receiver_instead_of_a_shared_method_name(self):
        files = {"queue.py": "class Queue:\n" + "\n".join("    " + s for s in CODE.splitlines()),
                 "test_other.py": 'def test_values():\n    q = Other()\n    assert q.encode(32) == "20"'}
        self.assertFalse(collect(files))
        files["test_queue.py"] = files["test_other.py"].replace("Other()", "Queue()")
        row, = collect(files)
        self.assertEqual(row["match"]["test"], "test_queue.py")

    def test_next_line_braces_preserve_function_boundaries(self):
        lines = ["bool contains(int n) const", "{", "  if (n > 0)", "  {", "    return true;",
                 "  }", "  return false;", "}"]
        self.assertEqual(retrieval.definitions("options.hpp", lines), [[0, 8, "contains"]])

    def test_selection_needs_real_tests_and_reserves_distinct_fallbacks(self):
        rows = collect(modules(7))
        self.assertEqual(len(rows), 4)
        self.assertEqual({r["match"]["exploration"] for r in rows}, {1, 2, 3, 4})
        self.assertEqual(len({r["key"] for r in rows}), 4)
        self.assertTrue(all(r["status"] == "ELIGIBLE" for r in rows))
        for test in ("# assert encode(5)", "def test_encode():\n    encode(1)", 's = "assert encode(5)"'):
            self.assertFalse(collect({"codec.py": CODE, "test_codec.py": test}))

    def test_recover_a_report_from_a_concrete_discussion(self):
        report = dict(issue(), title="Incorrect lowercase conversion", body="No sample here.")
        report["comments"][0]["body"] = "Repro: encode(12). Actual: lower case. Expected: uppercase C."
        files = {"codec.py": CODE, "test_codec.py": TEST}
        row, = collect(files, [report])
        self.assertTrue(row["match"]["recovered"])
        self.assertEqual(row["status"], "ELIGIBLE")
        self.assertEqual(row["number"], report["number"])
        for change in (dict(assigned=True), dict(incomplete_pr_history=True),
                       dict(closing_prs=[dict(state="OPEN")]), dict(older_context_omitted=True)):
            rows = collect(files, [report | change])
            self.assertEqual(next(r for r in rows if r["number"])["status"], "HELD")

    def test_unverified_claims_and_holds_cannot_start_work(self):
        row, = collect(modules(1))
        self.assertTrue(automatic.grounded(row, proposal()))
        for change in (dict(requirement="Invented contract"), dict(implementation="ignored text"),
                       dict(actual="C"), dict(counterexample="encode0(32)"), dict(title="")):
            self.assertFalse(automatic.grounded(row, proposal() | change))
        self.assertFalse(automatic.select([row | dict(hold="Assigned")], {"python"}))

    def test_a_title_call_breaks_a_tie_but_assignment_remains_blocking(self):
        report = dict(issue(), title="encode0() returns wrong value",
                      body="Repro: encode0(13), encode1(13). Expected: uppercase D. Actual: d.")
        rows = collect(modules(2), [report])
        row, = [r for r in rows if r["number"]]
        self.assertEqual(row["symbol"], "encode0")
        assigned = collect(modules(2), [report | dict(assigned=True)])
        self.assertFalse(any(r["symbol"] == "encode0" for r in automatic.select(assigned, {"python"})))
        report["comments"][0]["body"] = "This was resolved by #103"
        rows = collect(modules(2), [report])
        self.assertTrue(next(r for r in rows if r["number"])["hold"])

    def test_retry_uses_different_code_and_persists_empty_results(self):
        rows = collect(modules(5))
        args = options()
        args.target_patches, args.max_tokens, args.evaluation_model = 1, 300000, "test"
        args.max_repos, args.fresh_repos = 1, False
        with TemporaryDirectory() as tmp, state(Path(tmp)/"run.db") as db:
            log = Journal(db, args)
            log.run_id = db.execute("INSERT INTO runs(config) VALUES ('{}')").lastrowid
            log.expansion = {"cohort": [REPO]}
            log.boundary = Mock()
            log.end = lambda status, detail: status
            with patch.object(automatic, "inspect", return_value=(rows, "")), \
                    patch.object(automatic.benchmark, "ask", side_effect=[dict(findings=[proposal()]),
                                                                        dict(findings=[])]) as ask, \
                    patch.object(automatic.benchmark, "run_job") as run:
                def rejected(*a, **kw):
                    a[-1].update(status="PASS_OVER", reason="not reproducible")
                    # The dashboard Target persists outcomes here on top of Journal.
                    db.execute("INSERT INTO run_jobs(run,job,status,detail) VALUES (?,?,'REJECTED',?)",
                               (log.run_id, log.job, a[-1]["reason"]))
                run.side_effect = rejected
                for _ in range(2):
                    self.assertEqual(automatic.run(Path(tmp), Mock(), log, {"python"}, Mock()), "EXHAUSTED")
                self.assertEqual(ask.call_count, 2)
                run.assert_called_once()
                first, second = [c.args[5]["modules"] for c in ask.call_args_list]
                self.assertTrue({r["path"] for r in first}.isdisjoint(r["path"] for r in second))
                self.assertIn("earlier_outcomes", second[0])

    def test_new_behavior_rechecks_upstream(self):
        row, = collect(modules(1))
        other = dict(issue(34), title=proposal()["title"])
        with self.assertRaisesRegex(ValueError, "duplicate"):
            opportunities.check_hypothesis(row, proposal(), github([other]))
