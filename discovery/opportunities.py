"""Collect ranked leads and optionally investigate and verify local patches."""

from contextlib import closing
import json
import re
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory

from discovery import competition, leads, retrieval, shortlist
from discovery.find_repos import (GitHubUnavailable, REPO_LINK, exclusive_update, github_client,
                                  positive_int, read_repos)
from evaluate.github_evidence import GitHubEvidence
from evaluate.inspection import Codex

QUERY = """
query($owner: String!, $name: String!) {
  repository(owner: $owner, name: $name) {
    isPrivate isDisabled isArchived hasIssuesEnabled diskUsage
    licenseInfo { spdxId }
    issues(first: 30, states: OPEN, orderBy: {field: UPDATED_AT, direction: DESC}) {
      nodes {
        number title body assignees(first: 1) { totalCount }
        closedByPullRequestsReferences(first: 1) { totalCount }
        labels(first: 25) { nodes { name } pageInfo { hasNextPage } }
      }
    }
    pullRequests(first: 30, states: [OPEN, MERGED], orderBy: {field: UPDATED_AT, direction: DESC}) {
      nodes { title state url body }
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
    if a.repo.casefold() != b.repo.casefold():
        return False
    left, right = (leads.words(x.title) - BOILERPLATE for x in (a, b))
    if " ".join(a.title.casefold().split()) == " ".join(b.title.casefold().split()):
        return len(left) >= 3 or (bool(a.evidence.strip()) and a.evidence.strip() == b.evidence.strip())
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


def hold_duplicates(found, other_issues=()):
    # Keep the best eligible report. Ties prefer the older issue, regardless of API order.
    def order(item):
        row = item.record()
        linked = item.hold in {"An open PR is linked as a fix.", "A merged PR is linked as a fix."}
        return (not linked, bool(item.hold), len(row["missing"]), -row["score"], item.number)

    representatives = []
    checked = {item.number for item in found}
    for item in sorted((f for f in found if f.number), key=order):
        match = next((other for other in representatives if similar(item, other)), None)
        if match:
            item.hold = item.hold or f"Possible duplicate of #{match.number}"
        else:
            representatives.append(item)
            # Compare to older open reports outside the six detailed discussions.
            # Do not treat an issue as available solely because its duplicate is newer.
            for other in other_issues:
                if other["number"] >= item.number or other["number"] in checked:
                    continue
                prior = leads.Lead(item.repo, item.commit, item.kind, other["title"][:180],
                                   number=other["number"], evidence=(other.get("body") or "")[:420])
                if similar(item, prior):
                    item.hold = item.hold or f"Possible duplicate of #{prior.number}"
                    break


def source_finding(source, hint):
    """Accept a location and observation, never caller-supplied eligibility or executable commands."""
    fields = {"repo": 150, "commit": 40, "path": 220, "title": 180, "evidence": 900, "check": 400}
    if (not isinstance(hint, dict) or hint.keys() != fields.keys() | {"line"}
            or any(not isinstance(hint[k], str) or not hint[k].strip() or len(hint[k]) > limit
                   for k, limit in fields.items())):
        raise ValueError("Invalid source lead fields")
    path, line = hint["path"], hint["line"]
    if (hint["commit"] != source.commit or not re.fullmatch("[0-9a-f]{40}", source.commit)
            or type(line) is not int or line < 1 or path not in source.files or leads.is_test(path)
            or leads.IGNORED_PATHS.intersection(path.lower().split("/"))
            or leads.SECURITY_ISSUE.search(" ".join(hint[k] for k in fields))):
        raise ValueError("Changed head or ineligible source lead")
    files = dict(source.blobs([path]))
    lines = files.get(path, b"").decode().splitlines()
    if line > len(lines):
        raise ValueError("Source location unavailable")
    symbol = next((name for text in reversed(lines[:line]) if (name := leads.declaration(text, path))), "")
    if not symbol:
        raise ValueError("No enclosing declaration")
    return leads.Lead(kind="correctness", symbol=symbol, **hint,
                      excerpt="\n".join(lines[max(0, line-5):line+4])[:700])


def check_hypothesis(row, hypothesis, github):
    """Recheck the predicted behavior, which was unknown at module selection time."""
    repo = row["repo"]
    meta = github.repository(repo, QUERY)
    item = leads.Lead(repo, row["commit"], "correctness", hypothesis["title"], row["path"],
                      row["line"], row["symbol"], evidence=hypothesis["counterexample"],
                      check=hypothesis["expected"], match=row["match"])
    for issue in meta["issues"]["nodes"]:
        other = leads.Lead(repo, row["commit"], "bug", issue["title"], evidence=issue.get("body") or "")
        explicit = re.search(r"\b" + re.escape(item.symbol) + r"\b", other.title)
        if (similar(item, other) or item.title.casefold() == other.title.casefold()
                or explicit and leads.terms(item.title) & leads.terms(other.title) - leads.terms(item.symbol)):
            raise ValueError(f"Potential duplicate of issue #{issue['number']}")
    competition.assess(repo, github, [item], {}, meta["pullRequests"]["nodes"])
    if item.hold:
        raise ValueError(item.hold)


def collect(repo, github, *, source_factory=retrieval.DiscoverySource, cache_dir=None, hint=None,
            automatic=False, explore=False):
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
    if automatic:
        candidates = [(kind, item) for kind, item in candidates if kind == "bug"]
    candidates.sort(key=leads.discussion_priority)
    if automatic:
        # Spend the six discussion reads on available reports first. Retain the
        # full list for duplicate checks, and recheck all links before eligibility.
        candidates.sort(key=lambda pair: bool(pair[1].get("closedByPullRequestsReferences", {}).get("totalCount")))
    # If the primary reports are tied up, use the remaining discussion allowance
    # on independent reports, without dropping linked fixes from duplicate checks.
    queue = candidates[:6]
    if explore and automatic:
        queue += [(kind, item) for kind, item in candidates[6:]
                  if not item["assignees"]["totalCount"]
                  and not item.get("closedByPullRequestsReferences", {}).get("totalCount")
                  and leads.failure_signals(item["title"], item.get("body") or "") == 2][:3]
    for kind, item in queue:
        issue = github.issue(repo, item["number"])
        if issue:
            issues.append((kind, issue))

    with TemporaryDirectory(prefix="david-leads-") as temp:
        source = source_factory(temp, repo)
        head = github.client.get(f"/repos/{repo}/commits/{source.commit}")
        changed = {file["filename"] for file in head.get("files", [])}
        index, windows, tests = retrieval.build(source, repo, issues, changed, cache_dir)
        found = [leads.issue_lead(repo, source.commit, kind, issue, windows, tests, index=index)
                 for kind, issue in issues]
        if hint is None:
            found.extend(leads.source_leads(repo, source.commit, windows, tests))
        else:
            if hint["repo"] != repo:
                raise ValueError("Source lead repository mismatch")
            focused = source_finding(source, hint)
            found.append(focused)

        if automatic:
            from discovery import contracts, exploration, reachability
            from discovery.test_signals import gaps
            from discovery.signals import boundaries, caller_evidence, offline_test, test_calls
            found = [f for f in found if f.kind in ("bug", "correctness")]
            calls = test_calls(index)
            found.extend(gaps(repo, source.commit, index, changed))
            found.extend(boundaries(repo, source.commit, index, changed, calls))
            by_number = {issue["number"]: issue for _, issue in issues}
            found = [exploration.reported(repo, source.commit, by_number[f.number], index, f)
                     if f.number else f for f in found]
            docs = contracts.compare(source, repo, index, changed, calls, found)
            if explore and hint is None:
                found.extend(exploration.scopes(repo, source.commit, index, changed, found, docs))
            for lead in found:
                if not lead.hold and lead.path:
                    lead.hold = offline_test(lead, source, index, tests, calls)

    records = {}
    reported = {(lead.path, lead.symbol) for lead in found if lead.number and lead.symbol}
    checks = competition.assess(repo, github, found, {i["number"]:i for _, i in issues},
                                meta["pullRequests"]["nodes"])
    hold_duplicates(found, meta["issues"]["nodes"])
    for lead in found:
        if not lead.number and (lead.path, lead.symbol) in reported:
            continue
        if hint is not None and lead is not focused:
            continue
        record = lead.record()
        if automatic:
            record["automatic_scan"] = True
            if explore:
                record["explore_scan"] = True
            if record["status"] == "ELIGIBLE" and (sites := caller_evidence(index, lead)):
                record["possible_callers"] = sites
                if reason := reachability.exclusion(record, sites):
                    record.update(status="HELD", hold=reason)
        if hint is not None:
            record["source_hint"] = hint
        notes = checks.get(lead.number or (lead.path, lead.symbol))
        if notes:
            record["competition"] = notes
        previous = records.get(record["key"])
        if not previous or record["score"] > previous["score"]:
            records[record["key"]] = record
    return list(records.values()), ""


def scan_repos(root, db, github, limit, model, token_limit, *, collect_repo=None, progress=False, same_as=None):
    # Rotate through the full repository list, independently of the bug evaluator's flags.
    repos = read_repos(root / "repos.md")
    seen = {r[0].lower(): r[1] for r in db.execute("SELECT repo,max(scan) FROM visits GROUP BY repo")}
    repos.sort(key=lambda name: seen.get(name.lower(), 0))
    if same_as is not None:
        allowed = {name.casefold() for name in repos}
        repos = [row[0] for row in db.execute("SELECT repo FROM visits WHERE scan=? ORDER BY rowid", (same_as,))]
        if len(repos) != limit or any(repo.casefold() not in allowed for repo in repos):
            raise ValueError("Previous visit count or current repository queue does not match")
    records, warnings, visited = [], [], []
    for repo in repos[:limit]:
        try:
            if collect_repo:
                rows, reason = collect_repo(repo, github)
            else:
                rows, reason = collect(repo, github, cache_dir=shortlist.database(root).parent / "indexes")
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
    cmd.add_argument("--source-lead", action="store_true", help="Read one pinned source observation as JSON on stdin")
    cmd.add_argument("--same-as", type=positive_int, metavar="ID", help="Scan the same queue members with fresh evidence")
    cmd.add_argument("--engineer", action="store_true", help="Investigate reviewed leads and verify local patches")
    cmd.add_argument("--max-calls", type=positive_int, default=12, help="Combined session limit with --engineer")
    cmd.add_argument("--max-attempts", type=positive_int, default=3, help="Maximum implementation calls")


def run(root, args):
    if getattr(args, "engineer", False) and not (args.resume or args.scan and args.model):
        raise ValueError("--engineer requires --scan N --model MODEL or --resume ID")
    if args.same_as and not args.scan:
        raise ValueError("--same-as requires --scan with the original visit count")
    if args.model and (not args.scan or not re.fullmatch(r"[\w][\w.-]{0,99}", args.model)):
        raise ValueError("Supply a valid --model only with --scan")
    hint = None
    if getattr(args, "source_lead", False):
        if args.scan != 1 or args.same_as:
            raise ValueError("Use --source-lead with --scan 1 and no --same-as")
        hint = json.loads(sys.stdin.read(8193))
        if not isinstance(hint, dict) or not isinstance(hint.get("repo"), str):
            raise ValueError("Expected one repository in the source lead")
    scan = args.show
    if args.scan or args.resume:
        path = shortlist.database(root)
        with exclusive_update(path), closing(shortlist.open_store(root)) as db:
            if args.scan:
                github = GitHubEvidence(github_client(require_auth=True))
                if hint is None:
                    scan = scan_repos(root, db, github, args.scan, args.model, args.max_tokens,
                                      progress=args.progress, same_as=args.same_as)
                else:
                    rows, reason = collect(hint["repo"], github, hint=hint,
                                           cache_dir=path.parent / "indexes")
                    if not rows:
                        raise ValueError(reason or "Reported or unavailable source location")
                    scan = shortlist.save_scan(db, rows, [], args.model, args.max_tokens, [hint["repo"]])
            else:
                scan = args.resume
            model = shortlist.snapshot(db, scan)["model"]
            checkpoint = root / "workspace" / "benchmarks" / f"scan-{scan}" / "state.sqlite3"
            if model and not (getattr(args, "engineer", False) and checkpoint.exists()):
                executable = shutil.which("codex")
                if executable:
                    client = Codex(executable, None, model, effort="low", review_role=shortlist.ROLE)
                    limits = (dict(max_calls=args.max_calls, max_tokens=args.max_tokens)
                              if getattr(args, "engineer", False) else {})
                    shortlist.review(db, scan, client, **limits)
                else:
                    print(f"Codex unavailable. Resume scan {scan} later.", file=sys.stderr)
    info = shortlist.preview(root, scan)
    if getattr(args, "engineer", False):
        from orchestration.benchmark import benchmark
        args.retry_blocked = False
        info["engineering"] = benchmark(root, info, args)
    if args.json:
        print(json.dumps(info))
    elif not info:
        print("No saved opportunities. Use --scan N to collect a first batch.")
    else:
        print(f"Scan {info['id']} | {info['calls']} model calls | {info['tokens']} reported tokens")
        if "engineering" in info:
            result = info["engineering"]
            rate = result["tokens_per_verified_patch"]
            print(f"{result['verified']} verified, {result['approved']} approved | "
                  f"{result['tokens']} combined reported tokens | "
                  f"{rate if rate is not None else 'n/a'} tokens per verified patch")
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
