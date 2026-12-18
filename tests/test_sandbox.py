import io
import os
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from engineering import runner, sandbox


class SandboxTests(unittest.TestCase):
    def test_policy_for_every_runtime(self):
        for image in sandbox.IMAGES.values():
            args = sandbox._launch("example", image)
            self.assertEqual(args[-3:], [image, "/bin/sleep", "300"])
            self.assertEqual(args[args.index("--user") + 1], "10001:10001")
            for flag in ("--network=none", "--read-only", "--cap-drop=ALL",
                         "--security-opt=no-new-privileges", "--pids-limit=128",
                         "--memory=2g", "--memory-swap=2g", "--cpus=2", "--pull=never"):
                self.assertIn(flag, args)
            self.assertFalse(set(args) & {"--privileged", "--entrypoint", "-v", "--mount"})

    def test_validation_before_fetch(self):
        for repo, sha, runtime in [
            ("../x", "a"*40, "python"), ("org/..", "a"*40, "python"),
            ("org/x", "HEAD", "python"), ("org/x", "a"*40, "--privileged"),
        ]:
            with self.assertRaises(ValueError), runner.repository_session(repo, sha, runtime):
                self.fail()

    @patch("engineering.sandbox.subprocess.run")
    @patch.object(sandbox.Session, "_execute", return_value=sandbox.Result(1, b"bad", False))
    def test_failed_import_removes_container(self, execute, run):
        with self.assertRaisesRegex(RuntimeError, "import failed"), sandbox.sandbox("go", None):
            self.fail()
        launch, cleanup = [call.args[0] for call in run.call_args_list]
        self.assertEqual(cleanup[-3:], ["rm", "--force", launch[launch.index("--name")+1]])

    def test_invalid_commands(self):
        session = sandbox.Session([], "test", 0)
        for command in ("sh", [], ["a\0b"], [123]):
            with self.assertRaises(ValueError):
                session.run_command(command)
        with self.assertRaises(ValueError):
            session.run_command(["id"], timeout=301)


@unittest.skipUnless(os.getenv("DAVID_DOCKER_TEST") == "1", "requires local Docker")
class DockerTests(unittest.TestCase):
    def test_native_library_loads_from_disposable_build_directory(self):
        with tempfile.TemporaryFile() as stream:
            with tarfile.open(fileobj=stream, mode="w"):
                pass
            stream.seek(0)
            with sandbox.sandbox("python", stream) as session:
                compile_result = session.run_command(["sh", "-ec", """
                    printf 'int sample(void) { return 7; }\n' > /build/sample.c
                    cc -shared -fPIC /build/sample.c -o /build/sample.so
                """])
                self.assertEqual(compile_result.returncode, 0, compile_result.output)
                check = session.run_command(["python", "-c", """
import ctypes, os
assert ctypes.CDLL('/build/sample.so').sample() == 7
assert os.statvfs('/workspace').f_flag & os.ST_NOEXEC
assert os.statvfs('/tmp').f_flag & os.ST_NOEXEC
"""])
                self.assertEqual(check.returncode, 0, check.output)

    def test_runtime_matrix(self):
        with tempfile.TemporaryFile() as stream:
            with tarfile.open(fileobj=stream, mode="w") as archive:
                fixture = tarfile.TarInfo("fixture")
                fixture.size = 2
                archive.addfile(fixture, io.BytesIO(b"ok"))
            for runtime in sandbox.IMAGES:
                stream.seek(0)
                with self.subTest(runtime=runtime), sandbox.sandbox(runtime, stream) as session:
                    result = session.run_command(["sh", "-ec", """
                        test "$(id -u):$(id -g)" = 10001:10001
                        test "$(cat fixture)" = ok
                        echo edited > fixture
                        test ! -e /var/run/docker.sock
                        test ! -w /etc
                    """])
                    self.assertEqual(result.returncode, 0, result.output)

    def test_isolation(self):
        with tempfile.TemporaryDirectory() as path:
            def git(*args):
                return subprocess.check_output(["git", "-C", path, *args], env=runner._git_env())

            git("init", "--quiet", "--template=")
            file = Path(path) / "fixture"
            file.write_bytes(b"pinned")
            git("add", "fixture")
            git("-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                "commit", "-qm", "fixture")
            sha = git("rev-parse", "HEAD").decode().strip()
            file.write_bytes(b"host")
            with patch.dict(os.environ, DAVID_PRIVATE_TEST="private"), runner._snapshot(
                path, sha, "python"
            ) as session:
                check = session.run_command(["python", "-c", """
import os
from pathlib import Path
assert os.getuid() == os.getgid() == 10001
assert Path.cwd() == Path('/workspace')
assert Path('fixture').read_bytes() == b'pinned'
assert not Path('.git').exists() and not Path('/var/run/docker.sock').exists()
assert 'DAVID_PRIVATE_TEST' not in os.environ
assert os.listdir('/sys/class/net') == ['lo']
assert os.statvfs('/').f_flag & os.ST_RDONLY
cgroup = Path('/sys/fs/cgroup')
if (cgroup / 'cgroup.controllers').exists():
    assert int((cgroup / 'memory.max').read_text()) == 2**31
    assert int((cgroup / 'pids.max').read_text()) == 128
    quota, period = map(int, (cgroup / 'cpu.max').read_text().split())
    assert quota == 2 * period
status = Path('/proc/self/status').read_text()
assert 'NoNewPrivs:\\t1' in status and 'CapEff:\\t0000000000000000' in status
Path('fixture').write_bytes(b'changed')
"""])
                self.assertEqual(check.returncode, 0, check.output)
                self.assertEqual(session.run_command(["cat", "fixture"]).output, b"changed")
                self.assertEqual(file.read_bytes(), b"host")
                self.assertEqual(session.run_command(["false"]).returncode, 1)
                output = session.run_command(["head", "-c", "1100000", "/dev/zero"])
                self.assertTrue(output.truncated)
                self.assertEqual(len(output.output), sandbox.MAX_OUTPUT)
                with self.assertRaises(subprocess.TimeoutExpired):
                    session.run_command(["sleep", "10"], timeout=1)
                with self.assertRaises(RuntimeError):
                    session.run_command(["id"])
            with runner._snapshot(path, sha, "python") as fresh:
                self.assertEqual(fresh.run_command(["cat", "fixture"]).output, b"pinned")


if __name__ == "__main__":
    unittest.main()
