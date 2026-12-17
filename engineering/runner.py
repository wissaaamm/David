"""Run a command against a pinned public GitHub commit in a disposable sandbox."""

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path

from engineering.sandbox import IMAGES, image_ids, sandbox
from engineering import dependencies, environment, pydeps, verification
from engineering.tools import AgentTools


ROOT = Path(__file__).resolve().parents[1]
REPOSITORIES = ROOT / "workspace" / "repositories"


def _git_env():
    return {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")} | {
        "GIT_ALLOW_PROTOCOL": "https",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_NO_REPLACE_OBJECTS": "1",
    }


@contextmanager
def _snapshot(directory, commit, runtime, *, postgres=False, **limits):
    # Never check out repository-controlled files or extract the archive on the host.
    command = ["git", "-C", str(directory), "archive", "--format=tar", commit]
    with subprocess.Popen(command, env=_git_env(), stdout=subprocess.PIPE) as git:
        try:
            with sandbox(runtime, git.stdout, postgres=postgres, **limits) as session:
                if git.wait(timeout=15):
                    raise RuntimeError("Git archive failed")
                yield session
        finally:
            if git.poll() is None:
                git.kill()


@contextmanager
def checkout(repository, commit):
    """Fetch one pinned public tree into a temporary bare repository."""
    if not re.fullmatch(r"[\w-]+/[\w.-]+", repository, re.ASCII) or (
        repository.split("/")[1] in {".", ".."}
    ):
        raise ValueError("Expected owner/repository")
    if not re.fullmatch("[0-9a-f]{40}", commit):
        raise ValueError("Expected a full Git commit SHA")
    for directory in (REPOSITORIES.parent, REPOSITORIES):
        directory.mkdir(exist_ok=True)
        if directory.is_symlink() or directory.resolve() != directory:
            raise ValueError("Repository storage must be local to David")

    with tempfile.TemporaryDirectory(dir=REPOSITORIES, prefix="job-") as directory:
        git = ["git", "-C", directory]
        subprocess.run([*git, "init", "--bare", "--quiet", "--template="],
                       env=_git_env(), check=True, timeout=15)
        info = Path(directory) / "info"
        info.mkdir(exist_ok=True)
        # Preserve the exact test tree and blob bytes regardless of checkout filters.
        (info / "attributes").write_bytes(
            b"* -export-ignore -export-subst -text -eol -filter -ident -working-tree-encoding\n"
        )
        subprocess.run([*git, "fetch", "--quiet", "--no-tags", "--no-recurse-submodules",
                        "--depth=1", f"https://github.com/{repository}.git", commit],
                       env=_git_env(), check=True, timeout=120)
        yield directory


def tree_entries(directory, commit, *, recursive=False):
    """Bound Git output before decoding paths. Keep non-files for collision checks."""
    git = ["git", "-C", str(directory)]
    limit = (8 if recursive else 2) * 1024 * 1024
    with subprocess.Popen([*git, "ls-tree", "-rtz" if recursive else "-z", commit], env=_git_env(),
                          stdout=subprocess.PIPE) as process:
        try:
            listing = process.stdout.read(limit + 1)
            if len(listing) > limit or process.wait(timeout=10):
                raise ValueError("Invalid or oversized Git tree")
        finally:
            if process.poll() is None:
                process.kill()
    return {line.split(b"\t", 1)[1].decode("utf-8", "surrogateescape"):
            line.startswith((b"100644 blob ", b"100755 blob "))
            for line in listing.split(b"\0") if line}


def inspect_tree(directory, commit, repository, runtime, profile):
    git = ["git", "-C", str(directory)]
    files = {path for path, regular in tree_entries(directory, commit).items() if regular}
    selection = environment.detect(files, repository, runtime, profile)

    def blob(path):
        obj = f"{commit}:{path}"
        size = int(subprocess.check_output([*git, "cat-file", "-s", obj],
                                           env=_git_env(), timeout=10))
        if size > 1024 * 1024:
            raise ValueError(f"{path} exceeds 1 MiB")
        return subprocess.check_output([*git, "cat-file", "blob", obj], env=_git_env(), timeout=10)

    return selection, blob


def _composer(selection, blob):
    source = json.loads(blob("composer.json"))
    if selection.profile == "laravel-database":
        match = re.search(rb"const VERSION = '([0-9]+\.[0-9]+\.[0-9]+)';",
                          blob("src/Illuminate/Foundation/Application.php"))
        if not match or not isinstance(source, dict):
            raise ValueError("Missing Laravel framework version")
        source["version"] = match[1].decode()
    lock = None
    if "composer.lock" in selection.manifests:
        lock = json.loads(blob("composer.lock"))
        if lock is None:
            raise ValueError("Empty Composer lock")
    return dependencies.resolve(source, lock, selection.profile)


@contextmanager
def prepared_repository(repository, commit, runtime="auto", *, profile="auto", postgres=False,
                        details=None, refresh=False, on_tree=None, probe=None):
    """Fetch once, finish any compatibility retry, then freeze the resolved environment."""
    environment.validate(repository, runtime, profile)
    if details is None:
        details = {}
    with checkout(repository, commit) as directory:
        selection, blob = inspect_tree(directory, commit, repository, runtime, profile)
        runtime, profile = selection.runtime, selection.profile
        details.update(asdict(selection))
        if on_tree is not None:
            on_tree(directory, selection, blob)
        images = image_ids(runtime, postgres)
        details["images"] = images
        bundle = marker = None
        fallback = False
        if profile == "pip":
            original = pydeps.manifest(set(selection.manifests), blob)
            marker = pydeps.compatibility_file(repository, commit, original, images)
            fallback = not refresh and marker.is_file() and not marker.is_symlink()
        elif profile:
            bundle = _composer(selection, blob)

        @contextmanager
        def fresh(**limits):
            with _snapshot(directory, commit, runtime, postgres=postgres, images=images,
                           **limits) as session:
                if profile == "pip":
                    pydeps.install(session, spec, bundle)
                elif bundle is not None:
                    dependencies.install(session, bundle)
                yield session

        while True:
            if profile == "pip":
                spec = pydeps.compatible(original) if fallback else original
                details["requirements"] = len(spec["requirements"])
                bundle, details["wheel_cache"] = pydeps.resolve(spec, images, refresh=refresh)
            digest = hashlib.sha256(bundle).hexdigest() if bundle is not None else None
            details["dependencies_sha256"] = digest
            if fallback:
                details["pytest_constraint"] = pydeps.COMPAT_PYTEST
                if probe is None and marker.read_bytes() != digest.encode("ascii"):
                    raise RuntimeError("Cached pytest bundle changed. Run preflight again")
            if probe is None:
                break
            try:
                with fresh() as session:
                    probe(session)
            except verification.SubtestMismatch as error:
                if profile != "pip" or fallback or not details.get("pytest_version", "").startswith("9."):
                    raise
                details["pytest_retry"] = dict(version=details["pytest_version"], reason=str(error))
                fallback = True
                continue
            if fallback:
                if "pytest==" + details["pytest_version"] != pydeps.COMPAT_PYTEST:
                    raise RuntimeError("The selected pytest compatibility version was not activated")
                pydeps.remember_compatibility(marker, digest)
            elif refresh and marker:
                marker.unlink(missing_ok=True)
            break
        yield fresh, digest


@contextmanager
def repository_session(repository, commit, runtime, *, profile=None, postgres=False):
    if runtime == "auto" and profile is None:
        profile = "auto"
    with prepared_repository(repository, commit, runtime, profile=profile, postgres=postgres) as prepared:
        fresh, _ = prepared
        with fresh() as session:
            yield session


@contextmanager
def preflighted_repository(repository, commit, runtime="auto", *, profile="auto", postgres=False,
                           details=None, refresh=False, targeted=None, planner=None):
    """Freeze the plan and environment once, then create isolated workspaces as needed."""
    from engineering.preflight import check
    if details is None:
        details = {}

    def prepare_tests(directory, selection, blob):
        nonlocal targeted
        if planner is not None:
            targeted = planner(directory, selection, blob).targeted

    def probe(session):
        check(session, details, postgres=postgres, targeted=targeted)

    with prepared_repository(repository, commit, runtime, profile=profile, postgres=postgres,
                             details=details, refresh=refresh, on_tree=prepare_tests, probe=probe) as (fresh, _):
        yield fresh


@contextmanager
def agent_session(repository, commit, runtime="auto", **options):
    """Expose only AgentTools.call to the model, keeping setup and export trusted."""
    with preflighted_repository(repository, commit, runtime, **options) as fresh:
        with fresh() as session:
            yield AgentTools(session)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--deps", choices=environment.PROFILES)
    parser.add_argument("--postgres", action="store_true", help="Attach a private PostgreSQL database")
    parser.add_argument("--patch-out", type=Path, help="Save a text patch to a new host file")
    parser.add_argument("runtime", choices=["auto", *IMAGES])
    parser.add_argument("repository")
    parser.add_argument("commit")
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    if not args.command:
        parser.error("Provide a command to run inside the container")
    try:
        with repository_session(args.repository, args.commit, args.runtime,
                                profile=args.deps, postgres=args.postgres) as session:
            tools = AgentTools(session) if args.patch_out else None
            result = session.run_command(args.command)
            if tools:
                patch = tools.get_diff()
                with args.patch_out.open("xb") as output:
                    output.write(patch.encode("utf-8"))
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        print(f"Sandbox failed: {error}", file=sys.stderr)
        return 1
    sys.stdout.buffer.write(result.output)
    if result.truncated:
        print("\n[output truncated]", file=sys.stderr)
    return result.returncode


if __name__ == "__main__":
    raise SystemExit(main())
