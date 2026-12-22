import json
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from discovery import pool, retrieval, signals
from engineering import offline
from orchestration import automatic
from orchestration.state import Journal, state
from tests.test_benchmark import lead, options


class AutomaticTests(TestCase):
    def test_short_star_search_restarts_with_recent_updates_on_next_run(self):
        with TemporaryDirectory() as temp, state(Path(temp)/"sample.db") as db:
            scope = ["today", "auto", 10, 90, "public-v1"]
            saved = dict(search_scope=scope, spare=[], cursors={"python":"stale"},
                         fresh=["Org/Only"], cohort=["Org/Only"])
            db.execute("INSERT INTO runs(config,status,expansion) VALUES (?,?,?)",
                       (json.dumps(dict(fresh_repos=True, max_repos=10)), "BLOCKED", json.dumps(saved)))
            prior = pool.previous_page(Mock(db=db, run_id=2), scope)
            self.assertEqual(prior["order"], "updated")
            self.assertFalse(prior["cursors"])
            self.assertFalse(pool.previous_page(Mock(db=db, run_id=2), ["different"]))

    def test_repeated_known_pages_switch_order_without_reusing_wrong_cursor(self):
        with TemporaryDirectory() as temp, state(Path(temp)/"sample.db") as db:
            args = Mock(runtime="go", days=90, min_merges=10, rounds=1)
            log = Mock(db=db, run_id=1, args=args, expansion={})
            log.save_expansion.side_effect = lambda **values: log.expansion.update(values)
            def page(client, language, today, options, cursor=None, *, order="stars"):
                if order == "updated":
                    self.assertIsNone(cursor)
                    return [(5, "Org/Fresh", {})], "new"
                return [(5, "Org/Known", {})], "first" if cursor is None else "next"
            with patch.object(pool, "search", side_effect=page) as search:
                names = pool.replenish(Path(temp), log, Mock(), {"org/known"}, 1, lambda _: "")
            self.assertEqual(names, ["Org/Fresh"])
            self.assertEqual(search.call_count, 3)
            self.assertEqual(log.expansion["order"], "updated")
            self.assertEqual(log.expansion["cursors"], {"go": "new"})

    def test_merges_require_different_outside_authors(self):
        prs = [dict(author=dict(login=str(i), __typename="User"), authorAssociation="MEMBER",
                    mergedAt="2026-11-20") for i in range(10)]
        repo = dict(pullRequests=dict(nodes=prs))
        self.assertIsNone(pool.activity(repo, "2026-11-01", 10))
        for pr in prs[:2]:
            pr["authorAssociation"] = "CONTRIBUTOR"
        self.assertEqual(pool.activity(repo, "2026-11-01", 10), (2, 10))
        self.assertIsNone(pool.activity(repo, "2026-12-01", 10))

    def test_search_reuses_remaining_candidates_without_repeating_the_page(self):
        with TemporaryDirectory() as temp, state(Path(temp)/"sample.db") as db:
            args = Mock(runtime="go", days=90, min_merges=10, rounds=1)
            def next_run():
                rid = db.execute("INSERT INTO runs(config) VALUES ('{}')").lastrowid
                log = Mock(db=db, run_id=rid, args=args, expansion={})
                def checkpoint(**values):
                    log.expansion.update(values)
                    db.execute("UPDATE runs SET expansion=? WHERE id=?", (json.dumps(log.expansion), rid))
                log.save_expansion.side_effect = checkpoint
                return log

            def pick(excluded):
                return pool.replenish(Path(temp), next_run(), Mock(), excluded, 1, lambda _: "")

            with patch.object(pool, "search") as search:
                search.return_value = ([(5, "Org/A", {}), (4, "Org/B", {})], "next")
                self.assertEqual(pick(set()), ["Org/A"])
                self.assertEqual(pick({"org/a"}), ["Org/B"])
                search.assert_called_once()
                search.return_value = ([(3, "Org/C", {})], None)
                self.assertEqual(pick({"org/a", "org/b"}), ["Org/C"])
                self.assertEqual(search.call_args.args[-1], "next")

    def test_native_project_markers_screen_before_clone(self):
        client = Mock()
        base = dict(nameWithOwner="org/name", isArchived=False, isFork=False, isDisabled=False,
                    isPrivate=False, hasIssuesEnabled=True, primaryLanguage={"name":"Java"}, diskUsage=1024,
                    licenseInfo={"spdxId":"MIT"})
        page = dict(nodes=[base], pageInfo=dict(hasNextPage=False))
        client.request.return_value = dict(data=dict(search=page))
        config = Mock(days=90, min_merges=10)
        with patch.object(pool, "activity", return_value=(2,10)):
            self.assertFalse(pool.search(client, "java", date.today(), config)[0])
            base["m0"] = {"__typename": "Tree"}
            rows, _ = pool.search(client, "java", date.today(), config)
            self.assertEqual(rows[0][1], "org/name")
        self.assertIn("HEAD:src/test/java", json.loads(client.request.call_args.args[1])["query"])

    def test_boundary_signal_requires_related_tests(self):
        path = "choice.py"
        lines = ["def choose(timeout=None):", "    return timeout or 5"]
        idx = retrieval.Index({path: lines}, {}, {path: retrieval.definitions(path, lines)}, False)
        self.assertFalse(list(signals.boundaries("org/project", "a"*40, idx, set())))
        idx.tests["test_choice.py"] = ["assert choose(3) == 3"]
        item, = signals.boundaries("org/project", "a"*40, idx, {path})
        self.assertEqual(item.line, 2)
        self.assertEqual(automatic.channel(item.record()), "experiment")
        self.assertIn("zero", item.check)

    def test_direct_calls_need_one_unambiguous_compatible_test(self):
        path = "pkg/parse.go"
        idx = retrieval.Index({}, {"pkg/options_test.go": ["ParseMode(0)"],
                                   "other/parse_test.go": ["ParseMode(1)"]},
                              {path: [(0, 4, "ParseMode")]}, False)
        def match():
            return signals.direct_test(idx, signals.test_calls(idx), path, "ParseMode")
        self.assertEqual(match(), "pkg/options_test.go")
        idx.tests["pkg/errors_test.go"] = ["ParseMode(-1)"]
        self.assertFalse(match())

    def test_caller_evidence_is_bounded_and_skips_ambiguous_symbols(self):
        path = "choose.py"
        lines = ["def choose(n):", "    return n or 5", "def use():", "    # choose(1)",
                 "    return choose(0)"]
        idx = retrieval.Index({path: lines}, {}, {path: retrieval.definitions(path, lines)}, False)
        item = Mock(path=path, symbol="choose")
        caller, = signals.caller_evidence(idx, item)
        self.assertEqual((caller["line"], caller["caller"]), (5, "use"))
        self.assertIn("return choose(0)", caller["excerpt"])
        idx.by_name["choose"].append(("other.py", 0, 1))
        self.assertFalse(signals.caller_evidence(idx, item))

    def test_generic_length_check_needs_a_caller_and_ranks_after_specific_findings(self):
        weak = dict(lead(), key="a", match=dict(length_guard=True))
        strong = dict(lead(), key="z")
        self.assertEqual(automatic.select([weak], {"python"}), [])
        weak["match"]["direct_test"] = True
        ranked = automatic.select([weak, strong], {"python"})
        self.assertEqual([r["key"] for r in ranked], ["z", "a"])

    def test_missing_imports_use_the_runner_inventory_and_ignore_local_and_optional_code(self):
        lines = ["import json", "import yaml", "from util import helper", "from .core import x",
                 "try:", "    import optional", "except ImportError:", "    pass",
                 '"""', "import doc_example", '"""']
        idx = retrieval.Index({"code.py": lines}, {}, {}, False)
        files = ["code.py", "src/util.py"]
        self.assertEqual(signals.missing_imports(idx, ["code.py"], files, {"json"}), ["yaml"])
        self.assertEqual(signals.missing_imports(idx, ["code.py"], files, {"json", "yaml"}), [])

    def test_pytest_checks_only_ancestor_configuration_imports(self):
        path = "tests/unit/test_choice.py"
        indexed = {"conftest.py": ["import pytest_asyncio"],
                   "tests/conftest.py": ["import local_helper", "from yaml import load"],
                   "tests/integration/conftest.py": ["import unrelated"], path: ["import pytest"]}
        idx = retrieval.Index({"choice.py": [], "conftest.py": indexed["conftest.py"]}, indexed, {}, False)
        candidate = Mock(path="choice.py", match={"test": path})
        source = Mock(files=dict.fromkeys([*indexed, "choice.py", "local_helper.py"], True))
        with patch.object(offline, "PYTHON_MODULES", {"pytest"}):
            reason = signals.offline_test(candidate, source, idx, [path], {})
        self.assertEqual(reason, "Missing offline Python modules: pytest_asyncio, yaml")

    def test_pytest_exception_syntax_before_collection(self):
        path = "tests/conftest.py"
        example = "    except ImportError, AttributeError:"
        idx = retrieval.Index({}, {path: ['"""', example, '"""', "except (A, B):"]}, {}, False)
        self.assertFalse(signals.unsupported_python(idx, [path]))
        idx.tests[path].append(example)
        self.assertIn("tests/conftest.py:5", signals.unsupported_python(idx, [path]))
        result = dict(xml="", returncode=4, excerpt="SyntaxError: multiple exception types must be parenthesized")
        with TemporaryDirectory() as temp, patch.object(offline, "invoke", return_value=result):
            with self.assertRaisesRegex(RuntimeError, "unparenthesized exception types"):
                offline.Snapshot(Path(temp)).execute(b"", [], 30, {})

    def test_pytest_conftest_import_error_without_xml(self):
        result = dict(xml="", returncode=4, excerpt="ImportError while loading conftest.py\n"
                      "E   ModuleNotFoundError: No module named 'pytest_asyncio'")
        with TemporaryDirectory() as temp, patch.object(offline, "invoke", return_value=result):
            with self.assertRaisesRegex(RuntimeError, "missing Python module pytest_asyncio"):
                offline.Snapshot(Path(temp)).execute(b"", [], 30, {})

    def test_pytest_import_failure_is_not_a_reproduction(self):
        result = dict(xml="", returncode=2, excerpt="ModuleNotFoundError: No module named 'yaml'")
        with TemporaryDirectory() as temp, patch.object(offline, "invoke", return_value=result):
            with self.assertRaisesRegex(RuntimeError, "missing Python module yaml"):
                offline.Snapshot(Path(temp)).execute(b"", [], 30, {})

    def test_mix_and_holds(self):
        rows = [dict(lead(), key=str(i), match=dict(changed=i>7)) for i in range(10)]
        rows += [dict(lead(), key="issue"+str(i), kind="bug", number=i+1,
                      evidence="Incorrect result. Expected: 1") for i in range(6)]
        rows.append(dict(lead(), hold="competing work"))
        selected = automatic.select(rows, {"python"})
        self.assertEqual([automatic.channel(r) for r in selected[:10]],
                         ["source"]*6 + ["report"]*3 + ["experiment"])
        self.assertEqual(len(selected), 16)
        self.assertEqual(automatic.select(rows, {"go"}), [])

    def test_shared_budget_limits_flexible_extension_and_reserves_calls(self):
        log = Mock(args=options(), calls=1, tokens=42000)
        log.args.max_tokens = 200000
        def usage(count):
            log.db.execute.return_value = [(json.dumps(dict(input_tokens=count, output_tokens=0)),)]
        usage(42000)
        self.assertTrue(automatic.discovery_allowed(log, [{"priority": 3}]))
        self.assertFalse(automatic.discovery_allowed(log, [{"priority": 2}]))
        usage(60000)
        self.assertFalse(automatic.discovery_allowed(log, [{"priority": 4}]))
        usage(10000)
        log.tokens = 141000
        self.assertFalse(automatic.discovery_allowed(log, [{"priority": 4}]))
        log.tokens, log.calls = 10000, 8
        self.assertFalse(automatic.discovery_allowed(log, [{"priority": 4}]))

    def test_transient_failure_does_not_consume_queue_entry(self):
        args = options()
        args.target_patches, args.evaluation_model = 1, "test"
        args.fresh_repos, args.max_repos = False, 1
        with TemporaryDirectory() as temp, state(Path(temp)/"state.db") as db:
            path = Path(temp)/"repos.md"
            path.write_text("- <https://github.com/org/sample> | contributors_checked=no | processed=no\n")
            log = Journal(db, args)
            log.run_id = db.execute("INSERT INTO runs(config) VALUES ('{}')").lastrowid
            log.expansion = {"cohort": ["org/sample"]}
            log.boundary = Mock()
            log.end = lambda status, message: status
            github = Mock()
            github.metadata.side_effect = OSError("offline")
            automatic.run(Path(temp), github, log, {"python"}, Mock())
            self.assertIn("processed=no", path.read_text())
            self.assertEqual(db.execute("SELECT done FROM screenings").fetchone()[0], -3)

    def test_resume_reuses_assessment_and_does_not_repeat_rejected_job(self):
        row = lead()
        row.pop("assessment")
        args = options()
        args.target_patches, args.evaluation_model = 1, "test"
        args.fresh_repos, args.max_repos = True, 1
        with TemporaryDirectory() as temp, state(Path(temp)/"state.db") as db:
            (Path(temp) / "repos.md").write_text("- <https://github.com/org/sample> | contributors_checked=no | processed=no\n")
            log = Journal(db, args)
            log.run_id = db.execute("INSERT INTO runs(config) VALUES ('{}')").lastrowid
            log.expansion = {"cohort": ["org/sample"], "fresh": ["org/sample"]}
            log.boundary = Mock()
            log.end = lambda status, message: status
            with patch.object(automatic, "inspect", return_value=([row], "")) as inspect, \
                    patch.object(automatic.benchmark, "ask", return_value={"reviews":[
                        dict(id="0", verdict="INVESTIGATE", rationale="valid")]}) as ask, \
                    patch.object(automatic.benchmark, "run_job") as engineer:
                engineer.side_effect = lambda *a, **kw: a[-1].update(status="NO_REPRODUCTION", reason="green")
                for _ in range(2):
                    self.assertEqual(automatic.run(Path(temp), Mock(), log, {"python"}, Mock()), "EXHAUSTED")
                inspect.assert_called_once()
                ask.assert_called_once()
                engineer.assert_called_once()
                saved = db.execute("SELECT issue,status FROM jobs").fetchone()
                self.assertEqual(tuple(saved), ("correctness:counter.py:increment", "REJECTED"))
                self.assertEqual(json.loads(db.execute("SELECT assessment FROM run_leads").fetchone()[0])["verdict"],
                                 "INVESTIGATE")
