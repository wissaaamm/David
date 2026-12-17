import io
import os
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from engineering import dependencies, runner
from engineering.sandbox import Result, sandbox
from engineering.tools import AgentTools, _change, _path


class ToolTests(unittest.TestCase):
    def test_invalid_paths_and_dispatch(self):
        for path in ("", "/etc/a", "../x", "x/../y", "a\\b", ".git/config",
                     "vendor/a", "D:/abc", "x//y", "x\0"):
            with self.assertRaises(ValueError):
                _path(path)
        with patch("engineering.tools._tree", return_value={}):
            tools = AgentTools(Mock())
            with self.assertRaises(ValueError):
                tools.call("_execute", {})

    def test_fail_closed(self):
        for path, old, new in [("link", None, ("120000", b"file")),
                               ("binary", ("100644", b"\x00"), None)]:
            with self.assertRaises(ValueError):
                list(_change(path, old, new))

    def test_profiles(self):
        source = {"require": {"php": "^8.3"}, "scripts": {"pre-install-cmd": "bad"},
                  "config": {"allow-plugins": True}, "extra": {"a": "b"}}
        manifest = dependencies._manifest(source, "composer")
        self.assertNotIn("scripts", manifest)
        self.assertNotIn("extra", manifest)
        self.assertFalse(manifest["config"]["allow-plugins"])
        with self.assertRaises(ValueError):
            dependencies._manifest({"repositories": []}, "composer")
        with self.assertRaises(ValueError), runner.repository_session(
            "org/repo", "a"*40, "node", profile="composer"
        ):
            self.fail()

    def test_locked_packages(self):
        dist = {"url": "https://api.github.com/repos/org/pkg/zipball/" + "a"*40,
                "type": "zip", "mirrors": ["bad"]}
        package = {"dist": dist, "source": {"url": "bad"}}
        lock = {"packages": [package]}
        dependencies._validate_lock(lock)
        self.assertNotIn("source", package)
        self.assertNotIn("mirrors", dist)
        for url in ("http://localhost/", "file:///etc", "https://example.com/a"):
            dist["url"] = url
            with self.assertRaises(ValueError):
                dependencies._validate_lock(lock)

    @patch("engineering.dependencies._container")
    def test_locked_install_skips_update_and_rejects_failure(self, container):
        session = container.return_value.__enter__.return_value
        session._input.return_value = Result(0, b"", False)
        session.run_command.return_value = Result(1, b"failed", False)
        with self.assertRaisesRegex(RuntimeError, "failed"):
            dependencies.resolve({}, {"packages": []}, "composer")
        container.assert_called_once_with("php", resolver=True)
        command = session.run_command.call_args.args[0]
        self.assertIn("install", command)
        self.assertIn("--no-scripts", command)
        self.assertIn("--no-plugins", command)
        session._execute.assert_not_called()


@unittest.skipUnless(os.getenv("DAVID_DOCKER_TEST") == "1", "requires local Docker")
class LiveTools(unittest.TestCase):
    def test_patch_applies(self):
        files = {"one.txt": b"first\nlast", "old.txt": b"obsolete\n", "vendor/lib": b"ignored"}
        with tempfile.TemporaryFile() as stream, tempfile.TemporaryDirectory() as path:
            root = Path(path)
            with tarfile.open(fileobj=stream, mode="w") as archive:
                for name, content in files.items():
                    info = tarfile.TarInfo(name)
                    if name == "one.txt":
                        info.mode = 0o755
                    info.size = len(content)
                    archive.addfile(info, io.BytesIO(content))
                    (root/name).parent.mkdir(exist_ok=True)
                    (root/name).write_bytes(content)
            stream.seek(0)
            with sandbox("python", stream) as session:
                agent = AgentTools(session)
                self.assertEqual(agent.list_files()["total"], 2)
                self.assertEqual(agent.read_file("one.txt", 2), "last")
                with self.assertRaises(ValueError):
                    agent.edit_file("one.txt", "new", expected="stale")
                agent.call("edit_file", {"path": "one.txt", "content": "updated"})
                agent.edit_file("new dir/file.txt", "added\n")
                cmd = "rm old.txt; echo more >> vendor/lib; ln -s /tmp link"
                self.assertEqual(agent.run_command(["sh", "-ec", cmd])["returncode"], 0)
                with self.assertRaises(RuntimeError):
                    agent.edit_file("link/test", "x")
                with self.assertRaises(ValueError):
                    agent.get_diff()
                agent.run_command(["unlink", "link"])
                diff = agent.get_diff()
            self.assertNotIn("vendor/", diff)
            self.assertNotIn("old mode", diff)
            subprocess.run(["git", "apply", "-"], cwd=root, input=diff.encode(),
                           check=True, env=runner._git_env())
            self.assertFalse((root/"old.txt").exists())
            self.assertEqual((root/"one.txt").read_bytes(), b"updated")
            self.assertEqual((root/"new dir/file.txt").read_bytes(), b"added\n")
