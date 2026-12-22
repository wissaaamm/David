"""Documented requirements, including a real red/green test inside the offline suite."""
from contextlib import nullcontext
import io
import json
from pathlib import Path
import tarfile
import tempfile
import unittest
from unittest.mock import Mock, patch

from discovery import experiments, opportunities
from engineering import offline, offline_check, offline_engineer, review, runner
from orchestration import automatic, benchmark
from orchestration.state import state
from tests.test_opportunities import REPO, github, tree
from tests.test_native import PROJECTS
from engineering import universal


SOURCE = '''def first_char(text):
    """Returns None when text is empty."""
    if len(text) == 0:
        return -1
    return text[0]
'''
TEST = '''from letters import first_char

def test_word():
    assert first_char("abc") == "a"
'''


def collect(code=SOURCE, test=TEST):
    rows, reason = opportunities.collect(REPO, github(), automatic=True,
        source_factory=tree({"letters.py": code, "tests/test_letters.py": test}))
    assert not reason
    return rows


class Experiments(unittest.TestCase):
    def test_caller_probe_requires_an_invocation_not_just_the_helper(self):
        row = dict(possible_callers=[dict(caller="resolve"), dict(caller="other")])
        names = offline_engineer.requested_callers(row, dict(regression_test="Invoke resolve with a valid reply"))
        self.assertEqual(names, ["resolve"])
        self.assertTrue(offline_engineer.calls_requested_api("x.js", "const v = resolve(reply)", names))
        for body in ('test("resolve(reply)", () => parseReply(x))', "// resolve(x)",
                     "function resolve(x) {", "parseReply(x)"):
            self.assertFalse(offline_engineer.calls_requested_api("x.js", body, names))

    def test_requirement_without_a_static_conflict(self):
        code = SOURCE.replace("len(text) == 0", "text.isspace()").replace("return -1", "return None")
        row, = collect(code)
        self.assertTrue(row["match"]["requirement"])
        self.assertIn("from letters", row["match"]["test_context"])
        self.assertIsNone(experiments.literal_pair(row))
        self.assertIn("experiment_rules", automatic.screening_card(row, 0))
        self.assertFalse(collect(code, "def test_something(): pass"))

    def test_no_dynamic_code_or_mismatched_claims(self):
        row, = collect()
        pair = experiments.literal_pair(row)
        self.assertEqual(pair["signature"], "assert -1 == None")
        self.assertIsNone(experiments.literal_pair(collect(test=TEST.replace('"abc"', 'fetch()'))[0]))
        for change in (dict(quote="Unsupported claim"), dict(content=pair["control"].replace("'a'", "'b'")),
                       dict(content='# first_char("")'), dict(signature="AssertionError")):
            self.assertFalse(experiments.valid(row, dict(pair, **change)))

    def test_native_pairs_require_direct_calls_in_both_files(self):
        row, = collect()
        for runtime, (source, test, _) in PROJECTS.items():
            with self.subTest(runtime=runtime):
                item = dict(row, path=source, language=universal.LANGUAGES[runtime][0],
                            match=dict(row["match"], test=test))
                pair = dict(quote="Returns None when text is empty.", signature="got -1, expected 0",
                            control="check(first_char(1));", content="check(first_char(0));")
                self.assertTrue(experiments.valid(item, pair))
                self.assertFalse(experiments.valid(item, dict(pair, content="// check(first_char(0));")))
                self.assertFalse(experiments.valid(item, dict(pair, content=pair["control"])))
                self.assertFalse(experiments.valid(item, dict(pair, signature="AssertionError")))

    def test_node_forecast_is_converted_before_the_run(self):
        row, = collect()
        row.update(language="JavaScript/TypeScript", path="src/counter.js")
        template = "import assert from 'node:assert/strict';\nassert.equal(first_char(%s),0);"
        pair = dict(quote="Returns None when text is empty.", signature="expected 0 results, actual 1, due to rounding",
                    control=template % "()=>helper()", content=template % "()=>{}")
        normalized = experiments.prepare(row, pair)
        self.assertEqual(normalized["signature"], "1 !== 0")
        self.assertTrue(experiments.valid(row, normalized))
        contradictory = dict(pair, signature="expected 2 results, actual 1")
        self.assertEqual(experiments.prepare(row, contradictory), contradictory)
        words = dict(pair, signature='actual "red red", expected "blue red".',
                     content=(template % "word").replace(",0", ',"blue red"'))
        self.assertEqual(experiments.prepare(row, words)["signature"], "+ 'red red'")
        self.assertTrue(experiments.valid(row, dict(pair, control="const n = 1;\n" + template % "n",
                                                    content="const n = 2;\n" + template % "n")))

    def test_node_import_resolves_only_the_selected_typescript_source(self):
        row = dict(path="src/util.ts", language="JavaScript/TypeScript", match=dict(test="tests/check.ts"))
        script = ('import { pick } from "../src/util";\nimport { extra } from "./other";\n'
                  'assert.equal(pick("../src/util"), 1);')
        pair = experiments.prepare(row, dict(control=script, content=script))
        for text in pair.values():
            self.assertEqual(text, script.replace("../src/util", "../src/util.ts", 1))

    def test_screening_saves_valid_pairs_and_ignores_unbound_ones(self):
        with tempfile.TemporaryDirectory() as tmp, state(Path(tmp)/"jobs.db") as db:
            log = Mock(db=db, run_id=1)
            row, = collect()
            with patch.object(benchmark, "ask") as ask:
                self.assertTrue(automatic.review_batch(log, [row], None))
                ask.assert_not_called()
                pair = dict(row["assessment"]["experiment"], id="0")
                row["match"].pop("prediction")
                for entries, ok in (([pair], True), ([], False), ([pair, pair], False),
                                    ([dict(pair, id="1")], False)):
                    ask.return_value = dict(reviews=[dict(id="0", verdict="EXPERIMENT")], experiments=entries)
                    automatic.review_batch(log, [row], None)
                    self.assertEqual(bool(automatic.ready([row])), ok)
                self.assertIs(ask.call_args.args[-1], experiments.SCHEMA)

    def test_compiled_case_requires_independent_confirmation_before_edit(self):
        self.run_pair(dict(decision="PASS", reason="stale"))

    def test_confirmed_case_replays_the_generated_regression_and_existing_suite(self):
        self.run_pair(dict(decision="READY", reason="Documented return mismatch",
                           actual="-1", expected="None", root_cause="wrong sentinel",
                           regression_test="first_char('')"))

    def test_request_for_a_different_probe_cannot_authorize_an_edit(self):
        self.run_pair(dict(decision="PROBE", reason="Check public caller", actual="wrong result",
                           expected="correct result", root_cause="wrong sentinel",
                           regression_test="Call the outer API before changing the helper"))

    def run_pair(self, diagnosis):
        row, = collect()
        pair = experiments.literal_pair(row)
        row["assessment"] = dict(verdict="EXPERIMENT", experiment=pair)
        files = {"letters.py": SOURCE.encode(), "tests/test_letters.py": TEST.encode()}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            with tarfile.open(root / "source.tar", "w") as archive:
                for name, data in files.items():
                    entry = tarfile.TarInfo(name)
                    entry.size = len(data)
                    archive.addfile(entry, io.BytesIO(data))

            def invoke(directory, timeout):
                with tempfile.TemporaryDirectory(dir=root) as work:
                    return offline_check.run(directory, Path(work))

            def investigate(*args, assess):
                context = dict(test_path="tests/test_letters.py")
                return context, assess(None, context)

            job = {}
            with patch.object(runner, "checkout", return_value=nullcontext("bare")), \
                    patch.object(runner, "tree_entries", return_value=dict.fromkeys(files, True)), \
                    patch.object(runner, "inspect_tree", return_value=(None, files.__getitem__)), \
                    patch.object(offline, "snapshot", side_effect=lambda *_: nullcontext(offline.Snapshot(root))), \
                    patch.object(offline, "invoke", side_effect=invoke), \
                    patch.object(benchmark, "investigate", side_effect=investigate), \
                    patch.object(benchmark.investigation, "assess", return_value=diagnosis) as confirm, \
                    patch.object(benchmark, "ask", return_value=dict(before="return -1", after="return None",
                                                                    content="", control="", signature="")) as ask, \
                    patch.object(review, "review", return_value=dict(decision="REVISE", approved=False,
                                                                    summary="fixture")) as reviewer:
                benchmark.run_job(root, root, None, row, None, Mock(), job, dashboard=True)
            if diagnosis["decision"] == "PROBE":
                self.assertEqual(job["status"], "DEFER")
                self.assertNotIn("reproduced", job)
                self.assertEqual([c.args[2] for c in ask.call_args_list], ["probe"])
                self.assertNotEqual(job["initial_experiment"], job["directory"])
                self.assertFalse(list(root.rglob("changes.patch")))
                reviewer.assert_not_called()
                return
            self.assertTrue(job["reproduced"])
            self.assertEqual(confirm.call_args.args[2]["observation"]["control"], "passed")
            directory = root / job["directory"]
            self.assertEqual(json.loads((directory / "control.json").read_text())["returncode"], 0)
            self.assertEqual(json.loads((directory / "reproduction.json").read_text())["result"]["returncode"], 1)
            if diagnosis["decision"] == "PASS":
                self.assertEqual(job["status"], "PASS_OVER")
                ask.assert_not_called()
                reviewer.assert_not_called()
                self.assertFalse((directory / "changes.patch").exists())
            else:
                self.assertEqual(job["status"], "REVISE", job)
                self.assertTrue(json.loads((directory / "verification.json").read_text())["verified"])
                self.assertEqual([c.args[2] for c in ask.call_args_list], ["engineering"])
                change = (directory / "changes.patch").read_text()
                self.assertIn("first_char('')", change)
                self.assertNotIn("first_char('abc')", change)
                reviewer.assert_called_once()
