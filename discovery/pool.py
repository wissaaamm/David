"""Find active public projects even when no one has reported an open bug."""
from datetime import datetime, timedelta, timezone
import json
from itertools import zip_longest

from discovery import find_repos, opportunities
from engineering import universal

SEARCH = """
query($query:String!, $after:String) {
  search(type:REPOSITORY, first:32, query:$query, after:$after) {
    pageInfo { endCursor hasNextPage }
    nodes { ... on Repository {
      nameWithOwner isArchived isDisabled isPrivate isFork hasIssuesEnabled
      primaryLanguage { name } diskUsage licenseInfo { spdxId }
      RUNTIME_MARKERS
      pullRequests(first:25, states:MERGED, orderBy:{field:UPDATED_AT,direction:DESC}) {
        nodes { mergedAt authorAssociation author { login __typename } }
      }
    }}
  }
}
"""


def activity(item, since, minimum):
    authors, outside = set(), set()
    count = 0
    for pr in item["pullRequests"]["nodes"]:
        user = pr.get("author") or {}
        login = user.get("login", "").lower()
        if (not login or user.get("__typename") != "User" or login.endswith("[bot]")
                or not pr["mergedAt"] or pr["mergedAt"][:10] < since):
            continue
        authors.add(login)
        count += 1
        if pr["authorAssociation"] in find_repos.OUTSIDE_ASSOCIATIONS:
            outside.add(login)
    if count >= minimum and len(authors) >= 5 and len(outside) >= 2:
        return len(outside), count


# Only requirements shared with the downstream native planner belong here.
MARKERS = {"go": ["go.mod"], "cpp": ["CMakeLists.txt"], "java": ["src/test/java"],
           "rust": ["Cargo.toml", "src/lib.rs", "tests"]}


def search(client, language, today, options, cursor=None, *, order="stars"):
    query = (f"is:public archived:false fork:false language:{language} size:50..12000 "
             f"stars:75..15000 pushed:>={today - timedelta(days=30)} sort:{order}-desc")
    runtime = universal.BY_NAME[language]
    markers = MARKERS.get(runtime, [])
    fields = [f'm{i}:object(expression:"HEAD:{path}") {{ __typename }}' for i, path in enumerate(markers)]
    if runtime == "go":
        fields.extend(['goMod:object(expression:"HEAD:go.mod") { ... on Blob { text } }',
                       'goSum:object(expression:"HEAD:go.sum") { __typename }',
                       'vendorModules:object(expression:"HEAD:vendor/modules.txt") { __typename }'])
    request = SEARCH.replace("RUNTIME_MARKERS", " ".join(fields))
    payload = json.dumps(dict(query=request, variables=dict(query=query, after=cursor))).encode()
    answer = client.request("/graphql", payload)
    if answer.get("errors"):
        raise OSError(answer["errors"][0]["message"])
    result = answer["data"]["search"]
    page = result["pageInfo"]
    since = str(today - timedelta(days=options.days - 1))
    ranked = []
    for repo in result["nodes"]:
        if not repo or any(repo[k] for k in ("isArchived", "isDisabled", "isPrivate", "isFork")):
            continue
        name = repo["nameWithOwner"]
        if (not repo["hasIssuesEnabled"] or not find_repos.REPO_LINK.fullmatch("https://github.com/" + name)
                or (repo.get("primaryLanguage") or {}).get("name", "").lower() != language
                or not opportunities.LICENSE.fullmatch((repo["licenseInfo"] or {}).get("spdxId") or "")):
            continue
        if any(not repo.get(f"m{i}") for i in range(len(markers))):
            continue
        rank = activity(repo, since, options.min_merges)
        if rank:
            # Prefer focused projects within each language once the activity bar is met.
            ranked.append((((repo["diskUsage"] or 0) <= 2500, *rank), name, repo))
    return sorted(ranked, reverse=True), page["endCursor"] if page["hasNextPage"] else None


def previous_page(log, scope):
    """Reuse a recent search only when unused results and cursors were saved together."""
    for raw, status, config in log.db.execute("""
        SELECT expansion,status,config FROM runs WHERE id<? AND started>=unixepoch()-3600
        ORDER BY id DESC LIMIT 20
    """, (log.run_id,)):
        saved = json.loads(raw)
        if saved.get("search_scope") == scope and "spare" in saved:
            if status == "BLOCKED" and "cohort" in saved and saved.get("order", "stars") == "stars":
                previous = json.loads(config)
                if previous.get("fresh_repos") and len(saved["cohort"]) < previous["max_repos"]:
                    return dict(saved, order="updated", cursors={}, empty_pages=0)
            return saved
    return {}


def replenish(root, log, client, excluded, limit, offline_exclusion):
    """Advance independent language cursors and checkpoint completed rounds on resume."""
    options = log.args
    selected = universal.selected(options.runtime)
    languages = [name for name, key in universal.BY_NAME.items() if "/" not in name and key in selected]
    today = datetime.now(timezone.utc).date()
    scope = [str(today), options.runtime, options.min_merges, options.days, "public-v2"]
    prior = log.expansion if "pages" in log.expansion else previous_page(log, scope)
    order = prior.get("order", "stars")
    empty_pages = prior.get("empty_pages", 0)
    cursors = dict(prior.get("cursors", {}))
    accepted = list(log.expansion.get("fresh", []))
    spare = [r for r in prior.get("spare", []) if r.lower() not in excluded]
    count = max(0, limit - len(accepted))
    accepted.extend(spare[:count])
    spare = spare[count:]
    known = excluded | {r.lower() for r in accepted + spare}
    if not log.expansion.get("pages"):
        log.save_expansion(search_scope=scope, fresh=accepted, cursors=cursors, spare=spare, pages=0,
                           order=order, empty_pages=empty_pages)
    for step in range(log.expansion.get("pages", 0), options.rounds * 3):
        if len(accepted) >= limit:
            break
        # The same star-ranked projects recur after a search checkpoint expires.
        # Cursors are specific to the query, so restart only when changing order.
        if order == "stars" and empty_pages >= 2:
            order, cursors, empty_pages = "updated", {}, 0
            log.event("discovery", "Two pages without new projects. Searching by recent updates")
        groups = []
        before = len(accepted)
        for language in languages:
            if language in cursors and not cursors[language]:
                continue
            log.event("discovery", f"Checking recent external merges · {language} · {order} · page {step+1}")
            try:
                ranked, cursors[language] = search(client, language, today, options, cursors.get(language),
                                                   order=order)
            except find_repos.GitHubUnavailable:
                raise
            except (OSError, KeyError, ValueError) as error:
                log.warn(f"{language} search unavailable: {str(error)[:150]}")
                continue
            groups.append([name for _, name, repo in ranked
                           if name.lower() not in known and not offline_exclusion(repo)])
        for group in zip_longest(*groups):
            for name in group:
                if name and name.lower() not in known:
                    (accepted if len(accepted) < limit else spare).append(name)
                    known.add(name.lower())
        if groups:
            empty_pages = empty_pages + 1 if len(accepted) == before else 0
        log.save_expansion(pages=step+1, cursors=cursors, fresh=accepted, spare=spare,
                           order=order, empty_pages=empty_pages)
        log.event("discovery", f"Found {len(accepted)}/{limit} new active repositories")
        if all(key in cursors and not cursors[key] for key in languages):
            break
    if accepted:
        find_repos.write_links(root / "repos.md", ["https://github.com/" + name for name in accepted])
    return accepted
