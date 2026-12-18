"""Screen discovered repositories and generate internal bug reports."""

import argparse
import html
import json
import logging
import os
import re
import shutil
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from urllib.parse import quote

from discovery.find_repos import GitHub, mark_repos, positive_int, read_repo_flags, read_repos
from evaluate.github_evidence import GitHubEvidence, availability
from evaluate.inspection import BareSource, Codex, INSPECT, INSPECT_PROMPT, TRIAGE, TRIAGE_PROMPT


ROOT = Path(__file__).resolve().parents[1]
CONFIDENCE = {"high": 0, "medium": 1, "low": 2}
FIX_SIZE = {"small": 0, "medium": 1, "large": 2, "unknown": 3}


def inspect_issue(github, codex, repo, issue, source):
    context = {
        "repository": repo, "issue": issue, "commit": source.commit,
        "file_listing": source.file_listing(issue),
        "source_excerpts": [],
    }
    for remaining in (2, 1, 0):
        response = codex.ask(
            INSPECT_PROMPT, context | {"remaining_request_rounds": remaining}, INSPECT,
        )
        if response["report"] is not None and not response["requests"]:
            break
        if not remaining or response["report"] is not None or not response["requests"]:
            raise ValueError("Codex did not provide a report or a valid source request")
        budget = 40_000
        for request in response["requests"]:
            excerpt = source.excerpt(request["path"], request["start"], request["end"])
            budget -= len(json.dumps(excerpt))
            if budget < 0:
                excerpt = {"path": request["path"], "error": "Round exceeded the excerpt budget"}
            context["source_excerpts"].append(excerpt)

    report = response["report"]
    supplied = [excerpt for excerpt in context["source_excerpts"] if "lines" in excerpt]
    report["evidence"] = [
        ref for ref in report["evidence"]
        if ref["explanation"].strip() and any(
            ref["path"] == excerpt["path"]
            and excerpt["start"] <= ref["start"] <= ref["end"] <= excerpt["end"]
            for excerpt in supplied
        )
    ]
    discussion_urls = {issue["url"], *(comment["url"] for comment in issue["comments"])}
    if report["reproduction"] != "ISSUE_DISCUSSION" or report["reproduction_url"] not in discussion_urls:
        report.update(reproduction="NEEDS_VERIFICATION", reproduction_url="")

    if report["status"] == "READY":
        required = ("expected", "actual", "root_cause", "fix", "regression_test")
        if (
            not report["evidence"] or any(not report[field].strip() for field in required)
            or report["fix_size"] in {"large", "unknown"} or report["confidence"] == "low"
        ):
            report.update(status="NEEDS_INVESTIGATION", reason="The report lacks enough evidence for a focused fix.")
        else:
            current = github.issue(repo, issue["number"])
            reason = availability(current)
            if reason:
                status = "ALREADY_ADDRESSED" if "linked as a fix" in reason else "REJECTED"
                if current and current["incomplete_pr_history"] and reason.startswith("GitHub"):
                    status = "NEEDS_INVESTIGATION"
                report.update(status=status, reason=reason)
            elif (
                issue["updated_at"] != current["updated_at"]
                or current["related_prs"] != issue["related_prs"]
                or current["comments"] != issue["comments"]
            ):
                report.update(
                    status="NEEDS_INVESTIGATION",
                    reason="The issue discussion or related PRs changed during evaluation.",
                )
    return report | {"issue_number": issue["number"], "title": issue["title"], "commit": source.commit}


def evaluate_repository(repo, github, codex, clone_root, open_source=BareSource, *, metadata=None):
    if metadata is None:
        metadata = github.metadata(repo)
    if any(metadata[key] for key in ("isPrivate", "isArchived", "isDisabled")) or not metadata["hasIssuesEnabled"]:
        return "The repository is unavailable for public issue evaluation.", []
    guide = github.contribution_guide(repo)
    issues = {}
    numbers = github.recent_bugs(repo, metadata)
    for number in numbers:
        issue = github.issue(repo, number)
        if not availability(issue):
            issues[number] = issue
    if not issues:
        return f"No eligible issues among {len(numbers)} recent bug candidates.", []

    triage = codex.ask(
        TRIAGE_PROMPT, {"repository": repo, "guide": guide[:60_000], "issues": list(issues.values())}, TRIAGE,
    )
    if triage["decision"] == "DISALLOWED":
        excerpt = triage["policy_quote"].strip()
        if triage["leads"] or not excerpt or excerpt not in guide[:60_000]:
            raise ValueError("Codex did not cite the stated contribution restriction")
        return f"Contribution guide disallows AI assistance. “{excerpt}”", []
    leads = list(dict.fromkeys(triage["leads"]))
    if any(number not in issues for number in leads):
        raise ValueError("Codex recommended an issue outside the eligible set")
    if not leads:
        return triage["reason"].strip() or "Codex identified no promising issues.", []

    logging.info("Cloning %s to inspect %d leads.", repo, len(leads))
    with TemporaryDirectory(dir=clone_root, prefix="source-") as temporary:
        source = open_source(temporary, repo)
        reports = []
        for number in leads:
            logging.info("Inspecting %s#%d at %s.", repo, number, source.commit[:12])
            reports.append(inspect_issue(github, codex, repo, issues[number], source))
    return f"Investigated {len(reports)} of {len(issues)} eligible issues.", reports


def open_state(path):
    state = sqlite3.connect(path)
    state.execute("PRAGMA foreign_keys = ON")
    state.executescript("""
        CREATE TABLE IF NOT EXISTS repositories (
            repo TEXT PRIMARY KEY COLLATE NOCASE,
            complete INTEGER NOT NULL,
            reason TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS candidates (
            repo TEXT NOT NULL COLLATE NOCASE REFERENCES repositories(repo),
            issue INTEGER NOT NULL,
            report TEXT NOT NULL,
            PRIMARY KEY (repo, issue)
        );
    """)
    return state


def next_repos(state, repos, size):
    previous = dict(state.execute("SELECT LOWER(repo), complete FROM repositories"))
    retry = [repo for repo in repos if previous.get(repo.lower()) == 0]
    fresh = [repo for repo in repos if repo.lower() not in previous]
    return (retry + fresh)[:size]


def store_evaluation(state, repo, complete, reason, reports):
    state.execute(
        "INSERT INTO repositories VALUES (?, ?, ?) "
        "ON CONFLICT(repo) DO UPDATE SET complete=excluded.complete, reason=excluded.reason",
        (repo, complete, reason),
    )
    state.execute("DELETE FROM candidates WHERE repo = ?", (repo,))
    state.executemany(
        "INSERT INTO candidates VALUES (?, ?, ?)",
        ((repo, report["issue_number"], json.dumps(report)) for report in reports),
    )


def markdown_text(value):
    clean = " ".join(value.split())
    return re.sub(r"([\\`*_\[\]()!~|])", r"\\\1", html.escape(clean))


def ranking(item):
    repo, report = item
    return (report["status"] != "READY", CONFIDENCE[report["confidence"]], FIX_SIZE[report["fix_size"]],
            repo.lower(), report["issue_number"])


def write_report(state, path):
    candidates = [
        (repo, json.loads(report))
        for repo, report in state.execute("SELECT repo, report FROM candidates")
    ]
    candidates.sort(key=ranking)
    ready = sum(report["status"] == "READY" for _, report in candidates)
    lines = ["# Final candidates", "", f"{ready} ready out of {len(candidates)} inspected issues.", ""]
    for repo, report in candidates:
        number = report["issue_number"]
        base_url = f"https://github.com/{repo}"
        lines.extend([
            f'## {report["status"]} · {repo} #{number}', "",
            f'[{markdown_text(report["title"])}]({base_url}/issues/{number})',
            "", f'Commit `{report["commit"]}` · {report["confidence"]} confidence · {report["fix_size"]} fix', "",
        ])
        fields = (
            ("Assessment", "reason"), ("Expected behavior", "expected"), ("Actual behavior", "actual"),
            ("Likely root cause", "root_cause"), ("Proposed fix", "fix"), ("Regression test plan", "regression_test"),
        )
        for label, key in fields:
            if report[key].strip():
                lines.extend([f"**{label}**", "", markdown_text(report[key]), ""])
        if report["evidence"]:
            lines.extend(["**Pinned source evidence**", ""])
            for ref in report["evidence"]:
                url = (
                    f'{base_url}/blob/{report["commit"]}/{quote(ref["path"])}'
                    f'#L{ref["start"]}-L{ref["end"]}'
                )
                lines.append(f'- [{markdown_text(ref["path"])}]({url}) — {markdown_text(ref["explanation"])}')
            lines.append("")
        if report["reproduction"] == "ISSUE_DISCUSSION":
            url = report["reproduction_url"]
            if re.fullmatch(re.escape(f"{base_url}/issues/{number}") + r"(?:#issuecomment-\d+)?", url, re.I):
                lines.extend([f"[Reproduction evidence in the issue discussion]({url})", ""])
                continue
        lines.extend(["Reproduction still needs verification.", ""])
    lines.extend(["## Repository outcomes", ""])
    for repo, complete, reason in state.execute("SELECT repo, complete, reason FROM repositories ORDER BY LOWER(repo)"):
        status = "Complete" if complete else "Retry pending"
        lines.append(f"- [{repo}](https://github.com/{repo}) · {status}. {markdown_text(reason)}")

    with NamedTemporaryFile(dir=path.parent, delete=False) as output:
        temporary = Path(output.name)
    try:
        temporary.write_text("\n".join(lines) + "\n", encoding="utf-8")
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)
    return len(candidates), ready


def run_batch(state, repos, size, github, codex, clone_root, report_path, repo_file=None, *, only=None, metadata=None):
    if repo_file is None:
        batch = next_repos(state, repos, size)
    else:
        batch = [repo for repo, (_, done) in read_repo_flags(repo_file).items()
                 if not done and (only is None or repo == only)][:size]
    logging.info("Screening %d repositories.", len(batch))
    evaluated = failures = 0
    counts = None
    for index, repo in enumerate(batch, 1):
        complete = False
        with state:
            state.execute("BEGIN IMMEDIATE")
            prior = state.execute("SELECT complete FROM repositories WHERE repo = ?", (repo,)).fetchone()
            if repo_file is None and prior and prior[0]:
                continue
            logging.info("[%d/%d] Screening %s.", index, len(batch), repo)
            try:
                reason, reports = evaluate_repository(repo, github, codex, clone_root,
                                                      metadata=metadata if repo == only else None)
            except (OSError, ValueError, KeyError, subprocess.TimeoutExpired) as exc:
                logging.error("%s will be retried: %s", repo, exc)
                store_evaluation(state, repo, False, str(exc), [])
                failures += 1
            else:
                store_evaluation(state, repo, True, reason, reports)
                logging.info("%s: %s", repo, reason)
                evaluated += 1
                complete = True
        if repo_file is not None and complete:
            mark_repos(repo_file, [repo], processed=True)
        with state:
            state.execute("BEGIN IMMEDIATE")
            counts = write_report(state, report_path)
    if counts is None:
        with state:
            state.execute("BEGIN IMMEDIATE")
            counts = write_report(state, report_path)
    return evaluated, failures, *counts


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--batch-size", type=positive_int, default=5)
    parser.add_argument("--model", help="Override the configured Codex model")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    try:
        repo_file = ROOT / "repos.md"
        repos = read_repos(repo_file)
        gh, executable = shutil.which("gh"), shutil.which("codex")
        if not gh or not executable or not shutil.which("git"):
            raise OSError("The evaluator needs gh, codex, and git on PATH")
        github = GitHubEvidence(GitHub(cli=gh))
        codex = Codex(executable, ROOT, args.model)
        workspace = ROOT / "workspace" / "evaluation"
        workspace.mkdir(parents=True, exist_ok=True)
        with closing(open_state(workspace / "state.sqlite3")) as state:
            evaluated, failures, reports, ready = run_batch(
                state, repos, args.batch_size, github, codex, workspace, ROOT / "data" / "final-candidates.md",
                repo_file,
            )
    except KeyboardInterrupt:
        print("Evaluation canceled. Saved evaluations will be reused on the next run.", file=sys.stderr)
        return 130
    except (OSError, ValueError, sqlite3.Error) as exc:
        print(f"Evaluation failed: {exc}", file=sys.stderr)
        return 1
    print(f"Completed {evaluated} repositories, {failures} pending retry. Wrote {reports} reports, {ready} ready.")
    return int(failures > 0)


if __name__ == "__main__":
    raise SystemExit(main())
