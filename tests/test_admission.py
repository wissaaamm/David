"""Screen before spending any model budget."""
from contextlib import nullcontext
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

from discovery import reachability, retrieval, shortlist
from engineering import compatibility, universal
from orchestration import automatic
from tests.test_benchmark import lead


class Reachability(unittest.TestCase):
    def test_multiline_call_and_early_exit_or_fallback(self):
        code = ["function use(text) {", "  if (typeof text !== 'string') return text;",
                "  const formatted = processText(kind, text, {"]
        facts = reachability.trace(retrieval.test_code("use.js", code), 0, 2, "processText", code)
        self.assertEqual(facts[0]["constraint"], "early exit")
        self.assertIn("'string'", facts[0]["bindings"][0]["code"])
        code[1] = '  const text = opts.value ?? "default";'
        facts = reachability.trace(retrieval.test_code("use.js", code), 0, 2, "processText", code)
        self.assertEqual(facts[0]["constraint"], "computed input")

    def test_private_helper_guard_does_not_rule_out_singletons_or_other_paths(self):
        code = ["def caller(items):", "    if not items: return None", "    return _head(items)"]
        facts = reachability.trace(code, 0, 2, "_head")
        row = dict(lead(), symbol="_head", match=dict(length_guard=True), excerpt="def _head(values):",
                   evidence="if len(values) == 0:")
        site = dict(inputs=facts, call=code[2])
        self.assertTrue(reachability.exclusion(row, [site]))
        self.assertFalse(reachability.exclusion(dict(row, evidence="if len(values) == 1:"), [site]))
        self.assertFalse(reachability.exclusion(row, [site, dict(site, inputs=[])]))
        self.assertFalse(reachability.exclusion(dict(row, symbol="head"), [site]))

    def test_distant_normalization_and_guard(self):
        code = ["function use(t) {", "  const interval = Math.max(60, Math.floor(t * .85));",
                *(["  // compute unrelated data"] * 33), "  if (duration >= interval) {",
                "    schedule(duration, { interval });"]
        facts = reachability.trace(retrieval.test_code("a.js", code), 0, len(code)-1, "schedule")
        self.assertEqual(facts[0]["bindings"][0]["line"], 2)
        row = dict(lead(), match=dict(requirement=True, contract=dict(text="No ping before interval.")),
                   excerpt="const step = Math.floor(interval);")
        site = dict(inputs=facts, excerpt="\n".join(code[-2:]), call=code[-1].strip())
        distant = [*code[:-1], *([""] * 96), "  schedule(tail, { interval });"]
        tail = dict(inputs=reachability.trace(distant, 0, len(distant)-1, "schedule"))
        self.assertIn("round interval", reachability.exclusion(row, [site, tail]))
        fractional = dict(row, match=dict(requirement=True, contract=dict(text="Before a fractional interval")))
        self.assertFalse(reachability.exclusion(fractional, [site]))
        for sites in ([], [site, dict(site, inputs=[])], [dict(site, partial=True)]):
            self.assertFalse(reachability.exclusion(row, sites))
        self.assertFalse(reachability.exclusion(dict(row, number=3), [site]))
        self.assertFalse(reachability.exclusion(dict(row, match=dict(row["match"], prediction="bug")), [site]))

    def test_reassigned_and_aliased_inputs(self):
        code = ["def run():", "    count = int(raw)", "    limit = count", "    allocate(limit)"]
        self.assertEqual(reachability.trace(code, 0, 3, "allocate")[0]["constraint"], "integer")
        for assignment in ("limit = raw", "limit += offset", "limit = round(raw) + 0.5"):
            altered = code[:3] + [assignment, code[-1]]
            self.assertFalse(reachability.trace(altered, 0, 4, "allocate"))
        self.assertFalse(reachability.trace(code, 2, 3, "allocate"))


class OfflineChecks(unittest.TestCase):
    def test_only_unmodified_existing_tests_in_all_runtimes(self):
        for runtime in universal.IMAGES:
            session = Mock()
            def run(change, argv, seconds, record):
                self.assertEqual(change, b"")
                self.assertIn("tests/example", argv)
                self.assertGreater(seconds, 0)
                record.update(returncode=0, tests={"example": "passed"})
            session.execute.side_effect = run
            self.assertEqual(compatibility.probe(session, runtime, "tests/example"), "")
            session.execute.assert_called_once()
        for invalid in ("../outside", "folder/../test", "--option", "a;touch"):
            with self.assertRaises(ValueError):
                compatibility.command("node", invalid)

    def test_missing_workspace_package_held_before_screening_and_targets_shared(self):
        rows = [dict(lead(), key=str(n), match=dict(test="tests/check.js"),
                     path="src/util.js", language="JavaScript/TypeScript") for n in range(2)]
        session = Mock()
        def missing(change, argv, seconds, record):
            record.update(returncode=1, tests={"module":"failed"},
                          excerpt="Cannot find package '@example/core' imported from /build/tree/x")
        session.execute.side_effect = missing
        with patch.object(automatic.opportunities, "collect", return_value=(rows, "")), \
                patch.object(compatibility.runner, "checkout", return_value=nullcontext("bare")), \
                patch.object(compatibility.offline, "snapshot", return_value=nullcontext(session)):
            screened, reason = automatic.inspect(Path.cwd(), "org/sample", Mock(), {"node"}, Mock(), True)
        self.assertFalse(reason)
        self.assertFalse(automatic.select(screened, {"node"}))
        session.execute.assert_called_once()
        self.assertTrue(all("@example/core" in r["hold"] for r in screened))

    def test_resolved_hash_flows_from_screening_to_eligible_lead(self):
        row = dict(lead(), match=dict(test="tests/example.py"))
        session = Mock(bundle="a"*64)
        with patch.object(compatibility.runner, "checkout", return_value=nullcontext("bare")), \
                patch.object(compatibility.offline, "snapshot", return_value=nullcontext(session)), \
                patch.object(compatibility, "probe", return_value=""):
            compatibility.check([row], resolve=True)
        session.prepare.assert_called_once_with(row["commit"])
        self.assertEqual(row["offline_check"]["bundle"], session.bundle)
        self.assertEqual(row["offline_check"]["outcome"], "runnable")

    def test_no_assumption_of_success_from_missing_or_partial_results(self):
        session = Mock()
        for error in (TimeoutError(), ValueError("invalid"), RuntimeError("no JUnit")):
            session.execute.side_effect = error
            self.assertTrue(compatibility.probe(session, "python", "test.py"))
        session.execute.side_effect = None
        self.assertTrue(compatibility.probe(session, "python", "test.py"))
        row = lead()
        self.assertEqual(shortlist.fingerprint(row, "m"),
                         shortlist.fingerprint(dict(row, offline_check={"outcome":"runnable"}), "m"))
