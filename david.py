"""Run ranked David assignments through independent verification and review."""

import argparse
import asyncio
from contextlib import closing
import json
import re
import shutil
import sqlite3
import subprocess
import sys

from discovery.find_repos import github_client, positive_int, read_repos
from engineering import agent, environment, plan, repair, review, runner
from evaluate import evaluate_repos as evaluation
from evaluate.github_evidence import GitHubEvidence, availability
from evaluate.inspection import Codex, validate_json
from orchestration.state import BudgetStop, Journal, state


def queue(path, db, retry_blocked=False):
    """Read the evaluator's committed records, never parse the Markdown report."""
    if not path.exists():
        return []
    history = {}
    approved = set()
    if db is not None:
        for row in db.execute("SELECT lower(repo),issue,sha,status FROM jobs"):
            repo, number, sha, status = row
            history[repo, number, sha] = status
            if status == "APPROVED":
                approved.add((repo, number))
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
            except ValueError:
                continue
            status = history.get((repo.lower(), number, report["commit"]))
            if (repo.lower(), number) in approved:
                continue
            if status not in (None, "RUNNING", "PAUSED") and not (retry_blocked and status == "BLOCKED"):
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


def screen(root, args, github, journal):
    directory = root / "workspace" / "evaluation"
    directory.mkdir(parents=True, exist_ok=True)
    repo_file = root / "repos.md"
    with closing(evaluation.open_state(directory / "state.sqlite3")) as db:
        done, failures, _, ready = evaluation.run_batch(
            db, read_repos(repo_file), args.evaluate, github, Screener(journal, args.evaluation_model),
            directory, root / "data" / "final-candidates.md", repo_file)
    print(f"Evaluated {done} repositories, {failures} pending retry, {ready} READY")
    return failures


def eligibility(github, repo, number):
    metadata = github.metadata(repo)
    if any(metadata[k] for k in ("isPrivate", "isDisabled", "isArchived")) or not metadata["hasIssuesEnabled"]:
        return "Repository unavailable for public contributions"
    return availability(github.issue(repo, number))


async def engineer(root, args, repo, report, journal):
    number, sha = report["issue_number"], report["commit"]
    current = plan.candidate(repo, number, sha, state=root / "workspace/evaluation/state.sqlite3")
    if current != report:
        raise ValueError("Evaluation changed during selection")
    task = argparse.Namespace(**vars(args), repo=repo, issue=number, commit=sha,
                              task=plan.issue_task(repo, number, report), evaluation=report,
                              auto_plan=True, expected_failure=None, review=True,
                              list_models=False, check_model=False)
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


async def process(root, args, journal):
    source = root / "workspace/evaluation/state.sqlite3"
    github = None
    failed = False
    if args.evaluate:
        github = GitHubEvidence(github_client(require_auth=True))
        failed = bool(screen(root, args, github, journal))
    items = queue(source, journal.db, args.retry_blocked)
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
        if not prior:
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
    commands.add_parser("status", help="Show local job results without contacting providers")
    run = commands.add_parser("run", help="Select, engineer, verify and review public issues")
    run.add_argument("--limit", type=positive_int, default=1, help="Maximum eligible jobs (default 1)")
    run.add_argument("--dry-run", action="store_true", help="Preview the local queue offline")
    run.add_argument("--retry-blocked", action="store_true", help="Retry blocked jobs, including uncertain calls")
    run.add_argument("--evaluate", type=positive_int, metavar="N", help="Screen up to N queued repositories first")
    run.add_argument("--evaluation-model")
    run.add_argument("--provider", choices=["agy", "copilot"])
    run.add_argument("--model")
    run.add_argument("--effort", "--reasoning-effort")
    run.add_argument("--review-model")
    run.add_argument("--review-effort", choices=review.EFFORTS)
    run.add_argument("--runtime", default="auto", choices=["auto", "python", "php"])
    run.add_argument("--deps", default="auto", choices=environment.PROFILES)
    run.add_argument("--postgres", action="store_true")
    run.add_argument("--no-cache", action="store_true")
    run.add_argument("--repairs", type=int, choices=range(repair.MAX_REPAIRS + 1), default=repair.MAX_REPAIRS)
    run.add_argument("--max-attempts", type=positive_int, default=3, help="New engineering attempts across all jobs")
    run.add_argument("--max-calls", type=positive_int, default=12, help="New model sessions across all stages")
    run.add_argument("--max-tokens", type=positive_int, default=500_000, help="Stop after this many reported tokens")
    args = parser.parse_args(argv)
    preview = args.action == "status" or args.dry_run
    if args.action == "run" and ((args.evaluate and args.dry_run) or (args.evaluation_model and not args.evaluate)):
        parser.error("--evaluate requires a live run and --evaluation-model requires --evaluate")
    try:
        with state(root / "workspace/orchestration/state.sqlite3", readonly=preview) as db:
            if args.action == "status":
                status(db)
                return 0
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
