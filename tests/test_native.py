"""Universal runner dispatch and evidence checks. No Docker calls in this suite."""
import os
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import patch

import david
from engineering import native, offline, plan, review, universal, verification


PROJECTS = {
    "go": ("inc.go", "inc_test.go", "go.mod"),
    "node": ("inc.ts", "inc.test.ts", "package.json"),
    "rust": ("src/lib.rs", "tests/count.rs", "Cargo.toml"),
    "cpp": ("inc.hpp", "tests/existing.cpp", "CMakeLists.txt"),
    "java": ("src/main/java/Count.java", "src/test/java/CountTest.java", "src/main"),
}


def fixture(runtime):
    source, target, marker = PROJECTS[runtime]
    entries = dict.fromkeys([source, target, marker], True)
    test = native.select(runtime, source, target, entries, lambda p: b"node:test static void main(")
    return native.generate("org/sample", "a"*40, runtime, source, test, target, "got 1 want 2")


class RuntimeTests(unittest.TestCase):
    def test_metadata_evidence_and_image_agree(self):
        selected = universal.selected("auto")
        self.assertEqual(selected, {"go", "python", "cpp", "rust", "node", "java"})
        for runtime, languages in universal.LANGUAGES.items():
            path = PROJECTS[runtime][0] if runtime in PROJECTS else "inc.py"
            for language in languages:
                with self.subTest(language=language):
                    metadata = {"primaryLanguage": {"name": language}}
                    self.assertTrue(david.supports_automatic_runtime(metadata, selected))
                    self.assertEqual(universal.runtime_for(dict(language=language, path=path)), runtime)
                    self.assertEqual(plan.candidate_runtime({"evidence": [{"path": path}]}, selected), runtime)
                    self.assertIn("-Environment " + runtime + " ", offline.command(runtime))
                    self.assertIn("DockerDesktop", offline.command(runtime, probe=True))
        for path, wanted in (("inc.c", "cpp"), ("inc.js", "node"), ("inc.php", None),
                             ("inc_test.go", None), ("test/inc.ts", None), ("src/inc.tsx", None)):
            self.assertEqual(plan.candidate_runtime({"evidence": [{"path": path}]}, selected), wanted)
        self.assertIsNone(plan.candidate_runtime({"evidence": [{"path": "inc.go"}, {"path": "inc.java"}]}, selected))
        self.assertFalse(david.supports_automatic_runtime({"primaryLanguage": {"name": "Java"}},
                                                         universal.selected("python")))
        with self.assertRaises(ValueError):
            offline.command("node; invalid")

    def test_unrecognized_harness_or_collision_never_generates_a_plan(self):
        files = {"inc.ts": True, "inc.test.ts": True}
        with self.assertRaisesRegex(ValueError, "node:test"):
            native.select("node", "inc.ts", "inc.test.ts", files, lambda p: b"import jest")
        files["david-regression.test.ts"] = False
        with self.assertRaisesRegex(ValueError, "already exists"):
            native.select("node", "inc.ts", "inc.test.ts", files, lambda p: b"node:test")

    def test_build_failures_empty_suites_and_incomplete_coverage_block_verification(self):
        for runtime, code, payload in (
            ("go", 1, b'{"Action":"start","Package":"pkg"}'),
            ("rust", 101, b"error: failed to compile"),
            ("node", 1, b"<testsuites><testcase name='passing'/></testsuites>"),
            ("cpp", 8, b"<testsuite tests='1'/>"),
            ("java", 1, b"FooTest 1 YWJj"),
        ):
            with self.subTest(runtime=runtime), self.assertRaises(ValueError):
                native.results(runtime, code, payload, {})

    def test_intended_failure_and_report_shapes(self):
        samples = {
            "go": (1, b'{"Action":"start","Package":"p"}\n{"Action":"run","Package":"p","Test":"T"}\n'
                      b'{"Action":"output","Package":"p","Test":"T","Output":"got 1 want 2"}\n'
                      b'{"Action":"fail","Package":"p","Test":"T"}\n{"Action":"fail","Package":"p"}'),
            "rust": (101, b" Running tests/example.rs (binary)\nrunning 1 test\ntest inc ... FAILED\n"
                          b"---- inc stdout ----\ngot 1 want 2\ntest result: FAILED. 0 passed; 1 failed\n"),
            "node": (1, b'<testsuites><testcase name="inc"><failure message="got 1 want 2"/></testcase></testsuites>'),
            "cpp": (8, b'<testsuite tests="1"><testcase name="inc"><failure/>'
                       b'<system-out>got 1 want 2</system-out></testcase></testsuite>'),
            "java": (1, b"IncTest 1 amF2YS5sYW5nLkFzc2VydGlvbkVycm9yOiBnb3QgMSB3YW50IDI="),
        }
        for runtime, (code, payload) in samples.items():
            with self.subTest(runtime=runtime):
                record = {}
                messages = native.results(runtime, code, payload, record)
                self.assertTrue(verification.reproduced(record, messages, fixture(runtime).expected_failure))
                self.assertFalse(verification.reproduced(record, messages, "unrelated failure"))

    @unittest.skipUnless(os.environ.get("DAVID_NATIVE_FIXTURES"), "requires saved offline fixture outputs")
    def test_real_runner_reports_through_verification_and_review(self):
        for runtime in PROJECTS:
            with self.subTest(runtime=runtime), tempfile.TemporaryDirectory() as temp:
                directory = Path(temp)
                session = offline.Snapshot(directory, runtime)
                spec = fixture(runtime)
                diff = session.combine(session.edit(spec.test, None, "new test\n"),
                                       session.edit(spec.sources[0], ("100644", b"before\n"), "after\n"))
                logs = Path(os.environ["DAVID_NATIVE_FIXTURES"], runtime + ".txt").read_bytes().splitlines()
                header = f"Image: {universal.IMAGES[runtime]}\n".encode()
                results = [SimpleNamespace(stdout=header + line, returncode=0) for line in logs
                           if line.startswith(b"DAVID_NATIVE ")]
                self.assertEqual(len(results), 4)
                with patch.object(offline.subprocess, "run", side_effect=results):
                    verdict = verification.verify_stages(session.execute, diff, spec, {})
                self.assertTrue(verdict["verified"], verdict["reason"])
                self.assertEqual(len(review._summarize(spec, verdict)), 2)
