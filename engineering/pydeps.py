"""Resolve index wheels without project code, then install them only offline."""

import configparser
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import tomllib

from engineering.dependencies import MAX_BUNDLE, _checked
from engineering.environment import REQUIREMENTS
from engineering.sandbox import _container


CACHE = Path(__file__).resolve().parents[1] / "workspace" / "engineering" / "wheels"
COMPAT_CACHE = CACHE.parent / "pytest-compat"
COMPAT_PYTEST = "pytest==8.4.2"
GROUPS = ("test", "tests", "testing", "dev")


def _requirement(value):
    # One named requirement per argument. No pip options, files, URLs or interpolation.
    if (not isinstance(value, str) or len(value) > 512
            or not re.fullmatch(r"""[a-zA-Z0-9][a-zA-Z0-9_.+*!~<>=,;()\[\] '"-]*""", value)):
        raise ValueError("Expected a named PyPI requirement without options, URLs or paths")
    return value


def _tox_dependencies(text):
    """Read only default test dependencies, never tox commands or plugins."""
    config = configparser.ConfigParser(interpolation=None, inline_comment_prefixes=("#",))
    try:
        config.read_string(text)
    except configparser.Error as error:
        raise ValueError("Invalid tox.ini") from error
    seen = set()
    for line in config.get("testenv", "deps", fallback="").splitlines():
        line = line.strip()
        # Allow a single level of static shared dependency lists.
        shared = re.fullmatch(r"\{\[([a-zA-Z0-9_.-]+)\]deps\}", line)
        if shared:
            section = shared[1]
            if section in seen:
                continue
            if not config.has_option(section, "deps"):
                raise ValueError("Missing shared tox dependency list")
            seen.add(section)
            yield from config.get(section, "deps").splitlines()
        else:
            yield line


def manifest(files, blob):
    """Read static Python and test dependencies from pinned project files."""
    inputs, requirements = {}, []

    def read(path):
        raw = blob(path)
        inputs[path] = hashlib.sha256(raw).hexdigest()
        return raw.decode("utf-8-sig")

    def add(group):
        if not isinstance(group, list) or len(requirements) + len(group) > 256:
            raise ValueError("Expected a list of at most 256 Python dependencies in total")
        requirements.extend(_requirement(value) for value in group)

    def minimum_pytest(minimum):
        if not isinstance(minimum, str) or not re.fullmatch(r"\d+(?:\.\d+){0,2}", minimum):
            raise ValueError("Invalid pytest minversion")
        add([f"pytest>={minimum}"])

    project, version = {}, ""
    if "pyproject.toml" in files:
        metadata = tomllib.loads(read("pyproject.toml"))
        project = metadata.get("project", {})
        if not isinstance(project, dict) or not isinstance(project.get("dynamic", []), list):
            raise ValueError("Invalid pyproject.toml project table")
        if "dependencies" in project.get("dynamic", []):
            raise ValueError("Dynamic Python dependencies are unsupported")
        add(project.get("dependencies", []))
        for groups in (project.get("optional-dependencies", {}), metadata.get("dependency-groups", {})):
            if not isinstance(groups, dict):
                raise ValueError("Expected Python dependency groups")
            for name in GROUPS:
                add(groups.get(name, []))
        version = project.get("requires-python", "")
        if not isinstance(version, str) or len(version) > 256:
            raise ValueError("Invalid requires-python constraint")
        tools = metadata.get("tool", {})
        if isinstance(tools, dict) and "poetry" in tools and "dependencies" not in project:
            raise ValueError("Poetry dependency resolution is unsupported")
        pytest = tools.get("pytest", {}) if isinstance(tools, dict) else {}
        if isinstance(pytest, dict) and "pytest.ini" not in files:
            if pytest.keys() - {"ini_options"}:
                # Older pytest silently ignores native TOML settings, including test selection.
                add(["pytest>=9"])
            section = pytest.get("ini_options", pytest)
            if isinstance(section, dict) and "minversion" in section:
                minimum_pytest(section["minversion"])
    if "pytest.ini" in files:
        config = configparser.ConfigParser(interpolation=None)
        try:
            config.read_string(read("pytest.ini"))
        except configparser.Error as error:
            raise ValueError("Invalid pytest.ini") from error
        if config.has_option("pytest", "minversion"):
            minimum_pytest(config.get("pytest", "minversion"))
    if ".python-version" in files:
        pin = read(".python-version").strip()
        if not re.fullmatch(r"\d{1,2}\.\d{1,2}(?:\.\d{1,3})?", pin):
            raise ValueError("Expected a single numeric .python-version")
        version = ",".join(filter(None, (version, "==" + pin + (".*" if pin.count(".") == 1 else ""))))
    for path in (*REQUIREMENTS, "tox.ini"):
        if path in files:
            text = read(path)
            lines = _tox_dependencies(text) if path == "tox.ini" else text.splitlines()
            for line in lines:
                line = line.partition("#")[0].strip()
                if not line:
                    continue
                if line.startswith("-r ") and line[3:].strip() in files.intersection(REQUIREMENTS):
                    continue  # These files are already included exactly once.
                add([line])
    if files.intersection(("Pipfile", "setup.py", "setup.cfg", "poetry.lock", "uv.lock")) and (
        "dependencies" not in project and not files.intersection(REQUIREMENTS)
    ):
        raise ValueError("No supported static Python dependency list. Supply --deps none for a self-contained project")
    return dict(inputs=inputs, requirements=list(dict.fromkeys(requirements)), version=version)


# Parse using the target interpreter's pip, including its platform marker environment.
# The resolver receives only JSON, never a repository, build backend or pip config.
CHECK = """
import json, platform, sys
from pip._vendor.packaging.requirements import Requirement
from pip._vendor.packaging.specifiers import SpecifierSet
data = json.load(sys.stdin)
if platform.python_version() not in SpecifierSet(data["version"]):
    sys.exit("Python " + platform.python_version() + " does not satisfy " + data["version"])
for spec in data["requirements"]:
    if Requirement(spec).url:
        sys.exit("Direct references are not supported")
"""
DOWNLOAD = CHECK + """
import subprocess
subprocess.run([sys.executable, "-I", "-m", "pip", "--isolated", "--no-cache-dir",
                "--disable-pip-version-check", "download", "--no-input", "--progress-bar", "off",
                "--only-binary=:all:", "--index-url", "https://pypi.org/simple",
                "--dest", "/build/wheels", *data["requirements"]], check=True)
"""
INSTALL = """
import pathlib, subprocess, sys
wheels = sorted(str(p) for p in pathlib.Path("/build/wheels").glob("*.whl"))
if wheels:
    subprocess.run([sys.executable, "-I", "-m", "pip", "--isolated", "--no-cache-dir",
                    "--disable-pip-version-check", "install", "--no-index", "--no-deps",
                    "--no-compile", "--target", "/build/packages", *wheels], check=True)
"""


def _download(data, images):
    with _container("python", resolver=True, images=images) as session:
        _checked(session._input(["python", "-I", "-c", DOWNLOAD], data, timeout=210))
        return _checked(session._execute(["tar", "--sort=name", "--mtime=@0", "-C", "/build",
                                          "-cf", "-", "wheels"],
                                         60, subprocess.DEVNULL, limit=MAX_BUNDLE))


def resolve(spec, images, *, refresh=False, cache=CACHE):
    if not spec["requirements"]:
        return None, "unneeded"
    identity = dict(format=1, images=images, manifest=spec)
    key = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
    cache.mkdir(parents=True, exist_ok=True)
    if cache.resolve() != cache or cache.is_symlink():
        raise ValueError("Wheel cache must be local to David")
    target = cache / key
    if not refresh and target.is_file() and not target.is_symlink():
        with target.open("rb") as stream:
            expected, bundle = stream.read(32), stream.read(MAX_BUNDLE + 1)
        if 0 < len(bundle) <= MAX_BUNDLE and hashlib.sha256(bundle).digest() == expected:
            return bundle, "hit"
    bundle = _download(json.dumps(spec).encode(), images)
    # Opaque bytes only on the host. Concurrent readers see a complete file or a miss.
    temp = tempfile.NamedTemporaryFile(dir=cache, delete=False)
    try:
        with temp:
            temp.write(hashlib.sha256(bundle).digest())
            temp.write(bundle)
        os.replace(temp.name, target)
    finally:
        Path(temp.name).unlink(missing_ok=True)
    return bundle, "refreshed" if refresh else "miss"


def compatibility_file(repository, commit, spec, images):
    identity = [repository, commit, spec, images, COMPAT_PYTEST]
    return COMPAT_CACHE / hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()


def compatible(spec):
    # Keep every project constraint. Pip must reject an incompatible pin.
    if len(spec["requirements"]) >= 256:
        raise ValueError("No room for a pytest compatibility constraint")
    return dict(spec, requirements=[*spec["requirements"], COMPAT_PYTEST])


def remember_compatibility(path, digest):
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.parent.resolve() != path.parent:
        raise ValueError("Compatibility cache must be local to David")
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        stream.write(digest.encode("ascii"))
    os.replace(stream.name, path)


def install(session, spec, bundle):
    _checked(session._input(["python", "-I", "-c", CHECK], json.dumps(spec).encode()))
    if bundle is not None:
        _checked(session._input(["tar", "-C", "/build", "-xf", "-", "--no-same-owner",
                                 "--no-same-permissions"], bundle))
        _checked(session.run_command(["python", "-I", "-c", INSTALL], timeout=120))
    session._python_packages()
