"""Controller-only Composer preparation. No agent commands run in the resolver."""

import json
import re
import subprocess

from engineering.sandbox import _container


PROFILES = ("composer", "laravel-database")
LARAVEL_DEV = ("phpunit/phpunit", "mockery/mockery", "orchestra/testbench-core",
               "fakerphp/faker", "symfony/cache")
COMPOSER = ["composer", "--no-plugins", "--no-scripts", "--no-interaction", "--no-ansi"]
MAX_BUNDLE = 96 * 1024 * 1024


def _manifest(source, profile):
    if profile not in PROFILES or not isinstance(source, dict):
        raise ValueError("Invalid dependency profile or composer.json")
    if "repositories" in source:
        raise ValueError("Only default Packagist repositories are supported")
    manifest = {"config": {"allow-plugins": False, "source-fallback": False,
                           "notify-on-install": False},
                "prefer-stable": True}
    for section in ("require", "require-dev", "replace", "provide", "conflict"):
        values = source.get(section, {})
        if not isinstance(values, dict) or len(values) > 500:
            raise ValueError(f"Invalid Composer {section}")
        for name, constraint in values.items():
            if (not re.fullmatch(r"[a-z0-9_.-]+(?:/[a-z0-9_.-]+)?", name)
                    or not isinstance(constraint, str) or len(constraint) > 512):
                raise ValueError("Invalid Composer requirement")
        if values:
            manifest[section] = values
    name = source.get("name", "david/project")
    if not isinstance(name, str) or not re.fullmatch(r"[a-z0-9_.-]+/[a-z0-9_.-]+", name):
        raise ValueError("Invalid Composer project name")
    manifest["name"] = name
    if profile == "laravel-database":
        dev = source.get("require-dev", {})
        if name != "laravel/framework" or not all(k in dev for k in LARAVEL_DEV):
            raise ValueError("Expected the Laravel framework development manifest")
        manifest["require-dev"] = {key: dev[key] for key in LARAVEL_DEV}
        manifest["version"] = source["version"]
    return manifest


def _checked(result):
    if result.truncated or result.returncode:
        raise RuntimeError(f"Dependency preparation failed: {result.output[-2000:]!r}")
    return result.output


def _validate_lock(lock):
    if not isinstance(lock, dict) or not isinstance(lock.get("packages"), list):
        raise ValueError("Invalid composer.lock")
    for section in ("packages", "packages-dev"):
        packages = lock.get(section, [])
        if not isinstance(packages, list):
            raise ValueError("Invalid Composer packages")
        for package in packages:
            if not isinstance(package, dict):
                raise ValueError("Invalid locked package")
            package.pop("source", None)
            package.pop("notification-url", None)
            package.pop("transport-options", None)
            if package.get("type") == "metapackage" and "dist" not in package:
                continue
            dist = package.get("dist")
            if (not isinstance(dist, dict) or dist.get("type") != "zip"
                    or not re.fullmatch(r"https://api\.github\.com/repos/[\w.-]+/[\w.-]+/zipball/[a-fA-F0-9]{40}",
                                        str(dist.get("url", "")), re.ASCII)):
                raise ValueError("Expected a commit-pinned GitHub distribution archive")
            # Keep only dist downloads, even if the upstream lock offers a VCS fallback.
            dist.pop("mirrors", None)


def resolve(source, lock, profile):
    manifest = _manifest(source, profile)
    if lock is not None:
        if profile != "composer":
            raise ValueError("Use the composer profile for locked projects")
        _validate_lock(lock)
    with _container("php", resolver=True) as resolver:
        def write(name, value):
            _checked(resolver._input(["tee", name], json.dumps(value).encode()))

        write("composer.json", manifest)
        if lock is None:
            _checked(resolver.run_command([*COMPOSER, "update", "--no-install",
                                           "--no-audit", "--no-progress"], timeout=120))
            lock = json.loads(_checked(resolver.run_command(["cat", "composer.lock"])))
            _validate_lock(lock)
        write("composer.lock", lock)
        _checked(resolver.run_command([*COMPOSER, "install", "--prefer-dist", "--no-progress",
                                       "--no-autoloader"], timeout=220))
        return _checked(resolver._execute(["tar", "-czf", "-", "vendor"], 60,
                                         subprocess.DEVNULL, limit=MAX_BUNDLE))


def install(session, bundle):
    _checked(session.run_command(["sh", "-ec", "test ! -e vendor && test ! -L vendor"]))
    _checked(session._input(["tar", "-xzf", "-", "--no-same-owner",
                             "--no-same-permissions"], bundle))
    _checked(session.run_command(["env", "COMPOSER_DISABLE_NETWORK=1", *COMPOSER,
                                  "dump-autoload", "--dev"]))
