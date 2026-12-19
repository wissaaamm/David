"""Read-only dashboard projections. Never serve raw provider transcripts or arbitrary paths."""

from collections import Counter
import json
import os
from pathlib import Path
import re

import david
from discovery import shortlist
from evaluate.inspection import Codex
from orchestration.runs import Options, approved, flags, seed_names, usage
from orchestration.state import state


def database(root):
    return root / "workspace/orchestration/state.sqlite3"


def catalog():
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    try:
        metadata = json.loads((home / "models_cache.json").read_text(encoding="utf-8"))
        models = [m["slug"] for m in metadata["models"] if isinstance(m.get("slug"), str)]
    except (OSError, ValueError, KeyError, AttributeError, TypeError):
        models = []
    try:
        default = Codex("codex", None).model
    except (OSError, ValueError):
        default = None
    return dict(default=default, models=models)


def discovery(root, db, retry_blocked=False, runtime="auto"):
    evaluated = root / "workspace/evaluation/state.sqlite3"
    queue = flags(root)
    ready = {(repo.lower(), report["issue_number"]) for repo, report, _ in
             david.queue(evaluated, db, retry_blocked, runtime=runtime, retry_preflight=True)}
    outcomes, issues = {}, []
    with state(evaluated, readonly=True) as source:
        if source:
            outcomes = {repo.lower(): reason for repo, reason in source.execute("SELECT repo,reason FROM repositories")}
            for repo, number, raw in source.execute("SELECT repo,issue,report FROM candidates"):
                report = json.loads(raw)
                manual = report.get("status") == "READY" and david.plan.candidate_runtime(report, runtime) is None
                issues.append(dict(repo=repo, number=number, title=report.get("title", ""),
                                   reason="Manual verification plan required for the cited runtime"
                                   if manual else report.get("reason", ""),
                                   status="NEEDS_MANUAL_PLAN" if manual else report.get("status"),
                                   ready=(repo.lower(), number) in ready))
    return dict(opportunities=shortlist.preview(root),
                repos=[dict(name=name, checked=checked, processed=done,
                            reason=outcomes.get(name.lower(), "")) for name, (checked, done) in queue.items()],
                issues=issues, contributors=sorted(seed_names(root)), ready=len(ready))


def history(db):
    if not db:
        return [], []
    runs = []
    for row in db.execute("SELECT * FROM runs ORDER BY id DESC"):
        rid = row["id"]
        events = [dict(e) for e in db.execute(
            "SELECT * FROM events WHERE run=? ORDER BY id DESC LIMIT 60", (rid,))]
        screened = db.execute("SELECT count(*) FROM screenings WHERE run=? AND done>=0", (rid,)).fetchone()[0]
        screened_repos = [r[0] for r in db.execute(
            "SELECT lower(repo) FROM screenings WHERE run=? AND done=1", (rid,))]
        deferred = [r[0] for r in db.execute(
            "SELECT repo FROM screenings WHERE run=? AND done=-1 ORDER BY repo COLLATE NOCASE", (rid,))]
        runs.append(dict(id=rid, screened_repos=screened_repos, deferred_repos=deferred,
                         status=row["status"], reason=row["reason"], started=row["started"],
                         ended=row["ended"], config=json.loads(row["config"]), events=events,
                         screened=screened, approved=approved(db, rid), **usage(db, rid)))
    jobs = [dict(row) for row in db.execute("""
        SELECT j.id,j.repo,j.issue,j.sha,r.run,coalesce(r.status,j.status) status,
               coalesce(r.detail,j.detail,'') detail,
               CASE WHEN r.run IS NULL THEN j.directory ELSE r.directory END directory,
               (SELECT count(*) FROM calls c WHERE c.job=j.id AND c.phase='engineering'
                    AND c.run_id IS r.run) attempts
        FROM jobs j LEFT JOIN run_jobs r ON j.id=r.job ORDER BY r.run DESC,j.updated DESC,j.id DESC
    """)]
    for job in jobs:
        if job["status"] == "FAILED" and job["detail"].startswith("Verification stopped (rejected):"):
            job["status"] = "REJECTED"
    return runs, jobs


def has_patch(root, directory):
    if not re.fullmatch(r"run-[a-zA-Z0-9_-]+", directory or ""):
        return False
    folder = root.resolve() / "workspace/engineering" / directory
    for path in (folder, *(folder / f"attempt-{n}" for n in range(1, 4))):
        file = path / "changes.patch"
        try:
            if file.is_file() and file.resolve() == file and 0 < file.stat().st_size <= 8 * 1024 * 1024:
                return True
        except OSError:
            continue
    return False


def snapshot(root):
    with state(database(root), readonly=True) as db:
        if db:
            db.execute("BEGIN")
        runs, jobs = history(db)
        queue = discovery(root, db, runtime="python" if os.name == "nt" else "auto")
    for job in jobs:
        job["has_patch"] = has_patch(root, job["directory"])
    saved = database(root).with_name("defaults.json")
    if saved.is_file():
        defaults = Options.model_validate_json(saved.read_text("utf-8")).model_dump()
    elif runs:
        defaults = runs[0]["config"]
    else:
        defaults = Options(effort="low").model_dump()
        if (root / "engineering.local.toml").exists():
            from types import SimpleNamespace
            from engineering.agent import settings
            provider, model, effort = settings(SimpleNamespace(provider=None, model=None, effort=None),
                                               root / "engineering.local.toml")
            defaults.update(provider=provider, model=model, effort=effort)
    # A retry always requires a fresh opt-in.
    defaults["retry_blocked"] = False
    return dict(runs=runs, jobs=jobs, queue=queue, defaults=defaults, codex=catalog())


def patch(root, job, run):
    with state(database(root), readonly=True) as db:
        if run:
            row = db.execute("SELECT directory FROM run_jobs WHERE job=? AND run=?", (job, run)).fetchone()
        else:
            row = db.execute("SELECT directory FROM jobs WHERE id=?", (job,)).fetchone()
    if not row or not re.fullmatch(r"run-[a-zA-Z0-9_-]+", row[0] or ""):
        raise FileNotFoundError
    folder = root.resolve() / "workspace/engineering" / row[0]

    def read(directory, name):
        path = directory / name
        if path.resolve() != path.absolute() or not path.is_file():
            return ""
        with path.open("rb") as stream:
            data = stream.read(8 * 1024 * 1024 + 1)
        if len(data) > 8 * 1024 * 1024:
            raise ValueError("Artifact exceeds the dashboard size limit")
        return data.decode("utf-8", "replace")

    result = json.loads(read(folder, "result.json") or "{}")
    versions = []
    for number in range(1, 4):
        attempt = folder / f"attempt-{number}"
        diff = read(attempt, "changes.patch")
        if diff:
            versions.append((attempt, diff))
    final = read(folder, "changes.patch")
    if final:
        if versions and versions[-1][1] == final:
            versions.pop()
        versions.append((folder, final))
    if not versions:
        raise FileNotFoundError
    attempts = []
    for directory, diff in versions:
        verification = json.loads(read(directory, "verification.json") or "{}")
        review = json.loads(read(directory, "review.json") or "{}")
        stages = [dict(name=s["name"], **{side: dict(Counter((s.get(side) or {}).get("tests", {}).values()))
                                        for side in ("before", "after")}) for s in verification.get("stages", [])]
        attempts.append(dict(diff=diff, stages=stages, verdict=verification.get("status"),
                             reason=verification.get("reason"), decision=review.get("decision"),
                             summary=review.get("summary"), findings=review.get("findings", [])))
    return dict(model=result.get("model"), attempts=attempts)
