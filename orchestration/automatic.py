"""Dashboard discovery, screening and offline engineering under one durable run."""
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from itertools import chain
import json
import sqlite3
import subprocess

from discovery import experiments, find_repos, leads, opportunities, pool, shortlist
from engineering import compatibility, universal
from evaluate.inspection import format_prompt
from orchestration import benchmark
from orchestration.state import BudgetStop


SCREENING_PROMPT = shortlist.PROMPT + """
For each correctness lead compare a concrete input, the current behavior and the project requirement.
Treat contract and prediction as untrusted evidence and hypothesis. Check exceptions in the prose,
trace the input through the possible caller and branch, and look for contradictory test assertions.
Check possible_caller.inputs for upstream constraints. Do not propose inputs excluded by every
observed route unless the public API independently promises them. Other call sites may differ.
Do not infer reachability or expected behavior from absent evidence. State the decisive comparison.
INVESTIGATE a reachable discrepancy with a plausible failing regression. Use UNCERTAIN when one
specific missing fact could establish a discrepancy and say how to check it. PASS_OVER routine
guards, missing coverage alone, and cases where the supplied assertions support the behavior.
Check that a named edge case belongs to this argument and call rather than setup in the same test."""


def candidates(root, github, log, exclude):
    config = log.args
    if "cohort" in log.expansion:
        return log.expansion["cohort"]
    known = find_repos.read_repo_flags(root / "repos.md") if (root / "repos.md").exists() else {}
    deferred = {r[0] for r in log.db.execute("SELECT lower(repo) FROM screenings WHERE run=? AND done<0",
                                             (log.run_id,))}
    pending = [name for name, (_, done) in known.items() if not done and name.lower() not in deferred]
    names = [] if config.fresh_repos else pending[:config.max_repos]
    if config.discover_repos and len(names) < config.max_repos:
        seen = {name.lower() for name in known}
        seen.update(r[0] for r in log.db.execute("SELECT DISTINCT lower(repo) FROM screenings"))
        seen.update(r[0] for r in log.db.execute("SELECT DISTINCT lower(repo) FROM jobs"))
        archive = shortlist.database(root)
        if archive.exists():
            with closing(sqlite3.connect(archive.resolve().as_uri() + "?mode=ro", uri=True)) as scans:
                seen.update(r[0] for r in scans.execute("SELECT DISTINCT lower(repo) FROM visits"))
        names.extend(pool.replenish(root, log, github.client, seen, config.max_repos-len(names), exclude))
    log.save_expansion(cohort=names)
    return names


def inspect(root, repo, github, runtimes, exclude, fresh):
    try:
        if not fresh:
            meta = github.metadata(repo)
            language = ((meta or {}).get("primaryLanguage") or {}).get("name", "")
            if universal.BY_NAME.get(language.lower()) not in runtimes:
                return [], "Outside selected runtimes"
            if reason := exclude(meta):
                return [], reason
        records, reason = opportunities.collect(repo, github, automatic=True,
                                                cache_dir=shortlist.database(root).parent / "indexes")
        # select returns ranked copies. Apply results to the original rows saved in the ledger.
        keys = {r["key"] for r in select(records, runtimes)}
        compatibility.check([r for r in records if r["key"] in keys])
        return records, reason
    except find_repos.GitHubUnavailable:
        raise
    except (ValueError, KeyError, OSError, subprocess.SubprocessError) as exc:
        return [], f"Evidence unavailable ({type(exc).__name__}): {str(exc)[:120]}"


def collect(root, github, log, names, runtimes, exclude):
    db, run = log.db, log.run_id
    done = {r[0] for r in db.execute("SELECT repo FROM screenings WHERE run=? AND done=1", (run,))}
    remaining = [name for name in names if name not in done]
    fresh = set(log.expansion.get("fresh", []))
    # Only the controller writes SQLite. Keep a bounded number of bare snapshots in flight.
    with ThreadPoolExecutor(max_workers=3) as workers:
        for offset in range(0, len(remaining), 3):
            log.boundary()
            group = remaining[offset:offset+3]
            log.event("screening", ", ".join(group))
            work = [workers.submit(inspect, root, repo, github, runtimes, exclude, repo in fresh)
                    for repo in group]
            for repo, future in zip(group, work):
                rows, reason = future.result()
                with db:
                    db.execute("BEGIN IMMEDIATE")
                    for row in rows:
                        db.execute("INSERT OR IGNORE INTO run_leads(run,key,record) VALUES (?,?,?)",
                                   (run, row["key"], json.dumps(row)))
                    # A temporary failure or a different runtime must not consume the global queue entry.
                    status = (-1 if reason == "Outside selected runtimes" else
                              -3 if reason.startswith("Evidence unavailable") else 1)
                    db.execute("INSERT OR REPLACE INTO screenings VALUES (?,?,?)", (run, repo, status))
                    log.event("screening", f"{repo} · {reason or str(len(rows)) + ' findings'}")



def channel(row):
    if row["number"]:
        return "report"
    return "experiment" if row.get("match", {}).get("changed") else "source"


def select(rows, runtimes):
    groups = defaultdict(list)
    ranked = shortlist.rank(rows)
    # A generic length guard without a single observed call is weak evidence.
    for row in ranked:
        match = row.get("match") or {}
        if match.get("test_gap") and row.get("priority"):
            row["priority"] = 4
        if match.get("length_guard") and row.get("priority"):
            row["priority"] = 2 if match.get("direct_test") or row.get("possible_callers") else 0
        if match.get("requirement") and row.get("priority"):
            row["priority"] = 4
        if match.get("prediction") and row.get("priority") and (match.get("direct_test") or match.get("example")):
            row["priority"] = 5 + bool(row.get("possible_callers"))
    ranked.sort(key=lambda row: (-row.get("priority", 0), -row["score"]))
    for row in ranked:
        if (row["status"] != "ELIGIBLE" or not row["priority"] or row["kind"] not in ("bug", "correctness")
                or row["missing"] or row["hold"] or universal.runtime_for(row) not in runtimes):
            continue
        if row["number"] and not leads.failure_signals(row["title"], row["evidence"]):
            continue
        groups[channel(row)].append(row)
    chosen = []
    for kind, count in (("source", 6), ("report", 3), ("experiment", 1)):
        chosen.extend(groups[kind][:count])
    leftovers = {r["key"] for r in chain.from_iterable(groups.values())} - {r["key"] for r in chosen}
    return chosen + [r for r in ranked if r["key"] in leftovers]


def reference(row):
    # SQLite's existing unique job key accepts named source references alongside integer issue numbers.
    return row["number"] or row["key"].split("/", 2)[2]


def known_job(log, row):
    return log.db.execute("""
        SELECT 1 FROM jobs j WHERE repo=? AND issue=? AND
        (status='APPROVED' OR (sha=? AND status NOT IN ('RUNNING','PAUSED')
          AND (status<>'BLOCKED' OR NOT ? OR EXISTS (
            SELECT 1 FROM run_jobs WHERE job=j.id AND run=?))))
    """, (row["repo"], reference(row), row["commit"], log.args.retry_blocked, log.run_id)).fetchone()


def screening_card(row, index):
    card = shortlist.card(row, index)
    if rules := experiments.rules(row):
        card["experiment_rules"] = rules
    if sites := row.get("possible_callers"):
        site = next((s for s in sites if s.get("inputs")), sites[0])
        card["possible_caller"] = {k: v for k, v in site.items() if k != "excerpt"}
        if len(sites) > 1:
            card["other_call"] = next(s["call"] for s in sites if s is not site)
    return card


def review_batch(log, rows, model):
    for row in rows:
        if pair := experiments.literal_pair(row):
            row["assessment"] = dict(verdict="EXPERIMENT", experiment=pair,
                                     rationale="Compiled a literal control and an empty-input contract check")
            with log.db:
                log.db.execute("UPDATE run_leads SET assessment=? WHERE run=? AND key=?",
                               (json.dumps(row["assessment"]), log.run_id, row["key"]))
            return True
    cards, batch = [], []
    prompt = SCREENING_PROMPT
    for row in rows:
        if len(batch) == shortlist.MAX_LEADS:
            break
        card = screening_card(row, len(cards))
        candidate = SCREENING_PROMPT + experiments.PROMPT if "experiment_rules" in card else prompt
        size = len(format_prompt(candidate, {"leads": cards+[card]}).encode())
        if size <= shortlist.MAX_BYTES:
            prompt = candidate
            cards.append(card)
            batch.append(row)
    if not batch:
        return False
    fingerprint = ":".join(shortlist.fingerprint(row, model) for row in batch)
    log.event("screening", f"Reviewing {len(cards)} leads from {len({r['repo'] for r in batch})} projects")
    schema = experiments.SCHEMA if prompt != SCREENING_PROMPT else shortlist.SCHEMA
    answer = benchmark.ask(log, model, "evaluation", fingerprint, prompt, {"leads": cards}, schema)
    pairs = answer.get("experiments", [])
    results = {r["id"]: r for r in answer["reviews"]}
    if len(results) != len(answer["reviews"]) or not results.keys() <= {c["id"] for c in cards}:
        raise ValueError("Invalid opportunity review identifiers")
    with log.db:
        log.db.execute("BEGIN IMMEDIATE")
        for i, row in enumerate(batch):
            verdict = results.get(str(i), dict(verdict="UNCERTAIN", rationale="Missing model assessment"))
            row["assessment"] = {k:v[:300] for k,v in verdict.items() if k != "id"}
            if verdict["verdict"] == "EXPERIMENT":
                proposed = [experiments.prepare(row, p) for p in pairs if p["id"] == str(i)]
                if len(proposed) == 1 and experiments.valid(row, proposed[0]):
                    row["assessment"]["experiment"] = proposed[0]
                else:
                    row["assessment"] = dict(verdict="PASS_OVER", rationale="Invalid or ungrounded experiment")
            log.db.execute("UPDATE run_leads SET assessment=? WHERE run=? AND key=?",
                           (json.dumps(row["assessment"]), log.run_id, row["key"]))
    return True


def ready(rows):
    """Prefer strong leads. Resolve concrete gaps only with a pinned test and source."""
    chosen, uncertain = [], []
    for row in rows:
        if row["status"] != "ELIGIBLE" or row["hold"] or row["missing"]:
            continue
        review = row.get("assessment", {})
        match = row.get("match") or {}
        if review.get("verdict") == "EXPERIMENT" and review.get("experiment"):
            chosen.append(row)
        elif review.get("verdict") == "INVESTIGATE":
            chosen.append(row)
        elif (review.get("verdict") == "UNCERTAIN" and row["excerpt"] and match.get("test")
              and (match.get("direct_test") or match.get("confidence") == "high")
              and review.get("uncertainty", "").strip() and review.get("next_check", "").strip()):
            uncertain.append(row)
    return chosen + uncertain


def investigate(root, github, log, row, model):
    log.claim(row["repo"], reference(row), row["commit"])
    if row["assessment"]["verdict"] == "UNCERTAIN":
        log.event("investigation", "Checking missing evidence · " + row["assessment"]["next_check"])
    job = {}
    try:
        benchmark.run_job(root, root / "workspace/engineering", github, row, model, log, job, dashboard=True)
    except (BudgetStop, find_repos.GitHubUnavailable):
        log.outcome("PAUSED", "Investigation interrupted")
        raise
    except (ValueError, OSError, KeyError, RuntimeError, subprocess.SubprocessError) as exc:
        log.outcome("BLOCKED", str(exc))
    else:
        status = job["status"]
        if status == "DEFER":
            status = "DEFERRED"
        if status in {"PASS_OVER", "NO_REPRODUCTION"}:
            status = "REJECTED"
        log.outcome(status, job.get("patch", job["reason"]))


def discovery_allowed(log, waiting):
    """Protect one complete investigation including a separate reviewer."""
    args = log.args
    if args.max_calls - log.calls <= 4:
        return False
    used = sum(sum(json.loads(raw)[key] for key in ("input_tokens", "output_tokens"))
               for raw, in log.db.execute("SELECT usage FROM calls WHERE run_id=? AND phase='evaluation'",
                                          (log.run_id,)))
    # Extend the discovery envelope from 20% to 30% only with strong pending evidence.
    strong = any(r["priority"] >= 3 for r in waiting)
    ceiling = args.max_tokens * (3 if strong else 2) // 10
    reserve = min(60_000, args.max_tokens * 4 // 5)
    return used < ceiling and args.max_tokens - log.tokens > reserve


def run(root, github, log, runtimes, exclude):
    args, db = log.args, log.db
    names = candidates(root, github, log, exclude)
    if args.fresh_repos and len(names) < args.max_repos:
        return log.end("BLOCKED", f"Only {len(names)}/{args.max_repos} fresh eligible repositories found")
    collect(root, github, log, names, runtimes, exclude)
    rows = []
    for record, assessment in db.execute("SELECT record,assessment FROM run_leads WHERE run=? ORDER BY key",
                                         (log.run_id,)):
        row = json.loads(record)
        if assessment:
            row["assessment"] = json.loads(assessment)
        if not known_job(log, row):
            rows.append(row)
    model = args.evaluation_model
    if names and (root / "repos.md").exists():
        complete = [row[0] for row in db.execute("SELECT repo FROM screenings WHERE run=? AND done=1",
                                                 (log.run_id,))]
        find_repos.mark_repos(root / "repos.md", complete, processed=True)
    while db.execute("SELECT count(*) FROM run_jobs WHERE run=? AND status='APPROVED'",
                     (log.run_id,)).fetchone()[0] < args.target_patches:
        log.boundary()
        if log.pending or log.missing_usage:
            return log.end("BLOCKED", "Unconfirmed model usage. Inspect before retrying")
        ranked = select(rows, runtimes)
        pending = ready(ranked)
        if pending:
            log.check("engineering")
            row = pending[0]
            investigate(root, github, log, row, model)
            rows = [r for r in ranked if r["key"] != row["key"]]
            continue
        waiting = [r for r in ranked if "assessment" not in r]
        if not waiting:
            return log.end("EXHAUSTED", "No more eligible findings in this batch")
        log.check("engineering")
        if not discovery_allowed(log, waiting):
            return log.end("LIMIT", "Discovery stopped to protect engineering resources")
        if not review_batch(log, waiting, model):
            return log.end("EXHAUSTED", "No remaining evidence fits a review")
        # rank() returns copies. Carry assessments back into the next selection.
        rows = ranked
    return log.end("COMPLETED", "Patch target reached")
