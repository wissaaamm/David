"""Run a command against a pinned public GitHub commit in a disposable sandbox."""

import argparse
import os
import re
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path

from engineering.sandbox import IMAGES, sandbox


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
def _snapshot(directory, commit, runtime):
    # Never check out repository-controlled files or extract the archive on the host.
    command = ["git", "-C", str(directory), "archive", "--format=tar", commit]
    with subprocess.Popen(command, env=_git_env(), stdout=subprocess.PIPE) as git:
        try:
            with sandbox(runtime, git.stdout) as session:
                if git.wait(timeout=15):
                    raise RuntimeError("Git archive failed")
                yield session
        finally:
            if git.poll() is None:
                git.kill()


@contextmanager
def repository_session(repository, commit, runtime):
    if not re.fullmatch(r"[\w-]+/[\w.-]+", repository, re.ASCII) or (
        repository.split("/")[1] in {".", ".."}
    ):
        raise ValueError("Expected owner/repository")
    if not re.fullmatch("[0-9a-f]{40}", commit):
        raise ValueError("Expected a full Git commit SHA")
    if runtime not in IMAGES:
        raise ValueError("Unknown engineering runtime")
    for directory in (REPOSITORIES.parent, REPOSITORIES):
        directory.mkdir(exist_ok=True)
        if directory.is_symlink() or directory.resolve() != directory:
            raise ValueError("Repository storage must be local to David")

    with tempfile.TemporaryDirectory(dir=REPOSITORIES, prefix="job-") as directory:
        git = ["git", "-C", directory]
        subprocess.run([*git, "init", "--bare", "--quiet", "--template="],
                       env=_git_env(), check=True, timeout=15)
        subprocess.run([*git, "fetch", "--quiet", "--no-tags", "--no-recurse-submodules",
                        "--depth=1", f"https://github.com/{repository}.git", commit],
                       env=_git_env(), check=True, timeout=120)
        with _snapshot(directory, commit, runtime) as session:
            yield session


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("runtime", choices=IMAGES)
    parser.add_argument("repository")
    parser.add_argument("commit")
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    if not args.command:
        parser.error("Provide a command to run inside the container")
    try:
        with repository_session(args.repository, args.commit, args.runtime) as session:
            result = session.run_command(args.command)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        print(f"Sandbox failed: {error}", file=sys.stderr)
        return 1
    sys.stdout.buffer.write(result.output)
    if result.truncated:
        print("\n[output truncated]", file=sys.stderr)
    return result.returncode


if __name__ == "__main__":
    raise SystemExit(main())
