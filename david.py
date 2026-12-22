"""Run ranked David assignments through independent verification and review."""

import argparse
import asyncio
from contextlib import closing
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys

from discovery.find_repos import github_client, positive_int, read_repos
from engineering import agent, environment, plan, repair, review, runner, universal as offline_runtimes
from evaluate import evaluate_repos as evaluation
from evaluate.github_evidence import GitHubEvidence, availability
from evaluate.inspection import Codex, validate_json
from orchestration.state import BudgetStop, Journal, state


def queue(path, db, retry_blocked=False, *, runtime="auto", retry_preflight=False):
    """Read the evaluator's committed records, never parse the Markdown report."""
    if not path.exists():
        return []
    history = {}
    approved = set()
    preflight = set()
    if db is not None:
        for repo, number, sha, status, unstarted in db.execute("""
            SELECT lower(repo),issue,sha,status,
                   directory IS NOT NULL AND NOT EXISTS (SELECT 1 FROM calls WHERE job=jobs.id)
                   AND NOT EXISTS (
                       SELECT 1 FROM run_jobs r WHERE r.job=jobs.id AND r.directory IS NULL
                       AND r.run=(SELECT max(run) FROM run_jobs WHERE job=jobs.id)
                   )
            FROM jobs
        """):
            history[repo, number, sha] = status
            if status == "APPROVED":
                approved.add((repo, number))
            elif retry_preflight and status == "BLOCKED" and unstarted:
                preflight.add((repo, number, sha))
    ready = []
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as source:
        for repo, number, raw in source.execute("""
            SELECT candidates.repo,issue,report FROM candidates
            JOIN repositories USING(repo) WHERE complete=1
        """):
            try:
                if (not re.fullmatch(r"[\w-]+/[\w.-]+", repo, re.ASCII)
                        or repo.split("/")[1] in (".", "..") or type(number) is not int or number <= 0):
                    continue
                report = plan.validate_candidate(json.loads(raw), number)
                if (report.get("confidence") not in ("high", "medium")
                        or report.get("fix_size") not in ("small", "medium")):
                    continue
                if not report.get("evidence"):
                    continue
                if plan.candidate_runtime(report, runtime) is None:
                    continue
            except ValueError:
                continue
            key = repo.lower(), number, report["commit"]
            status = history.get(key)
            if (repo.lower(), number) in approved:
                continue
            if status == "BLOCKED" and key in preflight:
                status = "PREFLIGHT"
            elif status not in (None, "RUNNING", "PAUSED") and not (retry_blocked and status == "BLOCKED"):
                continue
            ready.append((repo, report, status))
    return sorted(ready, key=lambda item: (item[2] is None, evaluation.ranking(item[:2])))


class Screener:
    def __init__(self, journal, model):
        executable = shutil.which("codex")
        if not executable:
            raise OSError("Evaluation requires the Codex CLI")
        self.client = Codex(executable, None, model)
        self.journal = journal

    def ask(self, instructions, context, schema):
        saved = self.journal.begin("evaluation", context["repository"],
                                   [self.client.model, instructions, context, schema])
        if saved:
            answer, _ = saved
            validate_json(answer, schema)
            return answer
        answer = self.client.ask(instructions, context, schema)
        self.journal.finish(answer, self.client.usage)
        return answer


def screen(root, args, github, journal, *, only=None, metadata=None):
    directory = root / "workspace" / "evaluation"
    directory.mkdir(parents=True, exist_ok=True)
    repo_file = root / "repos.md"
    with closing(evaluation.open_state(directory / "state.sqlite3")) as db:
        done, failures, _, ready = evaluation.run_batch(
            db, read_repos(repo_file), 1 if only else args.evaluate, github, Screener(journal, args.evaluation_model),
            directory, root / "data" / "final-candidates.md", repo_file, only=only, metadata=metadata)
    print(f"Evaluated {done} repositories, {failures} pending retry, {ready} READY")
    return failures


def eligibility(github, repo, number):
    metadata = github.metadata(repo)
    if any(metadata[k] for k in ("isPrivate", "isDisabled", "isArchived")) or not metadata["hasIssuesEnabled"]:
        return "Repository unavailable for public contributions"
    return availability(github.issue(repo, number))


def external_go_requirements(module):
    """Only a matching in-tree replacement can satisfy an unvendored requirement."""
    required, local = set(), {}
    block = ""
    for line in module.splitlines():
        fields = line.partition("//")[0].split()
        if not fields:
            continue
        if fields == [")"]:
            block = ""
            continue
        kind = block or fields.pop(0)
        if fields == ["("]:
            block = kind
            continue
        if kind == "require":
            if len(fields) != 2:
                return True
            required.add(tuple(fields))
        elif kind == "replace" and len(fields) in (3, 4) and fields[-2] == "=>":
            target = fields[-1].strip('"')
            local[tuple(fields[:-2])] = (target == "." or target.startswith("./")) and ".." not in target.split("/")
        elif kind == "replace" and len(fields) in (4, 5) and fields[-3] == "=>":
            local[tuple(fields[:-3])] = False  # A versioned replacement still needs a download.
    return any(not local.get((name, version), local.get((name,), False)) for name, version in required)


def offline_exclusion(metadata):
    """Do not spend model quota where the offline handoff already rules out a project."""
    from discovery.opportunities import LICENSE, MAX_REPO_KIB

    if (metadata.get("diskUsage") or 0) > MAX_REPO_KIB:
        return "Repository exceeds the engineering size limit"
    if "licenseInfo" in metadata and not LICENSE.fullmatch((metadata["licenseInfo"] or {}).get("spdxId") or ""):
        return "License needs manual review"
    if (metadata.get("primaryLanguage") or {}).get("name") == "Go":
        module = (metadata.get("goMod") or {}).get("text") or ""
        if not metadata.get("vendorModules") and not metadata.get("goSum") and external_go_requirements(module):
            return "Go dependencies are neither vendored nor pinned by go.sum"
    return ""


def supports_automatic_runtime(metadata, requested):
    """Unknown language metadata leaves the existing evaluation path available."""
    primary = metadata.get("primaryLanguage")
    languages = metadata.get("languages")
    supported = set(plan.AUTOMATIC_RUNTIMES) if requested == "auto" else {requested}
    if isinstance(requested, frozenset):
        supported = {name for name, runtime in offline_runtimes.BY_NAME.items() if runtime in requested}
    if isinstance(primary, dict) and isinstance(primary.get("name"), str):
        # A Go or Rust repository may contain a few Python utility scripts.
        # Avoid spending evaluation quota on predominantly unsupported code.
        return primary["name"].lower() in supported
    names = set()
    if isinstance(languages, dict):
        names.update(entry["name"].lower() for entry in languages.get("nodes") or ()
                     if isinstance(entry, dict) and isinstance(entry.get("name"), str))
    return not names or bool(names.intersection(supported))


async def engineer(root, args, repo, report, journal):
    number, sha = report["issue_number"], report["commit"]
    current = plan.candidate(repo, number, sha, state=root / "workspace/evaluation/state.sqlite3")
    if current != report:
        raise ValueError("Evaluation changed during selection")
    if getattr(args, "universal", False):
        from orchestration.benchmark import engineer_issue
        return engineer_issue(root, args, repo, report, journal)
    task = argparse.Namespace(**vars(args), repo=repo, issue=number, commit=sha,
                              task=plan.issue_task(repo, number, report), evaluation=report,
                              auto_plan=True, expected_failure=None, review=True,
                              list_models=False, check_model=False)
    selected = plan.candidate_runtime(report, task.runtime)
    if selected is None:
        raise ValueError("The cited implementation needs a manual verification plan")
    task.runtime = selected
    config = root / "engineering.local.toml"
    if not config.exists() and task.provider is None and task.model is None:
        task.provider, task.model = "agy", "gemini-4-hydrogen"
        task.effort = task.effort or "low"
    task.provider, model, effort = agent.settings(task, config)
    if not model:
        raise ValueError("Select an engineering model with --model or engineering.local.toml")
    async with agent.connection(task.provider) as provider:
        directory = await agent.execute(provider, task, model, root / "workspace/engineering",
                                        effort=effort, journal=journal)
    return review.approved_patch(directory, repo, sha, task.task)


def failure_status(error):
    if not isinstance(error, agent.RunStopped):
        return "BLOCKED"
    if error.reason in ("needs_human_review", "review_test_locked"):
        return "NEEDS_HUMAN_REVIEW"
    if error.reason in ("repair_limit", "rejected", "duplicate", "no_reproduction"):
        return "FAILED"
    return "BLOCKED"


async def process(root, args, journal, *, items=None, github=None):
    source = root / "workspace/evaluation/state.sqlite3"
    failed = False
    if args.evaluate:
        github = GitHubEvidence(github_client(require_auth=True))
        failed = bool(screen(root, args, github, journal))
    if items is None:
        items = queue(source, journal.db, args.retry_blocked, runtime=args.runtime,
                      retry_preflight=bool(args.target_patches))
    if not items:
        print("No pending READY issues. Use --evaluate N to screen more repositories.")
    count = 0
    for repo, report, prior in items:
        if count >= args.limit:
            break
        number, sha = report["issue_number"], report["commit"]
        label = f"{repo}#{number} @ {sha[:12]}"
        if args.dry_run:
            print(f"{label}  {prior or 'NEW'}  {report['confidence']} confidence, {report['fix_size']} fix")
            count += 1
            continue
        if not prior or prior == "PREFLIGHT":
            journal.check("engineering")
        if github is None:
            github = GitHubEvidence(github_client(require_auth=True))
        journal.claim(repo, number, sha)
        print(label, flush=True)
        checking = True
        try:
            reason = eligibility(github, repo, number)
            checking = False
            if reason:
                journal.outcome("SKIPPED", reason)
                print(f"SKIPPED {reason}")
                continue
            count += 1
            patch = await engineer(root, args, repo, report, journal)
        except BudgetStop as error:
            journal.outcome("PAUSED", str(error))
            raise
        except (ImportError, OSError, ValueError, RuntimeError, KeyError, subprocess.SubprocessError) as error:
            status = failure_status(error)
            journal.outcome(status, str(error))
            print(f"{status} {error}", file=sys.stderr)
            failed = True
            if journal.pending or checking:
                break
        else:
            journal.outcome("APPROVED", patch.name)
            print(f"APPROVED for human inspection  {patch}")
    return int(failed)


async def run_target(root, db, config, *, resume=None, control=lambda: "", started=None, universal=False):
    from orchestration.runs import Target, Stopped, approved, expand, flags

    log = Target(db, config, resume, control)
    if started:
        started(log.run_id)
    args = argparse.Namespace(**config.model_dump(), evaluate=None, dry_run=False, limit=1, universal=universal)
    if universal:
        args.runtime = offline_runtimes.selected(config.runtime)
    try:
        client = github_client(require_auth=True)
        client.checkpoint = log.boundary
        github = GitHubEvidence(client)
        if universal and resume is None:
            from discovery.compatible import reuse_deferrals
            pending = [name for name, (_, done) in flags(root).items() if not done]
            scope = ",".join(sorted(args.runtime))
            log.event("offline_runtimes", scope)
            reused = 0 if config.fresh_repos else reuse_deferrals(db, log.run_id, pending, scope)
            if reused:
                log.event("screening_skipped", f"{reused} repositories still need manual plans (checked within 24h)")
        while approved(db, log.run_id) < config.target_patches:
            log.boundary()
            if universal and config.fresh_repos:
                from orchestration import automatic
                return automatic.run(root, github, log, args.runtime, offline_exclusion)
            visited = {(repo.lower(), issue) for repo, issue in db.execute("""
                SELECT repo,issue FROM run_jobs r JOIN jobs j ON r.job=j.id
                WHERE r.run=? AND r.status NOT IN ('RUNNING','PAUSED')
            """, (log.run_id,))}
            items = queue(root / "workspace/evaluation/state.sqlite3", db, config.retry_blocked,
                          runtime=args.runtime, retry_preflight=True)
            item = next((i for i in items if (i[0].lower(), i[1]["issue_number"]) not in visited), None)
            if item:
                await process(root, args, log, items=[item], github=github)
                if log.pending or log.missing_usage:
                    return log.end("BLOCKED", "Incomplete model usage. Inspect before retrying")
                continue

            log.check("engineering")
            if universal and config.max_repos and config.discover_repos:
                from orchestration import automatic
                if (config.discover_contributors and log.can_expand() and "cohort" not in log.expansion
                        and not any(not done for _, done in flags(root).values())):
                    try:
                        expand(root, client, log)
                    except (OSError, ValueError, subprocess.TimeoutExpired) as error:
                        log.warn(f"Contributor search unavailable. {error}")
                return automatic.run(root, github, log, args.runtime, offline_exclusion)
            screened = dict(db.execute("SELECT lower(repo),done FROM screenings WHERE run=?", (log.run_id,)))
            evaluated = sum(done >= 0 for done in screened.values())
            todo = [r for r, (_, done) in flags(root).items() if not done and not screened.get(r.lower())]
            if not todo:
                if evaluated < config.max_repos and log.can_expand():
                    try:
                        expand(root, client, log)
                    except (OSError, ValueError, subprocess.TimeoutExpired) as error:
                        # The repository batch may already be saved when its contributor scan fails.
                        log.warn(f"Discovery stopped for this run. {error}")
                        log.save_expansion(initial=True, seeds=[])
                    continue
                if universal and screened and not evaluated and not visited:
                    reason = f"All {len(screened)} pending repositories require manual plans."
                    if not config.discover_repos:
                        reason += " Automatic repository discovery is off."
                    return log.end("EXHAUSTED", reason)
                return log.end("EXHAUSTED", "No more eligible issues or queued repositories")
            repo = todo[0]
            if repo.lower() not in screened and evaluated >= config.max_repos:
                return log.end("LIMIT", "Repository evaluation limit reached")
            # Language metadata is a cheap prefilter. Pinned source evidence
            # still determines the runtime and the real plan checks its tree.
            try:
                metadata = github.metadata(repo)
            except (OSError, ValueError, KeyError, subprocess.TimeoutExpired):
                metadata = None  # Let evaluation record the failure and its retry state.
            if metadata is not None and not supports_automatic_runtime(metadata, args.runtime):
                log.event("screening_skipped", f"{repo}: primary or reported language requires a manual verification plan")
                db.execute("INSERT OR REPLACE INTO screenings(run,repo,done) VALUES (?,?,-1)",
                           (log.run_id, repo))
                continue
            if universal and metadata and (reason := offline_exclusion(metadata)):
                log.event("screening_skipped", f"{repo}: {reason}")
                db.execute("INSERT OR REPLACE INTO screenings(run,repo,done) VALUES (?,?,-3)",
                           (log.run_id, repo))
                continue
            db.execute("INSERT OR IGNORE INTO screenings(run,repo) VALUES (?,?)", (log.run_id, repo))
            log.event("screening", repo)
            screen(root, args, github, log, only=repo, metadata=metadata)
            db.execute("UPDATE screenings SET done=1 WHERE run=? AND repo=?", (log.run_id, repo))
        return log.end("COMPLETED", "Patch target reached")
    except Stopped as request:
        return log.end("PAUSED" if str(request) == "pause" else "STOPPED", "Requested by user")
    except BudgetStop as error:
        return log.end("LIMIT", str(error))
    except KeyboardInterrupt:
        log.end("INTERRUPTED", "Worker interrupted")
        raise
    except Exception as error:
        log.end("BLOCKED", str(error)[:500])
        raise


def target_options(root, args):
    from orchestration.runs import Options

    config = root / "engineering.local.toml"
    if not config.exists() and args.provider is None and args.model is None:
        args.provider, args.model = "agy", "gemini-4-hydrogen"
        args.effort = args.effort or "low"
    args.provider, args.model, args.effort = agent.settings(args, config)
    return Options(**{k: v for k, v in vars(args).items() if k in Options.model_fields and v is not None})


def check_target_images(config):
    """Check that a runnable image is available before spending evaluation quota."""
    if os.name == "nt":
        from engineering import offline
        for name in sorted(offline_runtimes.selected(config.runtime)):
            if reason := offline.preflight_error(name):
                raise RuntimeError(f"Universal runner ({name}): {reason}")
        return
    runtimes = plan.AUTOMATIC_RUNTIMES if config.runtime == "auto" else (config.runtime,)
    for runtime in runtimes:
        try:
            runner.image_ids(runtime, config.postgres)
            return
        except (OSError, RuntimeError, subprocess.SubprocessError):
            continue
    raise RuntimeError("No usable verification image. Start Docker Desktop and build the selected runtime image")


def status(db):
    if db is None:
        print("No saved jobs.")
        return
    for row in db.execute("""
        SELECT jobs.*, count(calls.id) AS sessions FROM jobs LEFT JOIN calls ON calls.job=jobs.id
        GROUP BY jobs.id ORDER BY updated DESC, jobs.id DESC
    """):
        print(f"{row['repo']}#{row['issue']} @ {row['sha'][:12]}  {row['status']}  "
              f"{row['sessions']} sessions  {row['directory'] or '-'}  {row['detail'] or ''}")


def main(argv=None, *, root=runner.ROOT):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    from discovery import opportunities
    opportunities.configure(commands)
    commands.add_parser("status", help="Show local job results without contacting providers")
    run = commands.add_parser("run", help="Select, engineer, verify and review public issues")
    goal = run.add_mutually_exclusive_group()
    goal.add_argument("--target-patches", type=positive_int, help="Aim for N new, verified and approved local patches")
    goal.add_argument("--limit", type=positive_int, default=1, help="Maximum eligible jobs (default 1)")
    run.add_argument("--dry-run", action="store_true", help="Preview the local queue offline")
    run.add_argument("--retry-blocked", action="store_true", help="Retry blocked jobs, including uncertain calls")
    run.add_argument("--evaluate", type=positive_int, metavar="N", help="Screen up to N queued repositories first")
    run.add_argument("--evaluation-model")
    run.add_argument("--provider", choices=["agy", "copilot"])
    run.add_argument("--model")
    run.add_argument("--effort", "--reasoning-effort")
    run.add_argument("--review-model")
    run.add_argument("--review-effort", choices=review.EFFORTS)
    run.add_argument("--runtime", default="auto", choices=["auto", *(offline_runtimes.IMAGES if os.name == "nt" else plan.AUTOMATIC_RUNTIMES)])
    run.add_argument("--deps", default="auto", choices=environment.PROFILES)
    run.add_argument("--postgres", action="store_true")
    run.add_argument("--no-cache", action="store_true")
    run.add_argument("--repairs", type=int, choices=range(repair.MAX_REPAIRS + 1), default=repair.MAX_REPAIRS)
    run.add_argument("--max-attempts", type=positive_int, help="New engineering attempts across all jobs")
    run.add_argument("--max-calls", type=positive_int, help="New model sessions across all stages")
    run.add_argument("--max-tokens", type=positive_int, help="Stop after this many reported tokens")
    run.add_argument("--max-repos", type=positive_int, help="Target mode evaluation cap")
    if os.name == "nt":
        run.add_argument("--fresh-repos", action="store_true",
                         help="Use only unseen repositories for a target batch")
    run.add_argument("--discover-repos", action=argparse.BooleanOptionalAction, default=True)
    run.add_argument("--discover-contributors", action=argparse.BooleanOptionalAction, default=True)
    for option in ("rounds", "scan-size", "checks", "min-merges", "min-repos", "days"):
        run.add_argument("--" + option, type=positive_int)
    ui = commands.add_parser("ui", help="Open the local dashboard")
    ui.add_argument("--no-browser", action="store_true")
    args = parser.parse_args(argv)
    if args.action == "opportunities":
        try:
            return opportunities.run(root, args)
        except (OSError, ValueError, sqlite3.Error, RuntimeError, subprocess.SubprocessError) as error:
            print(f"Discovery stopped: {error}", file=sys.stderr)
            return 1
    if args.action == "ui":
        from dashboard.server import serve
        return serve(root, not args.no_browser)
    if args.action == "run":
        if args.target_patches:
            if args.evaluate:
                parser.error("Use --max-repos with --target-patches instead of --evaluate")
            args.limit = args.target_patches
        else:
            args.max_attempts = args.max_attempts or 3
            args.max_calls = args.max_calls or 12
            args.max_tokens = args.max_tokens or 500_000
    preview = args.action == "status" or args.dry_run
    if args.action == "run" and ((args.evaluate and args.dry_run) or (args.evaluation_model and not args.evaluate and not args.target_patches)):
        parser.error("--evaluate requires a live run and --evaluation-model requires --evaluate")
    try:
        with state(root / "workspace/orchestration/state.sqlite3", readonly=preview) as db:
            if args.action == "status":
                status(db)
                return 0
            if args.target_patches and not preview:
                config = target_options(root, args)
                check_target_images(config)
                outcome = asyncio.run(run_target(root, db, config, universal=os.name == 'nt'))
                return int(outcome != "COMPLETED")
            if os.name == "nt":
                args.universal = True
                args.runtime = offline_runtimes.selected(args.runtime)
            journal = Journal(db, args)
            try:
                return asyncio.run(process(root, args, journal))
            finally:
                if not preview:
                    print(journal.summary())
    except KeyboardInterrupt:
        print("Interrupted. Rerun to resume saved work.", file=sys.stderr)
        return 130
    except (OSError, ValueError, KeyError, RuntimeError, sqlite3.Error, subprocess.SubprocessError) as error:
        print(f"David stopped: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
