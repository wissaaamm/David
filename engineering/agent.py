"""List engineering models or run one explicit task against a pinned public snapshot."""

import argparse
import asyncio
from functools import partial
import json
import subprocess
import sys
import tomllib
from pathlib import Path
from tempfile import mkdtemp

from engineering import environment, plan as planning, repair, reproduction, review, runner, verify
from engineering.providers import Provider, select_model
from engineering.sandbox import IMAGES


CONFIG = runner.ROOT / "engineering.local.toml"
RUNS = runner.ROOT / "workspace" / "engineering"


class RunStopped(RuntimeError):
    def __init__(self, reason, message):
        super().__init__(message)
        self.reason = reason


def settings(args, path=CONFIG):
    config = {}
    if path.exists():
        with path.open("rb") as stream:
            config = tomllib.load(stream).get("engineering", {})
    if not isinstance(config, dict) or any(
        key not in {"provider", "model", "effort"} or not isinstance(value, str)
        for key, value in config.items()
    ):
        raise ValueError("Expected [engineering] with string provider, model and effort settings")
    saved = config.get("provider", "copilot")
    provider = args.provider if args.provider is not None else saved
    if provider not in {"copilot", "agy"}:
        raise ValueError(f"Unsupported engineering provider {provider!r}")
    if provider != saved:
        config = {}
    model = args.model if args.model is not None else config.get("model", "")
    effort = args.effort
    if effort is None and model == config.get("model"):
        effort = config.get("effort")
    return provider, model, effort


def connection(provider):
    try:
        if provider == "agy":
            from engineering.providers.agy import connect
        else:
            from engineering.providers.copilot import connect
    except ModuleNotFoundError as error:
        raise RuntimeError("Install engineering/requirements.txt in the active Python environment.") from error
    return connect()


async def execute(provider: Provider, args, requested, runs=RUNS, *, effort=None, details=None, journal=None):
    models = await provider.list_models()
    if args.list_models:
        for model in models:
            flags = f"\t--model {model.family} --effort {model.effort}" if model.effort else ""
            print(f"{model.id}\t{model.name}{flags}")
        return
    if effort is not None and args.model is None and args.effort is not None:
        # An effort override can also change a saved, fully qualified AGY ID.
        requested = next((m.family for m in models if m.id == requested), requested)
    model = select_model(models, requested, effort)
    if args.check_model:
        await provider.check_model(model)
        print(f"{args.provider} / {model} selected. No prompt sent.")
        return

    runs.mkdir(parents=True, exist_ok=True)
    directory = Path(mkdtemp(prefix="run-", dir=runs))
    if journal:
        journal.artifacts(directory)
    print(f"Using {args.provider} / {model}. Saving to {directory}", flush=True)
    report = dict(provider=args.provider, model=model, repository=args.repo, commit=args.commit,
                  runtime=args.runtime, deps=args.deps, postgres=args.postgres, status="incomplete")
    report["effort"] = next(m.effort for m in models if m.id == model)
    if details is None:
        details = {}
    report["preflight"] = details
    started = False
    reviewer = None
    source = None

    def planner(tree, selection, blob):
        nonlocal reviewer, source
        if args.auto_plan:
            args.plan = planning.from_tree(args, tree, selection, blob, args.evaluation)
            if (selection.runtime == "python" and args.expected_failure is None
                    and args.evaluation.get("python_example") is not None):
                source, _ = reproduction.example(args.evaluation, args.plan.sources)
        args.plan.check_target(args.repo, args.commit, selection.runtime)
        if source is None:
            planning.save(args.plan, directory / "plan.json")
        if args.review:
            reviewer = partial(review.review, tree=tree, model=args.review_model,
                               effort=args.review_effort or "medium", journal=journal)
        return args.plan

    planned = getattr(args, "auto_plan", False) or getattr(args, "plan", None) is not None
    options = dict(profile=args.deps, postgres=args.postgres, details=details,
                   refresh=getattr(args, "refresh_deps", False))
    try:
        if planned:
            (directory / "task.txt").write_text(args.task, encoding="utf-8")
            with runner.preflighted_repository(args.repo, args.commit, args.runtime,
                                               planner=planner, **options) as fresh:
                seed = None
                if source is not None:
                    args.plan, seed = reproduction.capture(fresh, args.plan, source, directory)
                    planning.save(args.plan, directory / "plan.json")
                started = True
                report.update(runtime=details["runtime"], deps=details["profile"])
                verdict = await repair.run(provider, args.task, args.plan, fresh, directory, report,
                                           repairs=args.repairs, use_cache=not args.no_cache,
                                           reviewer=reviewer, journal=journal, seed=seed)
            stop = report["stop_reason"]
            if not verdict["verified"]:
                raise RunStopped(stop, f"Verification stopped ({stop}): {verdict['reason']}")
            if args.review and report.get("review_decision") != "APPROVE":
                raise RunStopped(stop, f"Review stopped ({stop}): {report.get('review_decision')}")
        else:
            with runner.agent_session(args.repo, args.commit, args.runtime, **options) as agent:
                started = True
                await repair.propose(provider, model, args.task, agent, directory, report)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        if not started:
            report["status"] = "blocked"
            details.update(status="BLOCKED", reason=str(error)[:1000])
        raise
    finally:
        report.update(runtime=details.get("runtime", args.runtime), deps=details.get("profile", args.deps))
        (directory / "result.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(report.get("review_decision") or report.get("verification_status", report["status"]))
    return directory


async def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--provider", choices=["copilot", "agy"])
    parser.add_argument("--model", help="Model ID or Antigravity model family from --list-models")
    parser.add_argument("--effort", "--reasoning-effort", help="Antigravity effort from --list-models")
    actions = parser.add_mutually_exclusive_group(required=True)
    actions.add_argument("--list-models", action="store_true")
    actions.add_argument("--check-model", action="store_true")
    actions.add_argument("--task", help="One engineering assignment for the selected model")
    actions.add_argument("--issue", type=int, help="Plan, fix and verify one locally evaluated READY issue")
    parser.add_argument("--repo", help="Public GitHub owner/repository")
    parser.add_argument("--commit", help="Full commit SHA")
    parser.add_argument("--runtime", choices=["auto", *IMAGES], default="auto")
    parser.add_argument("--deps", choices=environment.PROFILES, default="auto")
    parser.add_argument("--refresh-deps", action="store_true", help="Refresh the cached Python wheels")
    parser.add_argument("--postgres", action="store_true")
    plans = parser.add_mutually_exclusive_group()
    plans.add_argument("--verify-plan", type=Path, help="Trusted local JSON test plan for independent replay")
    plans.add_argument("--auto-plan", action="store_true", help="Generate a verification plan for --task")
    parser.add_argument("--expected-failure", help="Original failure fragment for automatic planning")
    parser.add_argument("--no-cache", action="store_true", help="Bypass verification baseline reuse")
    parser.add_argument("--repairs", type=int, choices=range(repair.MAX_REPAIRS + 1),
                        help="Extra attempts shared by verification failures and review requests (default 2)")
    parser.add_argument("--review", action="store_true", help="Review verified patches and repair blocking findings")
    parser.add_argument("--review-model", help="Codex reviewer model, defaults to your Codex model")
    parser.add_argument("--review-effort", choices=review.EFFORTS, help="Reviewer reasoning effort (default medium)")
    args = parser.parse_args(argv)
    if args.issue is not None:
        if args.verify_plan:
            parser.error("--issue automatically generates a plan. Use --task for a manual plan")
        args.auto_plan = True
    if args.task is not None or args.issue is not None:
        if not args.repo:
            parser.error("Supply --repo for an engineering assignment")
    elif args.verify_plan or args.auto_plan:
        parser.error("Verification requires an engineering assignment")
    if args.no_cache and not (args.verify_plan or args.auto_plan):
        parser.error("--no-cache requires verification")
    if args.review and not (args.verify_plan or args.auto_plan):
        parser.error("--review requires --issue, --auto-plan or --verify-plan")
    if (args.review_model or args.review_effort) and not args.review:
        parser.error("Reviewer options require --review")
    if args.repairs and not (args.verify_plan or args.auto_plan):
        parser.error("--repairs requires verification")
    if args.repairs is None:
        args.repairs = repair.MAX_REPAIRS if args.verify_plan or args.auto_plan else 0
    if args.expected_failure is not None and not args.auto_plan:
        parser.error("--expected-failure requires automatic planning")
    try:
        if args.issue is not None or args.task is not None:
            args.evaluation = planning.assignment(args)
        if args.verify_plan:
            args.plan = verify.load_plan(args.verify_plan)
            args.plan.check_target(args.repo, args.commit, args.runtime)
        args.provider, requested, effort = settings(args)
        if not args.list_models and not requested:
            parser.error("Choose a model with --model or engineering.local.toml")
        async with connection(args.provider) as provider:
            await execute(provider, args, requested, effort=effort)
    except (ImportError, OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        parser.exit(1, f"Engineering failed: {error or type(error).__name__}\n")


if __name__ == "__main__":
    asyncio.run(main())
