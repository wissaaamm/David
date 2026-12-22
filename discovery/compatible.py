"""Find projects supported by the universal runner without changing queue flags."""
from datetime import timedelta

from discovery import find_repos as repos
from discovery.opportunities import LICENSE, POLICY
from engineering import universal
from evaluate.github_evidence import GitHubEvidence, availability


def has_available_report(github, name):
    metadata = github.metadata(name)
    if not metadata:
        return False
    for number in github.recent_bugs(name, metadata):
        issue = github.issue(name, number)
        if not availability(issue) and not issue["older_context_omitted"]:
            return True
    return False


def find_compatible(client, existing, today, *, runtime="auto", limit=10, progress=lambda msg: None, warn=None):
    known = {name.lower() for name in existing}
    candidates = {}
    start = today - timedelta(days=30)
    base = f"archived:false fork:false size:50..15000 stars:100..8000 pushed:>={start}"
    for language, key in universal.BY_NAME.items():
        if "/" in language or key not in universal.selected(runtime):
            continue
        progress(f"Looking for recently maintained {language} projects")
        result = client.get("/search/repositories", q=f"{base} language:{language}", sort="updated", per_page=12)
        if result.get("incomplete_results") and warn:
            warn("GitHub returned a partial repository search")
        for item in result["items"]:
            name = item["full_name"]
            if (name.lower() in known or (item.get("language") or "").lower() != language or item["private"] or item["archived"]
                    or item["disabled"] or item["fork"] or not item["has_issues"]
                    or not repos.REPO_LINK.fullmatch("https://github.com/" + name)
                    or not LICENSE.fullmatch((item["license"] or {}).get("spdx_id") or "")):
                continue
            candidates[name.lower()] = name
    progress(f"Checking recent outside merges in {len(candidates)} compatible projects")
    links, _ = repos.rank_repositories(client, candidates, today, 90, 10, 5, min_outside=2, warn=warn)
    github = GitHubEvidence(client)
    accepted = []
    for link in links:
        name = link.removeprefix("https://github.com/")
        if name.lower() not in candidates:
            continue
        progress(f"Checking contribution rules for {name}")
        try:
            if POLICY.search(github.contribution_guide(name)):
                continue
            progress(f"Checking open bug reports in {name}")
            if has_available_report(github, name):
                accepted.append(link)
        except repos.GitHubUnavailable:
            raise
        except (OSError, ValueError, KeyError):
            if warn:
                warn(f"Could not verify eligibility for {name}")
            continue
        if len(accepted) >= limit:
            break
    return accepted


def reuse_deferrals(db, run, pending, scope):
    """Reuse only fresh, direct language checks. Never refresh the age on a cache hit."""
    previous = {name.lower() for (name,) in db.execute("""
        SELECT s.repo FROM screenings s JOIN runs r ON r.id=s.run
        WHERE s.done=-1 AND r.id<>? AND r.started >= unixepoch()-86400
        AND EXISTS (SELECT 1 FROM events e WHERE e.run=s.run AND e.stage='offline_runtimes' AND e.message=?)
    """, (run, scope))}
    cached = [(run, name) for name in pending if name.lower() in previous]
    with db:
        db.executemany("INSERT OR IGNORE INTO screenings(run,repo,done) VALUES (?,?,-2)", cached)
    return len(cached)
