"""Trusted, mount-free registry worker. Input is JSON, output is an inert tar stream."""
import base64
import hashlib
import hmac
import http.client
import io
import ipaddress
import json
import re
import signal
import socket
import ssl
import sys
import tarfile
import threading
import zipfile
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlsplit

HOSTS = {"proxy.golang.org", "registry.npmjs.org", "static.crates.io",
         "repo.maven.apache.org", "codeload.github.com", "pypi.org", "files.pythonhosted.org"}
LIMIT = 96 * 1024 * 1024
lock = threading.Lock()
remaining = LIMIT
context = ssl.create_default_context()


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def go_object(location):
    """Recognize only the Go mirror's signed, short-lived public ZIP object route."""
    url = urlsplit(location)
    require(url.scheme == "https" and url.netloc == "storage.googleapis.com" and not url.fragment
            and re.fullmatch(r"/proxy-golang-org-prod/[a-zA-Z0-9._!+@/:~-]{1,800}\.zip", url.path)
            and not set(url.path.split("/")) & {".", ".."}
            and re.fullmatch(r"[a-zA-Z0-9%_&=+~./-]{1,3000}", url.query)
            and re.search(r"(?:^|&)(?:X-Goog-)?Signature=[^&]+", url.query), "unapproved Go mirror object")
    return url.path + "?" + url.query


def fetch(host, path, limit=32 * 1024 * 1024):
    """Connect to the checked IP with the original TLS name. No ambient proxy or netrc."""
    require(host in HOSTS and path.startswith("/") and not path.startswith("//")
            and not set(path.split("/")) & {".", ".."}
            and re.fullmatch(r"/[a-zA-Z0-9!@_+.,~/-]{1,600}", path), "invalid registry route")
    try:
        return _read(host, path, limit)
    except (TimeoutError, ConnectionResetError, http.client.RemoteDisconnected):
        # One retry under the same worker deadline. Protocol and integrity errors are final.
        return _read(host, path, limit)


def _read(host, path, limit):
    global remaining
    ip = socket.getaddrinfo(host, 443, socket.AF_INET, socket.SOCK_STREAM)[0][4][0]
    addr = ipaddress.ip_address(ip)
    require(addr.is_global and not addr.is_multicast, "nonpublic registry address")
    conn = http.client.HTTPSConnection(host, timeout=15, context=context)
    try:
        with socket.create_connection((ip, 443), timeout=15) as sock:
            conn.sock = context.wrap_socket(sock, server_hostname=host)
            conn.request("GET", path, headers={"User-Agent": "David-offline-bundle/1"})
            response = conn.getresponse()
            if response.status == 302 and host == "proxy.golang.org" and path.endswith(".zip"):
                return _read("storage.googleapis.com", go_object(response.getheader("Location", "")), limit)
            require(response.status == 200, f"{host} HTTP {response.status}")
            data = response.read(limit + 1)
            with lock:
                remaining -= len(data)
                require(remaining >= 0 and 0 < len(data) <= limit, "registry size limit")
            return data
    finally:
        conn.close()


def checked(data, digest):
    require(re.fullmatch("[a-f0-9]{64}", digest)
            and hmac.compare_digest(hashlib.sha256(data).hexdigest(), digest), "SHA256 mismatch")
    return data


def go_hash(files):
    digest = hashlib.sha256()
    for name, data in files:
        require("\n" not in name, "invalid Go entry")
        digest.update(f"{hashlib.sha256(data).hexdigest()}  {name}\n".encode())
    return "h1:" + base64.b64encode(digest.digest()).decode()


def go(item):
    name, version, checksum, modsum = item
    require(re.fullmatch(r"[a-zA-Z0-9._-]+(?:/[a-zA-Z0-9._~-]+)*", name)
            and re.fullmatch(r"v\d+\.\d+\.\d+[-a-zA-Z0-9.+]*", version), "invalid Go coordinate")
    path = re.sub("[A-Z]", lambda m: "!" + m[0].lower(), name + "/@v/" + version)
    prefix = "go/" + path
    mod = fetch("proxy.golang.org", "/" + path + ".mod", 1024 * 1024)
    require(go_hash([("go.mod", mod)]) == modsum, f"Go mod mismatch {name}")
    data = fetch("proxy.golang.org", "/" + path + ".zip", 48 << 20)
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        entries = sorted(z.namelist())
        require(len(entries) <= 20000 and sum(f.file_size for f in z.infolist()) <= LIMIT,
                "Go ZIP expansion limit: " + name)
        require(len(entries) == len(set(entries)) and
                all(n.startswith(name + "@" + version + "/") for n in entries), "invalid Go zip " + name)
        require(go_hash((n, z.read(n)) for n in entries) == checksum, f"Go zip mismatch {name}")
    info = json.loads(fetch("proxy.golang.org", "/" + path + ".info", 65536))
    require(info["Version"] == version, "Go version mismatch")
    return [(prefix + ".mod", mod), (prefix + ".zip", data),
            (prefix + ".ziphash", checksum.encode()), (prefix + ".info", json.dumps(info).encode())]


def node(item):
    name, version, integrity = item
    require(re.fullmatch(r"(?:@[\w.-]+/)?[\w.-]+", name, re.ASCII)
            and re.fullmatch(r"\d+\.\d+\.\d+[-\w.+]*", version, re.ASCII), "invalid npm coordinate")
    data = fetch("registry.npmjs.org", f"/{name}/-/{name.split('/')[-1]}-{version}.tgz")
    digest = hashlib.sha512(data)
    require(integrity == "sha512-" + base64.b64encode(digest.digest()).decode(), "npm integrity mismatch")
    return [("npm/" + digest.hexdigest() + ".tgz", data)]


def rust(item):
    name, version, checksum = item
    require(re.fullmatch(r"[a-zA-Z0-9_-]+", name)
            and re.fullmatch(r"\d+\.\d+\.\d+[-\w.+]*", version, re.ASCII), "invalid crate")
    key = name + "-" + version
    data = fetch("static.crates.io", f"/crates/{name}/{key}.crate")
    return [(f"rust/{key}.crate", checked(data, checksum)),
            (f"rust/{key}.json", json.dumps({"package": checksum, "files": {}}).encode())]


def java(item):
    group, name, version = item
    require(all(re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", s) for s in item), "invalid Maven coordinate")
    path = f"/maven2/{group.replace('.', '/')}/{name}/{version}/{name}-{version}.jar"
    host = "repo.maven.apache.org"
    digest = fetch(host, path + ".sha256", 1024).decode().strip().lower()
    return [(f"java/{group}-{name}-{version}.jar", checked(fetch(host, path), digest))]


# Pinned upstream source archives from Conan Center recipe checksums.
CPP = {
    ("nlohmann/json", "3.11.3"): "0d8ef5af7f9794e3263480193c491549b2ba6cc74bb018906202ada498a79406",
    ("nlohmann/json", "3.12.0"): "4b92eb0c06d10683f7447ce9406cb97cd4b453be18d7279320f7b2f025c10187",
    ("google/googletest", "1.18.0"): "6e3191c1455468b3fc35a417fb565c1c5071aee1b7e7f85e30cf48a98d37d8b5",
}


def cpp(item):
    alias, repo, version = item
    require(re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", alias) and (repo, version) in CPP,
            "unapproved CMake dependency")
    data = fetch("codeload.github.com", f"/{repo}/tar.gz/refs/tags/v{version}")
    return [(f"cpp/{alias.upper()}.tgz", checked(data, CPP[repo, version]))]


def wheels(requests):
    """Resolve binary wheels only. Never invoke a build backend or run package code."""
    from email.parser import BytesParser
    from importlib import metadata
    from packaging.requirements import Requirement
    from packaging.tags import sys_tags
    from packaging.utils import canonicalize_name, parse_wheel_filename
    from packaging.version import Version
    tags = set(sys_tags())
    installed = {canonicalize_name(d.name): Version(d.version) for d in metadata.distributions()}
    pending = [(s, "") for s in requests]
    seen, selected, results = set(), {}, []
    while pending:
        require(len(pending) <= 2048 and len(selected) <= 48, "wheel limit")
        line, extra = pending.pop(0)
        if (line, extra) in seen:
            continue
        seen.add((line, extra))
        req = Requirement(line)
        require(not req.url, "direct wheel references forbidden")
        if req.marker and not req.marker.evaluate({"extra": extra}):
            continue
        name = canonicalize_name(req.name)
        if name in installed:
            require(installed[name] in req.specifier and not req.extras, "base image version conflict " + name)
            continue
        if name not in selected:
            index = json.loads(fetch("pypi.org", f"/pypi/{name}/json", 8 << 20))
            choices = []
            for release in index["releases"].values():
                for f in release:
                    if f["packagetype"] != "bdist_wheel" or f["yanked"]:
                        continue
                    try:
                        project, version, _, supported = parse_wheel_filename(f["filename"])
                    except ValueError:
                        continue
                    if project == name and version in req.specifier and tags.intersection(supported):
                        choices.append((version, f["filename"], f))
            require(choices, "no compatible wheel " + name)
            version, filename, f = max(choices, key=lambda c: c[:2])
            url = urlsplit(f["url"])
            require(url.netloc == "files.pythonhosted.org" and url.scheme == "https"
                    and url.path.endswith("/" + filename) and url.path.startswith("/packages/"), "wheel host")
            data = checked(fetch(url.netloc, url.path), f["digests"]["sha256"])
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                entry, = [e for e in z.infolist() if e.filename.endswith(".dist-info/METADATA")]
                require(entry.file_size < 2 << 20, "wheel metadata limit")
                meta = BytesParser().parsebytes(z.read(entry))
            require(canonicalize_name(meta["Name"]) == name and Version(meta["Version"]) == version,
                    "wheel metadata mismatch")
            selected[name] = version, meta.get_all("Requires-Dist", [])
            results.append(("python/" + filename, data))
        version, deps = selected[name]
        require(version in req.specifier, "conflicting requirements " + name)
        pending.extend((d, e) for d in deps for e in sorted(req.extras | {""}))
    return results


def resolve(request):
    runtime, items = request["runtime"], request["items"]
    require(isinstance(items, list) and 0 < len(items) <= 160, "coordinate limit")
    if runtime == "python":
        return wheels(items)
    handler = {"go": go, "node": node, "rust": rust, "java": java, "cpp": cpp}[runtime]
    with ThreadPoolExecutor(max_workers=6) as pool:
        try:
            return [file for group in pool.map(handler, items) for file in group]
        finally:
            pool.shutdown(wait=False, cancel_futures=True)


def write_bundle(files, stream):
    with tarfile.open(fileobj=stream, mode="w|") as archive:
        seen = set()
        for name, data in files:
            require(re.fullmatch(r"[A-Za-z0-9_!@+~-][A-Za-z0-9_!@+~./-]*", name)
                    and not set(name.split("/")) & {"", ".", ".."} and name not in seen, "unsafe bundle entry")
            seen.add(name)
            entry = tarfile.TarInfo(name)
            entry.size = len(data)
            archive.addfile(entry, io.BytesIO(data))


if __name__ == "__main__":
    signal.alarm(140)
    try:
        write_bundle(resolve(json.loads(sys.stdin.buffer.read(256 * 1024))), sys.stdout.buffer)
    except Exception as exc:
        print(type(exc).__name__, str(exc)[:160] if type(exc) is ValueError else "", file=sys.stderr)
        sys.exit(1)
