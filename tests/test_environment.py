import asyncio
from contextlib import nullcontext
from dataclasses import replace
import io
import json
import os
from pathlib import Path
import subprocess
import tarfile
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch
import zipfile

from engineering import agent, environment, preflight, pydeps, runner, sandbox, verification, verify
from engineering.providers import Model


def manifest(**sources):
    return pydeps.manifest(set(sources), lambda path: sources[path].encode())


class DetectionTests(unittest.TestCase):
    def test_compatibility_pin_preserves_project_constraints(self):
        spec = manifest(**{"pyproject.toml": """
[project]
dependencies = ["pytest>=9"]
[tool.pytest.ini_options]
minversion = "9.1"
"""})
        self.assertEqual(spec["requirements"], ["pytest>=9", "pytest>=9.1"])
        fallback = pydeps.compatible(spec)
        self.assertEqual(fallback["requirements"], [*spec["requirements"], "pytest==8.4.2"])
        self.assertEqual(manifest(**{"pytest.ini": "[pytest]\nminversion = 8.3"})["requirements"],
                         ["pytest>=8.3"])
        self.assertIn("pytest>=9", manifest(**{"pyproject.toml": '[tool.pytest]\ntestpaths=["src"]'})["requirements"])
        with self.assertRaises(ValueError):
            manifest(**{"pyproject.toml": '[tool.pytest]\nminversion="--ignore"'})

    def test_only_matching_successful_subtest_reports_trigger_retry(self):
        xml = b'<testsuite tests="3"><testcase name="test_x"/></testsuite>'
        for code, output, expected in [
            (0, b"1 passed, \x1b[32m2 subtests passed\x1b[0m", verification.SubtestMismatch),
            (1, b"1 failed, 2 subtests passed", verification.IncompleteSuite),
            (0, b"1 passed, 3 subtests passed", verification.IncompleteSuite),
            (0, b"1 passed", verification.IncompleteSuite),
        ]:
            session = Mock()
            session.run_command.return_value = sandbox.Result(code, output, False)
            session._execute.return_value = sandbox.Result(0, xml, False)
            with self.subTest(output=output), self.assertRaises(expected):
                verification.run_check(session, ["pytest", "--junitxml={junit}"], 10, {})

    def test_compatibility_retry_cache_and_refresh(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            sha = write_tree(root, {"pyproject.toml": '[project]\ndependencies = ["demo"]'})
            self.enterContext(patch.object(pydeps, "COMPAT_CACHE", root/"cache"))
            self.enterContext(patch.object(runner, "checkout", side_effect=lambda *_: nullcontext(root)))
            images = {"python": "id"}
            self.enterContext(patch.object(runner, "image_ids", return_value=images))
            self.enterContext(patch.object(runner, "_snapshot", side_effect=lambda *a, **kw: nullcontext(Mock())))
            install = self.enterContext(patch.object(pydeps, "install"))
            resolve = self.enterContext(patch.object(pydeps, "resolve", return_value=(b"bundle", "hit")))
            check = self.enterContext(patch.object(preflight, "check"))

            def probe(session, details, **kwargs):
                if "pytest_constraint" not in details:
                    details["pytest_version"] = "9.2.0"
                    raise verification.SubtestMismatch("missing subtests")
                details.update(pytest_version="8.4.2", status="READY")

            check.side_effect = probe
            details = {}
            with runner.preflighted_repository("org/demo", sha, details=details) as fresh:
                with fresh():
                    self.assertIn(pydeps.COMPAT_PYTEST, install.call_args.args[1]["requirements"])
            self.assertEqual(check.call_count, 2)
            self.assertEqual(details["pytest_retry"]["version"], "9.2.0")
            cached = {}
            with runner.preflighted_repository("org/demo", sha, details=cached):
                self.assertNotIn("pytest_retry", cached)
                self.assertEqual(cached["dependencies_sha256"], details["dependencies_sha256"])
            self.assertEqual(check.call_count, 3)
            with runner.prepared_repository("org/demo", sha):
                self.assertIn(pydeps.COMPAT_PYTEST, resolve.call_args.args[0]["requirements"])
            self.assertEqual(check.call_count, 3)
            check.side_effect = RuntimeError("unrelated failure")
            with self.assertRaisesRegex(RuntimeError, "unrelated"), \
                 runner.preflighted_repository("org/demo", sha, refresh=True):
                self.fail("preflight must block")
            self.assertEqual(check.call_count, 4)
            self.assertEqual(resolve.call_args.args[0]["requirements"], ["demo"])
            images["python"] = "new"
            check.side_effect = verification.SubtestMismatch("untested version")
            with self.assertRaises(verification.SubtestMismatch), runner.preflighted_repository("org/demo", sha):
                self.fail("unknown pytest version must block")
            self.assertEqual(check.call_count, 5)
            self.assertEqual(len(list((root/"cache").iterdir())), 1)

    def test_runtime_matrix_and_overrides(self):
        for file, runtime in (("pyproject.toml", "python"), ("test_fixture.py", "python"),
                              ("composer.json", "php"), ("package.json", "node"),
                              ("build.gradle.kts", "java"), ("go.mod", "go"),
                              ("Cargo.toml", "rust"), ("CMakeLists.txt", "cpp")):
            with self.subTest(file=file):
                self.assertEqual(environment.detect({file}, "org/app").runtime, runtime)
        for files in ({"README.md"}, {"go.mod", "pyproject.toml"}):
            with self.assertRaisesRegex(ValueError, "--runtime"):
                environment.detect(files, "org/app")
        files = {"composer.json", "package.json"}
        self.assertEqual(environment.detect(files, "org/app", "php").profile, "composer")
        self.assertEqual(environment.detect(files, "laravel/framework", "php").profile,
                         "laravel-database")
        self.assertEqual(environment.detect(files | {"composer.lock"}, "laravel/framework",
                                            "php").profile, "composer")
        self.assertIsNone(environment.detect(files, "org/app", "node", "none").profile)
        self.assertEqual(environment.detect({"pnpm-lock.yaml", "package.json"}, "org/app").managers,
                         ["pnpm"])
        with self.assertRaises(ValueError):
            environment.detect(files, "org/app", "php", "pip")

    def test_static_declarations_and_deduplication(self):
        spec = manifest(**{
            "pyproject.toml": """[project]
requires-python = ">=3.11"
dependencies = ["click>=8", "requests[socks]"]
[project.optional-dependencies]
test = ["pytest>=8"]
docs = ["sphinx"]
[dependency-groups]
dev = ["ruff"]
""",
            "requirements.txt": "# comment\nclick>=8\nattrs; python_version >= '3.11'\n",
            "requirements-dev.txt": "-r requirements.txt\npytest>=8 # comment\n",
            ".python-version": "3.13\n",
        })
        self.assertEqual(spec["version"], ">=3.11,==3.13.*")
        self.assertEqual(spec["requirements"], ["click>=8", "requests[socks]", "pytest>=8",
                                                 "ruff", "attrs; python_version >= '3.11'"])
        self.assertEqual(len(spec["inputs"]), 4)

    def test_tox_default_test_dependencies_are_static_and_bounded(self):
        tox = """[tox]
requires = plugin
[base]
deps =
    pytest>=9
    pytest-cov
[testenv]
deps =
    {[base]deps}
    parameterized
    conditional; python_version < '3.12'
    -r requirements.txt
commands = arbitrary-command
[testenv:lint]
deps = unrelated
"""
        files = {"tox.ini": tox, "requirements.txt": "pytest-cov\n"}
        selected = environment.detect(set(files), "org/app")
        self.assertIn("tox.ini", selected.manifests)
        spec = manifest(**files)
        self.assertIn("tox.ini", spec["inputs"])
        self.assertEqual(spec["requirements"], ["pytest-cov", "pytest>=9", "parameterized",
                                                "conditional; python_version < '3.12'"])
        for value in ("{env:DEPS}", "{[missing]deps}", "--pre", "pkg @ https://example.invalid",
                      "-r ../other.txt", "{[base]deps}"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                manifest(**{"tox.ini": tox.replace("pytest>=9", value), "requirements.txt": ""})

    def test_unsafe_and_unsupported_inputs_block_before_resolver(self):
        for value in ("--index-url https://example.invalid", "-e .", "-r ../other.txt",
                      "dep @ https://example.invalid/data.whl", "/tmp/pkg", "git+ssh://example",
                      "package " + "x" * 513, "pkg==1\\", "pkg\0", "\x24{HOME}"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                manifest(**{"requirements.txt": value})
        for files in ({"setup.py": "raise Exception"}, {"Pipfile": "abc"},
                      {"pyproject.toml": '[project]\ndynamic=["dependencies"]'},
                      {"pyproject.toml": '[project]\ndependencies="bad"'},
                      {"pyproject.toml": '[project]\ndependencies=["a\\n--pre"]'},
                      {".python-version": "3.13\n3.12"}):
            with self.subTest(files=files), self.assertRaises(ValueError):
                manifest(**files)

    @patch.object(pydeps, "_download", return_value=b"bundle")
    def test_cache_integrity_refresh_and_identity(self, download):
        with TemporaryDirectory() as tmp:
            spec = manifest(**{"requirements.txt": "example"})
            cache = Path(tmp).resolve()

            def get(image="pinned", **kw):
                return pydeps.resolve(spec, {"image": image}, cache=cache, **kw)[1]

            self.assertEqual(get(), "miss")
            self.assertEqual(get(), "hit")
            next(cache.iterdir()).write_bytes(b"corrupt")
            self.assertEqual(get(), "miss")
            self.assertEqual(get(refresh=True), "refreshed")
            self.assertEqual(get("new"), "miss")
            spec = manifest(**{"requirements.txt": "example==2"})
            self.assertEqual(get(), "miss")
            spec = manifest()
            self.assertEqual(get(), "unneeded")
            self.assertEqual(download.call_count, 5)

    def test_wheel_only_resolution_does_not_receive_project_code(self):
        with patch.object(pydeps, "_container") as container:
            resolver = container.return_value.__enter__.return_value
            resolver._input.return_value = sandbox.Result(0, b"", False)
            resolver._execute.return_value = sandbox.Result(0, b"archive", False)
            spec = manifest(**{"pyproject.toml": '[project]\ndependencies=["requests"]\n'
                               '[build-system]\nbuild-backend="do_not_run"'})
            payload = json.dumps(spec).encode()
            self.assertNotIn(b"do_not_run", payload)
            self.assertEqual(pydeps._download(payload, {}), b"archive")
            container.assert_called_once_with("python", resolver=True, images={})
            self.assertIn("--only-binary=:all:", resolver._input.call_args.args[0][-1])
            self.assertIn("--no-index", pydeps.INSTALL)

    def test_failure_is_saved_before_model_inference(self):
        args = SimpleNamespace(provider="agy", model="one", task="fix", list_models=False,
                               check_model=False, repo="a/b", commit="a"*40, runtime="auto",
                               postgres=False, deps="auto")
        provider = AsyncMock()
        provider.list_models.return_value = [Model("one", "One")]
        with TemporaryDirectory() as tmp, patch("builtins.print"), patch.object(
            runner, "prepared_repository", side_effect=RuntimeError("bad environment")
        ):
            with self.assertRaisesRegex(RuntimeError, "bad environment"):
                asyncio.run(agent.execute(provider, args, "one", Path(tmp)))
            provider.run.assert_not_awaited()
            report = json.loads(next(Path(tmp).glob("*/result.json")).read_text())
            self.assertEqual(report["status"], "blocked")
            self.assertEqual(report["preflight"]["reason"], "bad environment")
            self.assertFalse(list(Path(tmp).glob("*/changes.patch")))

    def test_php_smoke_and_blocked_tests(self):
        session = Mock()
        details = {"runtime": "php", "profile": "composer"}
        for tag, code, blocked in (("skipped", 0, True), ("error", 1, True),
                                   ("failure", 1, False)):
            xml = f'<testsuite><testcase name="test"><{tag}/></testcase></testsuite>'
            session._execute.return_value = sandbox.Result(0, xml.encode(), False)
            session.run_command.side_effect = lambda argv, **_: sandbox.Result(
                code if "--filter" in argv else 0, b"  - Example::testSomething", False)
            if blocked:
                with self.assertRaises(RuntimeError):
                    preflight.check(session, details, postgres=True)
            else:
                preflight.check(session, details, postgres=True)
                self.assertEqual(details["sample"]["failed"], 1)
                self.assertEqual(details["status"], "READY")
        self.assertIn("--filter", session.run_command.call_args.args[0])


def wheel_archive():
    """A tiny local wheel avoids contacting an index in the Docker suite."""
    wheel, bundle = io.BytesIO(), io.BytesIO()
    dist = "fixture_dep-1.0.dist-info/"
    with zipfile.ZipFile(wheel, "w") as package:
        package.writestr("fixture_dep.py", "value = 7\n")
        package.writestr(dist + "METADATA", "Metadata-Version: 2.1\nName: fixture-dep\nVersion: 1.0\n")
        package.writestr(dist + "WHEEL", "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n")
        package.writestr(dist + "RECORD", "fixture_dep.py,,\n")
    with tarfile.open(fileobj=bundle, mode="w") as tar:
        item = tarfile.TarInfo("wheels/fixture_dep-1.0-py3-none-any.whl")
        item.size = wheel.tell()
        wheel.seek(0)
        tar.addfile(item, wheel)
    return bundle.getvalue()


def write_tree(root, files):
    git = ["git", "-C", str(root)]
    for name, contents in files.items():
        (root / name).parent.mkdir(exist_ok=True, parents=True)
        (root / name).write_bytes(contents.encode())
    subprocess.run([*git, "init", "-q", "--template="], check=True, env=runner._git_env())
    subprocess.run([*git, "-c", "core.autocrlf=false", "add", "."], check=True, env=runner._git_env())
    return subprocess.check_output([*git, "write-tree"], text=True, env=runner._git_env()).strip()


@unittest.skipUnless(os.getenv("DAVID_DOCKER_TEST") == "1", "requires local Docker")
class EnvironmentDockerTests(unittest.TestCase):
    def test_generated_pytest_command_keeps_individual_subtest_outcomes(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            sha = write_tree(root, {"test_sub.py": """
import unittest
class Example(unittest.TestCase):
    def test_values(self):
        for i in range(3):
            with self.subTest(i=i):
                assert i != 1
"""})
            with runner._snapshot(root, sha, "python") as session:
                version = session.run_command(["python", "-c", "import pytest; print(pytest.__version__)"])
                if int(version.output.split(b".")[0]) < 9:
                    self.skipTest("Requires pytest 9 subtests")
                record = {}
                verification.run_check(session, ["python", "-c", verification.PYTEST_MAIN, "-q",
                                                  "--junitxml={junit}"], 20, record)
                subtests = {k.split("[")[-1]: v for k, v in record["tests"].items() if "[subtest-" in k}
                self.assertEqual(subtests, {"subtest-1]": "passed", "subtest-2]": "failed", "subtest-3]": "passed"})
                self.assertEqual(record["returncode"], 1)

    def test_php_preflight_with_live_postgres(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            sha = write_tree(root, {"sample.php": "<?php echo 'ok';"})
            command = ["php", "-r",
                       """file_put_contents($argv[1], '<testsuite><testcase name="sample"/></testsuite>');""",
                       "{junit}"]
            details = {}
            with patch.object(runner, "checkout", return_value=nullcontext(root)), \
                 runner.prepared_repository("org/app", sha, postgres=True, details=details) as (fresh, _):
                with fresh() as session:
                    preflight.check(session, details, targeted=command, postgres=True)
            self.assertEqual(details["status"], "READY")
            self.assertEqual(details["runtime"], "php")

    def test_automatic_verification_uses_preflight_bundle(self):
        from tests.test_verification import PLAN, PATCH
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            sha = write_tree(root, {
                "requirements.txt": "fixture-dep==1.0\n",
                "calc.py": "value = 3\n",
                "test_existing.py": "import fixture_dep\ndef test_first(): assert fixture_dep.value == 7\n",
            })
            details = {}
            args = SimpleNamespace(runtime="auto", deps="auto", repo="org/app", commit=sha,
                                   no_cache=True, postgres=False)
            plan = replace(PLAN, targeted=None, module=None)
            with patch.object(runner, "checkout", side_effect=lambda *_: nullcontext(root)), \
                 patch.object(pydeps, "resolve", return_value=(wheel_archive(), "hit")), \
                 patch.object(verify, "verification_slot", return_value=nullcontext(None)):
                with runner.agent_session(args.repo, sha, details=details):
                    pass
                path = root / "changes.patch"
                path.write_bytes(PATCH)
                with patch("builtins.print"):
                    ok = verify.repository(args, plan, path, root, expected=details)
                report = json.loads((root / "verification.json").read_text())
                self.assertTrue(ok, report)
                self.assertEqual(report["environment"]["dependencies_sha256"],
                                 details["dependencies_sha256"])

    def test_automatic_preparation_then_clean_agent(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            sha = write_tree(root, {
                "pyproject.toml": '[project]\nname="example"\ndependencies=["fixture-dep==1.0"]\n'
                                  'requires-python=">=3.10"\n',
                "src/example/__init__.py": "from fixture_dep import value\n",
                "test_existing.py": """import example, pathlib, pytest
@pytest.mark.parametrize('n', range(6))
def test_value(n):
    pathlib.Path('marker').touch()
    assert example.value == 7
""",
            })
            details = {}
            with patch.object(runner, "checkout", return_value=nullcontext(root)), patch.object(
                pydeps, "resolve", return_value=(wheel_archive(), "hit")
            ), runner.agent_session("org/repo", sha, details=details) as agent_tools:
                self.assertEqual(details["runtime"], "python")
                self.assertEqual(details["imported"], "example")
                self.assertEqual(details["sample"]["passed"], 3)
                self.assertEqual(agent_tools.get_diff(), "")
                result = agent_tools.call("run_command", {"argv": ["python", "-c",
                    "import example, pathlib; assert not pathlib.Path('marker').exists(); "
                    "assert example.value == 7"]})
                self.assertEqual(result["returncode"], 0, result)

    def test_incompatible_runtime_missing_import_and_empty_suite(self):
        for files, reason in (({".python-version": "3.8"}, "does not satisfy"),
                              ({"test_bug.py": "import missing_fixture_dependency"}, "Test"),
                              ({"example.py": "x = 1"}, "Test")):
            with self.subTest(files=files), TemporaryDirectory() as tmp:
                root = Path(tmp)
                sha = write_tree(root, files)
                with patch.object(runner, "checkout", return_value=nullcontext(root)), \
                     self.assertRaisesRegex(RuntimeError, reason), runner.agent_session("o/r", sha):
                    self.fail("A blocked environment reached the agent")
