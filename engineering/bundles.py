"""Trusted Windows controller for inert, per-revision dependency bundles."""
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tarfile
import tempfile
import threading
import tomllib
from xml.etree import ElementTree

from engineering import environment, pydeps, runner, universal

CACHE = runner.ROOT / "workspace" / "engineering" / "registry"
WORKER = Path(__file__).with_name("registry.py")
MAX = 100 * 1024 * 1024
GUARD = threading.Lock()


def go_items(mod, sums):
    hashes = {}
    for line in sums.splitlines():
        if line.strip():
            name, version, digest = line.split()
            hashes[name, version] = digest
    group = False
    items = []
    for line in mod.splitlines():
        fields = line.partition("//")[0].split()
        if not fields:
            continue
        if fields == ["require", "("]:
            group = True
        elif fields == [")"]:
            group = False
        elif fields[0] == "replace":
            raise ValueError("Go replacements require a vendored or self-contained plan")
        elif group or fields[0] == "require":
            name, version = fields if group else fields[1:]
            if (name, version) not in hashes or (name, version + "/go.mod") not in hashes:
                raise ValueError("Missing go.sum pair for " + name[:100])
            items.append([name, version, hashes[name, version], hashes[name, version + "/go.mod"]])
    return items


def node_items(data):
    if data.get("lockfileVersion") not in (2, 3) or "" not in data["packages"]:
        raise ValueError("Need npm lockfile v2/v3")
    unique = {}
    for path, pkg in data["packages"].items():
        if not path:
            continue
        name = path.split("node_modules/")[-1]
        version = pkg["version"]
        expected = f"https://registry.npmjs.org/{name}/-/{name.split('/')[-1]}-{version}.tgz"
        if pkg.get("resolved") != expected or pkg.get("link") or not pkg.get("integrity", "").startswith("sha512-"):
            raise ValueError("npm requires public registry tarballs pinned by SHA512")
        if expected in unique and unique[expected][-1] != pkg["integrity"]:
            raise ValueError("Conflicting npm integrity")
        unique[expected] = [name, version, pkg["integrity"]]
    return list(unique.values())


def coordinates(runtime, files, blob):
    def read(path):
        return blob(path).decode("utf-8-sig")

    if runtime == "go" and {"go.mod", "go.sum"} <= files and "vendor" not in files:
        return go_items(read("go.mod"), read("go.sum"))
    if runtime == "python" and files.intersection(environment.REQUIREMENTS + ("pyproject.toml", "tox.ini")):
        return pydeps.manifest(files, blob)["requirements"]
    if runtime == "node" and "node_modules" not in files:
        for lock in ("npm-shrinkwrap.json", "package-lock.json"):
            if lock in files:
                return node_items(json.loads(read(lock)))
    if runtime == "rust" and "Cargo.lock" in files and "vendor" not in files:
        items = []
        for pkg in tomllib.loads(read("Cargo.lock"))["package"]:
            if "source" not in pkg:
                continue
            if pkg["source"] != "registry+https://github.com/rust-lang/crates.io-index":
                raise ValueError("Only crates.io packages supported")
            items.append([pkg["name"], pkg["version"], pkg["checksum"]])
        return items
    if runtime == "java":
        if "pom.xml" in files:
            raw = read("pom.xml")
            if "<!DOCTYPE" in raw.upper():
                raise ValueError("Unsupported Maven document")
            root = ElementTree.fromstring(raw)
            return [[d.findtext("{*}" + k, "").strip() for k in ("groupId", "artifactId", "version")]
                    for d in root.findall("./{*}dependencies/{*}dependency")]
        for build in ("build.gradle", "build.gradle.kts"):
            if build in files:
                return [s.split(":") for s in re.findall(
                    r"""(?m)^\s*(?:api|implementation|testImplementation)[\s(]+["']([\w.-]+:[\w.-]+:[\w.-]+)["']""",
                    read(build))]
    if runtime == "cpp" and "CMakeLists.txt" in files:
        items = []
        for alias, spec in re.findall(r"(?is)FetchContent_Declare\s*\(\s*(\w+)\s+([^()]*)\)", read("CMakeLists.txt")):
            match = re.search(r'https://github\.com/(nlohmann/json|google/googletest)/archive/(?:refs/tags/)?v([\d.]+)\.tar\.gz(?:\s|$|")', spec)
            if match:
                if re.search(r"\bURL_(?:HASH|MD5)\b", spec, re.I):
                    from engineering.registry import CPP
                    pin = re.search(r'\bURL_HASH\s+"?SHA256=([0-9a-f]{64})"?(?:\s|$)', spec, re.I)
                    if not pin or pin[1].lower() != CPP.get(match.groups()):
                        raise ValueError("CMake archive hash differs from approved pin")
                items.append([alias, *match.groups()])
        return items
    return []


def invoke(payload, output):
    # Single purpose interface. No shell, host mounts, secrets or user-defined program.
    docker = Path(os.environ["LOCALAPPDATA"]) / "Programs/DockerDesktop/resources/bin/docker.exe"
    args = [str(docker), "run", "--pull=never", "--rm", "--init", "-i", "--network=bridge",
            "--user=10001:10001", "--read-only", "--cap-drop=ALL", "--security-opt=no-new-privileges",
            "--pids-limit=128", "--memory=1g", "--memory-swap=1g", "--cpus=2",
            "--no-healthcheck", "--log-driver=none", "--entrypoint=/usr/local/bin/python",
            *(f"--env={key}=" for var in ("http_proxy", "https_proxy", "all_proxy", "ftp_proxy", "no_proxy")
              for key in (var, var.upper())),
            universal.IMAGES["python"], "-I", "-B", "-c", WORKER.read_text(encoding="utf8")]
    if len(payload) > 256 * 1024:
        raise ValueError("Registry metadata limit")
    result = subprocess.run(args, input=payload, stdout=output, stderr=subprocess.PIPE, timeout=150)
    if result.returncode:
        reason = result.stderr.decode("utf8", "replace").strip().splitlines()
        raise ValueError("Registry unavailable: " + (reason[-1][:180] if reason else "no response"))


def stage(directory, runtime, commit):
    with (directory / "source.tar").open("rb") as stream:
        with tarfile.open(fileobj=stream, mode="r:") as archive:
            files = {m.name.rstrip("/") for m in archive if "/" not in m.name.rstrip("/")
                     and (m.isfile() or m.isdir())}

            def blob(name):
                member = archive.getmember(name)
                if member.size > 2 << 20 or not member.isfile():
                    raise ValueError("Unsupported dependency manifest")
                return archive.extractfile(member).read()

            try:
                items = coordinates(runtime, files, blob)
            except (ValueError, KeyError, AttributeError, TypeError, RecursionError, ElementTree.ParseError) as exc:
                raise ValueError(f"Unsupported {runtime} manifest: {str(exc)[:120]}") from exc
    if not items:
        return None
    if len(items) > 160:
        raise ValueError(f"{runtime} dependency count {len(items)} exceeds limit 160")
    payload = json.dumps(dict(runtime=runtime, items=items), separators=(",", ":")).encode()
    key = hashlib.sha256(WORKER.read_bytes() + commit.encode() + payload).hexdigest()
    with GUARD:
        CACHE.mkdir(parents=True, exist_ok=True)
        if CACHE.resolve() != CACHE:
            raise ValueError("Unsafe bundle cache")
        target = CACHE / (key + ".tar")
        stamp = CACHE / (key + ".sha256")
        if target.resolve() != target or stamp.resolve() != stamp:
            raise ValueError("Unsafe cache entry")
        if not (target.exists() and stamp.exists()):
            used = sum(p.stat().st_size for p in CACHE.glob("*.tar"))
            if shutil.disk_usage(CACHE).free < MAX * 3 or used + MAX > 1024**3:
                raise ValueError("Registry cache storage limit")
            with tempfile.TemporaryDirectory(dir=CACHE) as temp:
                path = Path(temp) / "bundle"
                with path.open("xb") as output:
                    invoke(payload, output)
                if not 0 < path.stat().st_size <= MAX:
                    raise ValueError("Bundle size limit")
                digest = hashlib.sha256(path.read_bytes()).hexdigest()
                check = Path(temp) / "sha256"
                check.write_text(digest, encoding="ascii")
                path.replace(target)
                check.replace(stamp)
        if target.stat().st_size > MAX or stamp.stat().st_size != 64:
            raise ValueError("Invalid cached bundle")
        data = target.read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        if digest != stamp.read_text(encoding="ascii"):
            raise ValueError("Cached bundle integrity mismatch")
        (directory / "deps.tar").write_bytes(data)
        return digest
