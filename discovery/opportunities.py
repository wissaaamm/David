"""Collect and preview ranked leads without changing the engineering queue."""

from contextlib import closing
import json
import re
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory

from discovery import leads, shortlist
from discovery.find_repos import (GitHubUnavailable, REPO_LINK, exclusive_update, github_client,
                                  positive_int, read_repos)
from evaluate.github_evidence import GitHubEvidence
from evaluate.inspection import BareSource, Codex

QUERY = """
query($owner: String!, $name: String!) {
  repository(owner: $owner, name: $name) {
    isPrivate isDisabled isArchived hasIssuesEnabled diskUsage
    licenseInfo { spdxId }
    issues(first: 30, states: OPEN, orderBy: {field: UPDATED_AT, direction: DESC}) {
      nodes {
        number title body assignees(first: 1) { totalCount }
        labels(first: 25) { nodes { name } pageInfo { hasNextPage } }
      }
    }
    pullRequests(first: 30, states: [OPEN, MERGED], orderBy: {field: UPDATED_AT, direction: DESC}) {
      nodes { title state url }
    }
  }
}
"""
POLICY = re.compile(r"\b(?:ai|llms?|chatgpt|copilot|generative models?|machine.generated)\b", re.I)
LICENSE = re.compile(r"MIT|Apache-2\.0|ISC|BSD-[23]-Clause|Unlicense|MPL-2\.0|Zlib|BSL-1\.0|"
                     r"(?:A?GPL|LGPL)-[23]\.[01](?:-only|-or-later)?|CC0-1\.0|EPL-2\.0|0BSD")


MAX_REPO_KIB = 100 * 1024
BOILERPLATE = {"actual", "expected", "behavior", "behaviour", "result", "issue", "report",
               "steps", "reproduce", "version", "happened", "problem", "after", "before",
               "between", "while", "which", "into", "does", "bug", "error", "fails"}


def similar(a, b):
    """Compare two reports from the same repo. Never drop a lead just for sharing a function."""
    if " ".join(a.title.casefold().split()) == " ".join(b.title.casefold().split()):
        return True
    left, right = (leads.words(x.title) - BOILERPLATE for x in (a, b))
    shared = len(left & right)
    if shared < 4 or shared < 0.60 * min(len(left), len(right)):
        return False
    # Distinct quoted APIs are a strong counter-signal. Require independent body overlap.
    refs = [set(re.findall(r"\x60([\w.]+)\x60", x.title)) for x in (a, b)]
    if all(refs) and refs[0].isdisjoint(refs[1]):
        return False
    bodies = [leads.words(x.evidence) - BOILERPLATE for x in (a, b)]
    common = bodies[0] & bodies[1]
    return len(common) >= 5 and len(common - (left | right)) >= 2


def hold_duplicates(found):
    # Keep the best eligible report. Ties prefer the older issue, regardless of API order.
    def order(item):
        row = item.record()
        return (bool(item.hold), len(row["missing"]), -row["score"], item.number)

    representatives = []
    for item in sorted((f for f in found if f.number), key=order):
        match = next((other for other in representatives if similar(item, other)), None)
        if match:
            item.hold = item.hold or f"Possible duplicate of #{match.number}"
        else:
            representatives.append(item)


def collect(repo, github, *, source_factory=BareSource):
    if not REPO_LINK.fullmatch("https://github.com/" + repo) or repo.split("/")[-1] in (".", "..", ""):
        raise ValueError("Invalid repository name")
    meta = github.repository(repo, QUERY)
    if any(meta[k] for k in ("isPrivate", "isDisabled", "isArchived")) or not meta["hasIssuesEnabled"]:
        return [], "Unavailable for public issue contributions"
    if (meta.get("diskUsage") or 0) > MAX_REPO_KIB:
        return [], f"Repository size {meta['diskUsage']} KiB exceeds {MAX_REPO_KIB} KiB sampling limit"
    if not LICENSE.fullmatch((meta["licenseInfo"] or {}).get("spdxId") or ""):
        return [], "Check license manually"
    if POLICY.search(github.contribution_guide(repo)):
        return [], "Check the project's model assistance policy manually"

    issues = []
    candidates = [(kind, item) for item in meta["issues"]["nodes"] if (kind := leads.issue_kind(item))]
    for kind, item in sorted(candidates, key=leads.discussion_priority)[:6]:
        issue = github.issue(repo, item["number"])
        if issue:
            issues.append((kind, issue))

    with TemporaryDirectory(prefix="david-leads-") as temp:
        source = source_factory(temp, repo)
        head = github.client.get(f"/repos/{repo}/commits/{source.commit}")
        changed = {file["filename"] for file in head.get("files", [])}
        paths, tests = leads.source_paths(source, issues, changed)
        windows = leads.read_windows(source, paths)
        found = [leads.issue_lead(repo, source.commit, kind, issue, windows, tests)
                 for kind, issue in issues]
        found.extend(leads.source_leads(repo, source.commit, windows, tests))

    records = {}
    reported = {(lead.path, lead.symbol) for lead in found if lead.number and lead.symbol}
    for lead in found:
        for pr in meta["pullRequests"]["nodes"]:
            overlap = leads.words(pr["title"]) & leads.words(lead.title)
            if (pr["title"].lower() == lead.title.lower() or len(overlap) >= 3
                    or (len(lead.symbol) >= 5 and lead.symbol.lower() in leads.words(pr["title"]))):
                lead.hold = lead.hold or f"Check competing work at {pr['url']}"
                break
    hold_duplicates(found)
    for lead in found:
        if not lead.number and (lead.path, lead.symbol) in reported:
            continue
        record = lead.record()
        previous = records.get(record["key"])
        if not previous or record["score"] > previous["score"]:
            records[record["key"]] = record
    return list(records.values()), ""


def scan_repos(root, db, github, limit, model, token_limit, *, collect_repo=None, progress=False):
    # Rotate through the full repository list, independently of the bug evaluator's flags.
    repos = read_repos(root / "repos.md")
    seen = {r[0].lower(): r[1] for r in db.execute("SELECT repo,max(scan) FROM visits GROUP BY repo")}
    repos.sort(key=lambda name: seen.get(name.lower(), 0))
    records, warnings, visited = [], [], []
    for repo in repos[:limit]:
        try:
            rows, reason = (collect_repo or collect)(repo, github)
        except GitHubUnavailable:
            warnings.append("GitHub access or rate limit stopped this scan")
            break
        except (OSError, ValueError, KeyError, subprocess.TimeoutExpired) as error:
            if isinstance(error, OSError) and re.search(r"rate limit|bad credentials|unauthorized", str(error), re.I):
                warnings.append("GitHub access or rate limit stopped this scan")
                break
            reason = f"Evidence unavailable ({type(error).__name__})"
            rows = []
        visited.append(repo)
        if reason:
            warnings.append(f"{repo} — {reason}")
        records.extend(rows)
        if progress:
            print(f"Scanned {len(visited)}/{min(limit, len(repos))} repositories, "
                  f"{len(records)} leads, {len(warnings)} skipped", file=sys.stderr, flush=True)
    return shortlist.save_scan(db, records, warnings, model, token_limit, visited)


def configure(commands):
    cmd = commands.add_parser("opportunities", help="Preview or scan contribution leads across all languages")
    operation = cmd.add_mutually_exclusive_group()
    operation.add_argument("--scan", type=positive_int, metavar="N", help="Scan N queued public repos via GitHub")
    operation.add_argument("--resume", type=positive_int, metavar="ID", help="Continue the saved review budget")
    operation.add_argument("--show", type=positive_int, metavar="ID", help="Inspect a previous scan offline")
    cmd.add_argument("--model", help="Opt in to shortlist review with this Codex model during --scan")
    cmd.add_argument("--max-tokens", type=positive_int, default=20000, help="Stop between calls at this token count")
    cmd.add_argument("--json", action="store_true", help="Print the full scan as JSON")
    cmd.add_argument("--progress", action="store_true", help="Report live repository counts on stderr")


def run(root, args):
    if args.model and (not args.scan or not re.fullmatch(r"[\w][\w.-]{0,99}", args.model)):
        raise ValueError("Supply a valid --model only with --scan")
    scan = args.show
    if args.scan or args.resume:
        path = shortlist.database(root)
        with exclusive_update(path), closing(shortlist.open_store(root)) as db:
            if args.scan:
                github = GitHubEvidence(github_client(require_auth=True))
                scan = scan_repos(root, db, github, args.scan, args.model, args.max_tokens, progress=args.progress)
            else:
                scan = args.resume
            model = shortlist.snapshot(db, scan)["model"]
            if model:
                executable = shutil.which("codex")
                if executable:
                    client = Codex(executable, None, model, effort="low", review_role=shortlist.ROLE)
                    shortlist.review(db, scan, client)
                else:
                    print(f"Codex unavailable. Resume scan {scan} later.", file=sys.stderr)
    info = shortlist.preview(root, scan)
    if args.json:
        print(json.dumps(info))
    elif not info:
        print("No saved opportunities. Use --scan N to collect a first batch.")
    else:
        print(f"Scan {info['id']} | {info['calls']} model calls | {info['tokens']} reported tokens")
        if info["tokens_per_investigate"] is not None:
            print(f"{info['tokens_per_investigate']} tokens per new INVESTIGATE verdict")
        if info["batch_states"]:
            print("Review batches:", ", ".join(info["batch_states"]))
        if info["uncertain"]:
            print("Unconfirmed model usage. No further calls allowed in this scan.")
        for warning in info["warnings"]:
            print(warning)
        for row in info["leads"]:
            why = row["hold"] or ", ".join(row["missing"]) or row.get("selection") or row.get("deferred", "Below shortlist")
            result = row.get("assessment", {}).get("verdict", "Unreviewed")
            title = " ".join(row["title"].split())
            print(f"{row['score']:3} {row['repo']} {row['kind']} | {ascii(title)} | {why} | {result}")
    return 0
