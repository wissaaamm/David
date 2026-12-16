"""List engineering models or run one explicit task against a pinned public snapshot."""

import argparse
import asyncio
import json
import subprocess
import sys
import tomllib
from dataclasses import asdict
from pathlib import Path
from tempfile import mkdtemp

from engineering import environment, runner
from engineering.providers import Provider, select_model
from engineering.sandbox import IMAGES


CONFIG = runner.ROOT / "engineering.local.toml"
RUNS = runner.ROOT / "workspace" / "engineering"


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


async def execute(provider: Provider, args, requested, runs=RUNS, *, effort=None, details=None):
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
    print(f"Using {args.provider} / {model}. Saving to {directory}", flush=True)
    report = dict(provider=args.provider, model=model, repository=args.repo, commit=args.commit,
                  runtime=args.runtime, deps=args.deps, postgres=args.postgres, status="incomplete")
    report["effort"] = next(m.effort for m in models if m.id == model)
    if details is None:
        details = {}
    report["preflight"] = details
    started = False
    try:
        with runner.agent_session(args.repo, args.commit, args.runtime,
                                  profile=args.deps, postgres=args.postgres, details=details,
                                  refresh=getattr(args, "refresh_deps", False),
                                  targeted=getattr(args, "targeted", None)) as agent:
            started = True
            try:
                result = await provider.run(model, args.task, agent.call)
                report.update(asdict(result))
            finally:
                patch = agent.call("get_diff", {})
                (directory / "changes.patch").write_bytes(patch.encode("utf-8"))
            report["status"] = "unverified_patch" if patch else "no_changes"
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        if not started:
            report["status"] = "blocked"
            details.update(status="BLOCKED", reason=str(error)[:1000])
        raise
    finally:
        report.update(runtime=details.get("runtime", args.runtime), deps=details.get("profile", args.deps))
        (directory / "result.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(report["status"])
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
    parser.add_argument("--repo", help="Public GitHub owner/repository")
    parser.add_argument("--commit", help="Full commit SHA")
    parser.add_argument("--runtime", choices=["auto", *IMAGES], default="auto")
    parser.add_argument("--deps", choices=environment.PROFILES, default="auto")
    parser.add_argument("--refresh-deps", action="store_true", help="Refresh the cached Python wheels")
    parser.add_argument("--postgres", action="store_true")
    parser.add_argument("--verify-plan", type=Path, help="Trusted local JSON test plan for independent replay")
    parser.add_argument("--no-cache", action="store_true", help="Bypass baseline reuse with --verify-plan")
    args = parser.parse_args(argv)
    if args.task is not None and not all((args.task.strip(), args.repo, args.commit)):
        parser.error("A task requires --repo, --commit and nonempty --task")
    if args.verify_plan and not args.task or args.no_cache and not args.verify_plan:
        parser.error("--verify-plan requires a task and --no-cache requires --verify-plan")
    try:
        if args.verify_plan:
            from engineering import verify
            plan = verify.load_plan(args.verify_plan)
            args.targeted = plan.targeted
            args.task += (f"\nCreate the regression in a new file {plan.test}. "
                          f"Only edit these implementation files: {', '.join(plan.sources)}. "
                          "Leave existing tests and test configuration unchanged.")
        args.provider, requested, effort = settings(args)
        if not args.list_models and not requested:
            parser.error("Choose a model with --model or engineering.local.toml")
        try:
            if args.provider == "agy":
                from engineering.providers.agy import connect
            else:
                from engineering.providers.copilot import connect
        except ModuleNotFoundError as error:
            raise RuntimeError("Install engineering/requirements.txt in the active Python environment.") from error

        details = {}
        async with connect() as provider:
            directory = await execute(provider, args, requested, effort=effort, details=details)
        if args.verify_plan and not verify.repository(args, plan, directory / "changes.patch",
                                                      directory, expected=details):
            raise SystemExit(1)
    except (ImportError, OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        parser.exit(1, f"Engineering failed: {error or type(error).__name__}\n")


if __name__ == "__main__":
    asyncio.run(main())
