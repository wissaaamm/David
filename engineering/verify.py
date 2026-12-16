"""Verify a saved patch against a pinned repository using a trusted local test plan."""

import argparse
import json
import sqlite3
import subprocess
from contextlib import closing, contextmanager
from functools import partial
from pathlib import Path
from tempfile import mkdtemp

from engineering import dependencies, runner, sandbox
from engineering.verification import InvalidPatch, Plan, split_patch, verify


ROOT = runner.ROOT / "workspace" / "engineering"


class Baselines:
    def __init__(self, db):
        self.db = db

    def get(self, key):
        row = self.db.execute("SELECT result FROM baselines WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else None

    def __setitem__(self, key, record):
        self.db.execute("INSERT OR REPLACE INTO baselines VALUES (?,?)", (key, json.dumps(record)))


@contextmanager
def verification_slot(root=ROOT, *, use_cache=True):
    """One verifier per workspace, including preparation. A crash releases the lock."""
    root.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(root / "baselines.sqlite3", timeout=0)) as db, db:
        try:
            db.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as error:
            if error.sqlite_errorcode == sqlite3.SQLITE_BUSY:
                raise RuntimeError("Another verification is running") from error
            raise
        db.execute("CREATE TABLE IF NOT EXISTS baselines (key TEXT PRIMARY KEY, result TEXT NOT NULL)")
        yield Baselines(db) if use_cache else None


def load_plan(path):
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    try:
        return Plan(**data)
    except TypeError as error:
        raise ValueError(f"Invalid verification plan: {error}") from error


def repository(args, plan, path, directory):
    """Run independently of the agent's workspace, model, summary and commands."""
    environment = dict(repository=args.repo, commit=args.commit, runtime=args.runtime,
                       profile=args.deps, postgres=args.postgres)
    try:
        with path.open("rb") as stream:
            patch = stream.read(sandbox.MAX_OUTPUT + 1)
        split_patch(patch, plan)
        with verification_slot(use_cache=not args.no_cache) as cache:
            images = sandbox.image_ids(args.runtime, args.postgres)
            with runner.prepared_repository(**environment) as (fresh, digest):
                identity = dict(environment, images=images, dependencies_sha256=digest)
                report = verify(partial(fresh, images=images), patch, plan, identity, cache=cache)
    except InvalidPatch as error:
        report = dict(status="REJECTED", verified=False, environment=environment,
                      reason=str(error), stages=[])
    except (ValueError, RuntimeError, OSError, subprocess.SubprocessError, sqlite3.Error) as error:
        report = dict(status="BLOCKED", verified=False, environment=environment,
                      reason=str(error)[:500], stages=[])
    output = directory / "verification.json"
    with output.open("x", encoding="utf-8") as stream:
        json.dump(report, stream, indent=2)
    print(f"{report['status']} — {report['reason']} ({output})")
    return report["verified"]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--commit", required=True)
    parser.add_argument("--runtime", choices=sandbox.IMAGES, required=True)
    parser.add_argument("--deps", choices=dependencies.PROFILES)
    parser.add_argument("--postgres", action="store_true")
    parser.add_argument("--patch", type=Path, required=True)
    parser.add_argument("--plan", type=Path, required=True)
    parser.add_argument("--no-cache", action="store_true")
    args = parser.parse_args(argv)
    try:
        plan = load_plan(args.plan)
    except (OSError, ValueError) as error:
        parser.error(str(error))
    ROOT.mkdir(parents=True, exist_ok=True)
    directory = Path(mkdtemp(prefix="verify-", dir=ROOT))
    return 0 if repository(args, plan, args.patch, directory) else 1


if __name__ == "__main__":
    raise SystemExit(main())
