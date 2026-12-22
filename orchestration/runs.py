"""Persistent, single-worker target runs shared by David's CLI and local dashboard."""

from contextlib import closing
from datetime import datetime, timezone
import json
import logging
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, PositiveInt

from discovery import find_contributers as contributors, find_repos as repos
from orchestration.state import BudgetStop, Journal


class Options(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    target_patches: PositiveInt = 1
    provider: Literal["agy", "copilot"] = "agy"
    model: str = Field(default="gemini-4-hydrogen", pattern=r"^[a-zA-Z0-9][\w.:/-]{0,127}$")
    effort: Literal["none", "low", "medium", "high", "xhigh", "max"] | None = Field(
        default_factory=lambda data: "low" if data["model"] == "gemini-4-hydrogen"
        and data["provider"] == "agy" else None)
    evaluation_model: str | None = Field(default=None, pattern=r"^[\w][\w.-]{0,99}$")
    review_model: str | None = Field(default=None, pattern=r"^[\w][\w.-]{0,99}$")
    review_effort: Literal["low", "medium", "high", "xhigh"] = "medium"
    repairs: int = Field(default=2, ge=0, le=2)
    max_attempts: PositiveInt = Field(default_factory=lambda data: 3 * data["target_patches"])
    max_calls: PositiveInt = Field(default_factory=lambda data: 12 * data["target_patches"])
    max_tokens: PositiveInt = Field(default_factory=lambda data: 200_000 * data["target_patches"])
    max_repos: int = Field(default_factory=lambda data: 10 * data["target_patches"], ge=0)
    discover_repos: bool = True
    fresh_repos: bool = False
    discover_contributors: bool = True
    rounds: PositiveInt = 3
    scan_size: PositiveInt = 20
    checks: PositiveInt = 50
    min_merges: PositiveInt = 10
    min_repos: PositiveInt = 5
    days: PositiveInt = 90
    runtime: Literal["auto", "python", "php", "cpp", "go", "node", "rust", "java"] = "auto"
    deps: Literal["auto", "none", "composer", "pip", "laravel-database"] = "auto"
    postgres: bool = False
    no_cache: bool = False
    retry_blocked: bool = False


def usage(db, run):
    stats = dict(calls=0, attempts=0, tokens=0, missing_usage=False, pending=0)
    for phase, response, raw in db.execute("SELECT phase,response IS NOT NULL,usage FROM calls WHERE run_id=?", (run,)):
        stats["calls"] += 1
        stats["attempts"] += int(phase == "engineering")
        if not response:
            stats["pending"] += 1
            continue
        counts = json.loads(raw or "null") or {}
        for key in ("input_tokens", "output_tokens"):
            value = counts.get(key)
            if type(value) is int and value >= 0:
                stats["tokens"] += value
            else:
                stats["missing_usage"] = True
    return stats


def approved(db, run):
    return db.execute("SELECT count(*) FROM run_jobs WHERE run=? AND status='APPROVED'", (run,)).fetchone()[0]


class Stopped(BudgetStop):
    pass


class Target(Journal):
    def __init__(self, db, config, run=None, control=lambda: ""):
        super().__init__(db, config)
        self.control = control
        if run is None:
            run = db.execute("INSERT INTO runs(config) VALUES (?)", (config.model_dump_json(),)).lastrowid
        else:
            row = db.execute("SELECT * FROM runs WHERE id=?", (run,)).fetchone()
            if not row or row["status"] not in ("PAUSED", "INTERRUPTED"):
                raise ValueError("Only paused or interrupted runs can resume")
            if Options.model_validate_json(row["config"]) != config:
                raise ValueError("Resume requires the original run configuration")
            stats = usage(db, run)
            if stats["pending"] or stats["missing_usage"]:
                raise ValueError("Unconfirmed model usage. Inspect this run before explicitly retrying in a new run.")
            self.calls, self.attempts, self.tokens = stats["calls"], stats["attempts"], stats["tokens"]
            db.execute("UPDATE runs SET status='RUNNING',reason='',ended=NULL WHERE id=?", (run,))
        self.run_id = run
        self.expansion = json.loads(db.execute("SELECT expansion FROM runs WHERE id=?", (run,)).fetchone()[0])
        self.event("starting", f"Target of {config.target_patches} patches")

    def event(self, stage, message=""):
        self.db.execute("INSERT INTO events(run,job,stage,message) VALUES (?,?,?,?)",
                        (self.run_id, self.job, stage, message))
        if stage in ("engineering", "review", "evaluation", "testing"):
            self.boundary()

    def boundary(self):
        request = self.control()
        if request == "stop" or (request == "pause" and self.job is None):
            raise Stopped(request)

    def claim(self, repo, issue, sha):
        super().claim(repo, issue, sha)
        self.db.execute("INSERT OR REPLACE INTO run_jobs(run,job,status) VALUES (?,?,'RUNNING')",
                        (self.run_id, self.job))
        self.event("eligibility", f"{repo}#{issue}")

    def artifacts(self, directory):
        super().artifacts(directory)
        self.db.execute("UPDATE run_jobs SET directory=? WHERE run=? AND job=?",
                        (directory.name, self.run_id, self.job))
        self.event("preflight")

    def outcome(self, status, detail=""):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            self.event(status.lower(), str(detail)[:500])
            self.db.execute("UPDATE run_jobs SET status=?,detail=? WHERE run=? AND job=?",
                            (status, str(detail)[:500], self.run_id, self.job))
            super().outcome(status, detail)

    def end(self, status, reason):
        if status == "EXHAUSTED" and self.db.execute(
            "SELECT 1 FROM events WHERE run=? AND stage='warning' LIMIT 1", (self.run_id,)
        ).fetchone():
            reason = "Queue exhausted with discovery warnings. See the activity log"
        self.event(status.lower(), reason)
        self.db.execute("UPDATE runs SET status=?,reason=?,ended=unixepoch() WHERE id=?",
                        (status, reason, self.run_id))
        print(f"Run {self.run_id} {status} — {approved(self.db, self.run_id)}/{self.args.target_patches} "
              f"approved. {reason}. {self.summary()}", flush=True)
        return status

    def save_expansion(self, **values):
        self.expansion.update(values)
        self.db.execute("UPDATE runs SET expansion=? WHERE id=?", (json.dumps(self.expansion), self.run_id))

    def can_expand(self):
        if not self.expansion.get("initial"):
            return self.args.discover_repos or self.args.discover_contributors
        return (self.args.discover_repos and self.expansion.get("round", 0) < self.args.rounds
                and bool(self.expansion.get("seeds")))

    def warn(self, message):
        self.event("warning", message[:300])
        logging.warning("%s", message[:300])


def seed_names(root):
    path = root / "data/contributers.md"
    return repos.parse_contributors(path.read_text(encoding="utf-8-sig"), path) if path.exists() else set()


def flags(root):
    path = root / "repos.md"
    return repos.read_repo_flags(path) if path.exists() else {}


def scan(root, client, journal, priority=()):
    args = journal.args
    if not args.discover_contributors or not flags(root):
        return []
    journal.boundary()
    journal.event("discovery", "Checking recent outside contributors")
    path = root / "workspace/contributor-discovery/state.sqlite3"
    path.parent.mkdir(exist_ok=True, parents=True)
    with repos.exclusive_update(path), closing(contributors.open_state(path, False)) as db:
        qualified, checked, _ = contributors.find_contributors(
            lambda: client, root / "repos.md", seed_names(root), datetime.now(timezone.utc).date(),
            args.days, args.min_repos, args.checks, db, args.scan_size,
            min_merges=args.min_merges, priority=priority, warn=journal.warn)
        added = contributors.append_contributors(root / "data/contributers.md", qualified)
    journal.event("discovery", f"Checked {checked} contributors and added {len(added)}")
    return added


def initial_scan(root, client, journal):
    if not journal.expansion.get("initial"):
        added = scan(root, client, journal)
        journal.save_expansion(initial=True, seeds=added or sorted(seed_names(root)))


def expand(root, client, journal):
    """Checkpoint one discovery round. Newly discovered repositories get scan priority."""
    initial_scan(root, client, journal)
    args, progress = journal.args, journal.expansion
    if journal.can_expand():
        journal.boundary()
        number = progress.get("round", 0) + 1
        if "batch" not in progress:
            journal.event("discovery", f"Finding repositories · round {number}")
            seeds = progress["seeds"][:args.checks]
            links, _ = repos.discover(client, seeds, datetime.now(timezone.utc).date(), 180, 90, 10, 5,
                                      warn=journal.warn)
            known = {name.lower() for name in flags(root)}
            batch = [url for url in links if url.removeprefix("https://github.com/").lower() not in known]
            journal.save_expansion(batch=batch, previous=sorted(seed_names(root)))
        batch = progress["batch"]
        if batch:
            repos.write_links(root / "repos.md", batch)
        journal.event("discovery", f"Added {len(batch)} repositories")
        if batch:
            scan(root, client, journal, {url.split("github.com/")[1].lower() for url in batch})
        new = sorted(seed_names(root) - set(progress.pop("previous")))
        progress.pop("batch")
        journal.save_expansion(round=number, seeds=new if batch else [])
