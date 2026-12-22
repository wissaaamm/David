import io
import os
from pathlib import Path
import tarfile
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from engineering import bundles, registry, offline


class RegistryTests(TestCase):
    def test_no_unapproved_destinations_or_redirects(self):
        for host, path in [("localhost", "/a"), ("pypi.org", "//another.host"),
                           ("pypi.org", "/../a"), ("pypi.org", "/a?url=evil")]:
            with self.assertRaises(ValueError):
                registry.fetch(host, path)
        with patch.object(registry.socket, "getaddrinfo", return_value=[(0, 0, 0, 0, ("169.254.169.254", 443))]):
            with self.assertRaisesRegex(ValueError, "nonpublic"):
                registry.fetch("pypi.org", "/simple")
        with patch.object(registry.socket, "getaddrinfo", return_value=[(0, 0, 0, 0, ("8.8.8.8", 443))]), \
                patch.object(registry.socket, "create_connection"), patch.object(registry, "context"), \
                patch.object(registry.http.client, "HTTPSConnection") as client:
            client.return_value.getresponse.return_value.status = 302
            with self.assertRaisesRegex(ValueError, "HTTP 302"):
                registry.fetch("pypi.org", "/simple")
            client.return_value.request.assert_called_once()

    def test_only_the_go_mirror_object_route_is_allowed(self):
        path = "/proxy-golang-org-prod/ab/123-lib-v1.0.0.zip?Expires=123&Signature=signed"
        self.assertEqual(registry.go_object("https://storage.googleapis.com" + path), path)
        for url in ("https://evil.invalid" + path, "http://storage.googleapis.com" + path,
                    "https://storage.googleapis.com/other" + path,
                    "https://storage.googleapis.com" + path.replace("/ab/", "/../"),
                    "https://storage.googleapis.com" + path.replace("ab/", "%2e%2e/")):
            with self.assertRaises(ValueError):
                registry.go_object(url)

    def test_resolver_has_no_mounts_or_dynamic_command(self):
        with patch.dict(os.environ, LOCALAPPDATA="root"), patch.object(bundles.subprocess, "run") as run:
            run.return_value.returncode = 0
            bundles.invoke(b"untrusted-input", io.BytesIO())
            args = run.call_args.args[0]
            for required in ("--user=10001:10001", "--read-only", "--cap-drop=ALL",
                             "--security-opt=no-new-privileges", "--pull=never", "--pids-limit=128"):
                self.assertIn(required, args)
            self.assertFalse(any(a.startswith(("--mount", "-v")) for a in args))
            self.assertTrue(all(a.endswith("=") for a in args if a.startswith("--env")))
            self.assertNotIn("untrusted-input", str(args))
            self.assertEqual(run.call_args.kwargs["input"], b"untrusted-input")

    def test_retry_only_on_transient_transport_errors(self):
        with patch.object(registry, "_read", side_effect=[TimeoutError(), b"ok"]) as read:
            self.assertEqual(registry.fetch("pypi.org", "/simple"), b"ok")
            self.assertEqual(read.call_count, 2)
        with patch.object(registry, "_read", side_effect=ValueError("not found")) as read:
            with self.assertRaises(ValueError):
                registry.fetch("pypi.org", "/simple")
            read.assert_called_once()

    def test_mismatched_cmake_hash_fails_closed(self):
        spec = (b"FetchContent_Declare(json URL https://github.com/nlohmann/json/archive/v3.11.3.tar.gz "
                b"URL_HASH SHA256=" + b"a"*64 + b")")
        with self.assertRaisesRegex(ValueError, "differs"):
            bundles.coordinates("cpp", {"CMakeLists.txt"}, lambda _: spec)

    def test_untrusted_packages_and_wrong_hashes(self):
        with patch.object(registry, "fetch", return_value=b"not the package"):
            for handler, item in [
                (registry.node, ["thing", "1.0.0", "sha512-wrong"]),
                (registry.go, ["example.org/m", "v1.2.3", "h1:bad", "h1:bad"]),
                (registry.rust, ["itoa", "1.0.0", "0"*64]),
                (registry.java, ["org.example", "a", "1.0"]),
                (registry.cpp, ["json", "nlohmann/json", "3.11.3"]),
                (registry.wheels, ["foo @ https://evil.invalid/a.whl"]),
            ]:
                with self.subTest(handler=handler), self.assertRaises(ValueError):
                    handler(item)
        for name in ("../bad", "a/../../etc", "/root", "a\\b"):
            with self.assertRaises(ValueError):
                registry.write_bundle([(name, b"")], io.BytesIO())

    def test_reject_git_and_local_resolution(self):
        with self.assertRaises(ValueError):
            bundles.go_items("require a.b/c v1.0.0", "")
        with self.assertRaises(ValueError):
            bundles.node_items({"lockfileVersion": 3, "packages": {"": {}, "node_modules/x":
                               {"resolved": "file:../x", "version": "1.0.0"}}})
        with self.assertRaises(ValueError):
            bundles.coordinates("rust", {"Cargo.lock"}, lambda _: b'[[package]]\nsource = "git+https://x"')
        with self.assertRaises(ValueError):
            bundles.coordinates("python", {"requirements.txt"}, lambda _: b'--index-url https://private')
        self.assertEqual(bundles.coordinates("go", {"go.mod", "go.sum", "vendor"}, None), [])

    def test_static_coordinates_only(self):
        for runtime, path, data, expected in [
            ("cpp", "CMakeLists.txt", b"FetchContent_Declare(lib URL https://github.com/nlohmann/json/archive/v3.11.3.tar.gz)",
             [["lib", "nlohmann/json", "3.11.3"]]),
            ("java", "build.gradle.kts", b'implementation("org.example:thing:2.5")',
             [["org.example", "thing", "2.5"]]),
            ("python", "requirements.txt", b"requests==2.32.5", ["requests==2.32.5"]),
        ]:
            with self.subTest(runtime=runtime):
                self.assertEqual(bundles.coordinates(runtime, {path}, lambda _: data), expected)

    def test_cache_is_checked_on_replay(self):
        with TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            with tarfile.open(root / "source.tar", "w") as archive:
                data = b"requests==2.32.5\n"
                entry = tarfile.TarInfo("requirements.txt")
                entry.size = len(data)
                archive.addfile(entry, io.BytesIO(data))
            with patch.object(bundles, "CACHE", root/"cache"), patch.object(
                    bundles, "invoke", side_effect=lambda p, out: registry.write_bundle([], out)) as worker:
                session = offline.Snapshot(root)
                session.prepare("a"*40)
                session.prepare("a"*40, session.bundle)
                worker.assert_called_once()
                with self.assertRaisesRegex(ValueError, "changed"):
                    session.prepare("a"*40, "0"*64)
                next(bundles.CACHE.glob("*.tar")).write_bytes(b"changed")
                with self.assertRaisesRegex(ValueError, "integrity"):
                    session.prepare("a"*40)
