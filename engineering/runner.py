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
from pathlib import Path

from engineering.sandbox import IMAGES, sandbox
from engineering import dependencies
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
def prepared_repository(repository, commit, runtime, *, profile=None, postgres=False):
    """Fetch and resolve once, then open independent sessions over identical inputs."""
    if not re.fullmatch(r"[\w-]+/[\w.-]+", repository, re.ASCII) or (
        repository.split("/")[1] in {".", ".."}
    ):
        raise ValueError("Expected owner/repository")
    if not re.fullmatch("[0-9a-f]{40}", commit):
        raise ValueError("Expected a full Git commit SHA")
    if runtime not in IMAGES:
        raise ValueError("Unknown engineering runtime")
    if profile is not None and (runtime != "php" or profile not in dependencies.PROFILES):
        raise ValueError("Dependency profiles currently require PHP")
    if profile == "laravel-database" and repository != "laravel/framework":
        raise ValueError("The Laravel profile requires laravel/framework")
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
        bundle = None
        if profile:
            def blob(path):
                obj = f"{commit}:{path}"
                size = int(subprocess.check_output([*git, "cat-file", "-s", obj],
                                                   env=_git_env(), timeout=10))
                if size > 1024 * 1024:
                    raise ValueError(f"{path} exceeds 1 MiB")
                return subprocess.check_output([*git, "cat-file", "blob", obj],
                                                env=_git_env(), timeout=10)

            locked = subprocess.check_output([*git, "ls-tree", commit, "--", "composer.lock"],
                                             env=_git_env(), timeout=10)
            source = json.loads(blob("composer.json"))
            if profile == "laravel-database":
                match = re.search(rb"const VERSION = '([0-9]+\.[0-9]+\.[0-9]+)';",
                                  blob("src/Illuminate/Foundation/Application.php"))
                if not match or not isinstance(source, dict):
                    raise ValueError("Missing Laravel framework version")
                source["version"] = match[1].decode()
            lock = json.loads(blob("composer.lock")) if locked else None
            if locked and lock is None:
                raise ValueError("Empty Composer lock")
            bundle = dependencies.resolve(source, lock, profile)

        @contextmanager
        def fresh(**limits):
            with _snapshot(directory, commit, runtime, postgres=postgres, **limits) as session:
                if bundle is not None:
                    dependencies.install(session, bundle)
                yield session

        yield fresh, hashlib.sha256(bundle).hexdigest() if bundle is not None else None


@contextmanager
def repository_session(repository, commit, runtime, *, profile=None, postgres=False):
    with prepared_repository(repository, commit, runtime, profile=profile, postgres=postgres) as prepared:
        fresh, _ = prepared
        with fresh() as session:
            yield session


@contextmanager
def agent_session(repository, commit, runtime, *, profile=None, postgres=False):
    """Expose only AgentTools.call to the model, keeping setup and export trusted."""
    with repository_session(repository, commit, runtime, profile=profile, postgres=postgres) as session:
        yield AgentTools(session)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--deps", choices=dependencies.PROFILES)
    parser.add_argument("--postgres", action="store_true", help="Attach a private PostgreSQL database")
    parser.add_argument("--patch-out", type=Path, help="Save a text patch to a new host file")
    parser.add_argument("runtime", choices=IMAGES)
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
