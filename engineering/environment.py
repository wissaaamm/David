"""Infer a runtime from pinned, regular files. Never run a checkout to inspect it."""

from dataclasses import dataclass

from engineering.sandbox import IMAGES


REQUIREMENTS = ("requirements.txt", "requirements-test.txt", "requirements-tests.txt",
                "requirements-dev.txt", "test-requirements.txt")
MARKERS = {
    "python": ("pyproject.toml", *REQUIREMENTS, "setup.py", "setup.cfg", "Pipfile",
               "poetry.lock", "uv.lock", "pytest.ini", "tox.ini", ".python-version"),
    "php": ("composer.json", "composer.lock", "phpunit.xml", "phpunit.xml.dist"),
    "node": ("package.json", "package-lock.json", "pnpm-lock.yaml", "yarn.lock"),
    "java": ("pom.xml", "build.gradle", "build.gradle.kts"),
    "go": ("go.mod", "go.work"),
    "rust": ("Cargo.toml", "Cargo.lock"),
    "cpp": ("CMakeLists.txt", "meson.build"),
}
EXTENSIONS = {"python": (".py",), "php": (".php",), "node": (".js", ".mjs", ".ts"),
              "cpp": (".cc", ".cpp", ".cxx"), "java": (".java",), "go": (".go",),
              "rust": (".rs",)}
MANAGERS = {
    "pip": ("pyproject.toml", *REQUIREMENTS, "setup.py", "setup.cfg"),
    "poetry": ("poetry.lock",), "uv": ("uv.lock",), "pipenv": ("Pipfile",),
    "composer": ("composer.json", "composer.lock"),
    "npm": ("package-lock.json",), "pnpm": ("pnpm-lock.yaml",), "yarn": ("yarn.lock",),
    "maven": ("pom.xml",), "gradle": ("build.gradle", "build.gradle.kts"),
    "go": MARKERS["go"], "cargo": MARKERS["rust"],
    "cmake": ("CMakeLists.txt",), "meson": ("meson.build",),
}
PROFILES = ("auto", "none", "pip", "composer", "laravel-database")


@dataclass(frozen=True)
class Selection:
    runtime: str
    profile: str | None
    manifests: list[str]
    managers: list[str]


def validate(repository, runtime, profile):
    if runtime != "auto" and runtime not in IMAGES:
        raise ValueError("Unknown engineering runtime")
    if profile is not None and profile not in PROFILES:
        raise ValueError("Unknown dependency profile")
    if profile == "laravel-database" and repository != "laravel/framework":
        raise ValueError("The Laravel profile requires laravel/framework")
    if profile in ("composer", "laravel-database", "pip"):
        expected = "python" if profile == "pip" else "php"
        if runtime not in (expected, "auto"):
            raise ValueError(f"{profile} requires the {expected} runtime")


def detect(files, repository, runtime="auto", profile="auto"):
    validate(repository, runtime, profile)
    if runtime == "auto":
        matches = [name for name, markers in MARKERS.items() if files.intersection(markers)]
        if not matches:
            matches = [name for name, extensions in EXTENSIONS.items()
                       if any(path.endswith(extensions) for path in files)]
        if len(matches) != 1:
            evidence = ", ".join(matches) or "no recognized root files"
            raise ValueError(f"Cannot select one runtime ({evidence}). Specify --runtime")
        runtime = matches[0]
    if profile == "auto":
        profile = None
        if runtime == "python":
            profile = "pip"
        elif runtime == "php" and "composer.json" in files:
            profile = ("laravel-database" if repository == "laravel/framework"
                       and "composer.lock" not in files else "composer")
    if profile == "none":
        profile = None
    validate(repository, runtime, profile)
    manifests = files.intersection(MARKERS[runtime])
    managers = [name for name, paths in MANAGERS.items() if manifests.intersection(paths)]
    if not managers and "package.json" in manifests:
        managers.append("npm")
    return Selection(runtime, profile, sorted(manifests), managers)
