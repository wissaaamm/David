"""Explicit dashboard actions. No engineering runs or GitHub writes."""
from contextlib import closing
from datetime import datetime, timezone
import json
from pathlib import Path
from tempfile import NamedTemporaryFile

from discovery import find_contributers as contributors, find_repos as repos


def discover(root, kind, options, login, progress):
    seed = root / "data/contributers.md"
    queue = root / "repos.md"
    today = datetime.now(timezone.utc).date()
    names = repos.parse_contributors(seed.read_text(encoding="utf-8-sig"), seed) if seed.exists() else set()
    existing = repos.read_repo_flags(queue) if queue.exists() else {}
    warnings = []
    if kind == "contributors" and not existing:
        raise ValueError("Find repositories first so David can check their contributors.")
    if login and not repos.GITHUB_LOGIN.fullmatch(login):
        raise ValueError("Enter a GitHub login without @.")
    if kind == "repositories" and not names and not login:
        raise ValueError("Enter a GitHub login to start discovery.")
    client = repos.github_client(require_auth=True)
    if kind == "compatible":
        from discovery.compatible import find_compatible
        added = find_compatible(client, existing, today, runtime=options.runtime, progress=progress, warn=warnings.append)
        if added:
            repos.write_links(queue, added)
        kind = "compatible repositories"
    elif kind == "repositories":
        seeds = [login] if login else sorted(names)
        progress(f"Searching contributions from {len(seeds)} account(s)")
        links, _ = repos.discover(client, seeds, today, 180, 90, 10, 5, warn=warnings.append)
        known = {name.lower() for name in existing}
        added = [link for link in links if link.removeprefix("https://github.com/").lower() not in known]
        if added:
            repos.write_links(queue, added)
    else:
        progress(f"Checking up to {options.scan_size} repositories")
        path = root / "workspace/contributor-discovery/state.sqlite3"
        path.parent.mkdir(exist_ok=True, parents=True)
        with repos.exclusive_update(path), closing(contributors.open_state(path, False)) as db:
            matches, _, _ = contributors.find_contributors(
                lambda: client, queue, names, today, options.days, options.min_repos, options.checks,
                db, options.scan_size, min_merges=options.min_merges, warn=warnings.append)
            seed.parent.mkdir(exist_ok=True)
            added = contributors.append_contributors(seed, matches)
    note = f" · {len(warnings)} searches skipped" if warnings else ""
    return f"Added {len(added)} {kind}{note}"


SEARCH = """
query($query: String!, $after: String) {
  search(query: $query, type: ISSUE, first: 50, after: $after) {
    issueCount pageInfo { hasNextPage endCursor }
    nodes {
      ... on PullRequest {
        number title createdAt state isDraft author { login }
        repository { nameWithOwner isPrivate }
        closingIssuesReferences(first: 10) { nodes { number repository { nameWithOwner } } }
      }
    }
  }
}
"""


def public_pulls(client):
    viewer = client.request("/graphql", json.dumps({"query": "{ viewer { login } }"}).encode())
    login = viewer["data"]["viewer"]["login"]
    if not repos.GITHUB_LOGIN.fullmatch(login):
        raise ValueError("Could not verify the signed-in account")
    query = f"is:public is:pr author:{login} -user:{login} sort:created-desc"
    after, seen, pulls = None, set(), {}
    while True:
        body = json.dumps(dict(query=SEARCH, variables=dict(query=query, after=after))).encode()
        reply = client.request("/graphql", body)
        if reply.get("errors"):
            raise OSError("Incomplete GitHub response")
        search = reply["data"]["search"]
        for pr in search["nodes"]:
            if not pr or not pr.get("repository") or pr["repository"]["isPrivate"]:
                continue
            name = pr["repository"]["nameWithOwner"]
            if (not repos.REPO_LINK.fullmatch("https://github.com/" + name)
                    or name.split("/")[0].lower() == login.lower()
                    or (pr["author"] or {}).get("login", "").lower() != login.lower()):
                continue
            status = pr["state"]
            if status == "OPEN" and pr["isDraft"]:
                status = "DRAFT"
            if status not in {"OPEN", "MERGED", "CLOSED", "DRAFT"}:
                raise ValueError("Unexpected pull request state")
            issues = [i["number"] for i in pr["closingIssuesReferences"]["nodes"]
                      if i and i["repository"]["nameWithOwner"].lower() == name.lower()]
            number = int(pr["number"])
            pulls[name.lower(), number] = dict(repo=name, number=number, title=pr["title"], status=status,
                                               created=pr["createdAt"], issues=issues)
        page = search["pageInfo"]
        if not page["hasNextPage"]:
            break
        after = page["endCursor"]
        if not after or after in seen or len(seen) >= 19:
            raise OSError("GitHub search did not finish")
        seen.add(after)
    return dict(login=login, updated=datetime.now(timezone.utc).isoformat(), pulls=list(pulls.values()))


def history(root):
    path = root / "workspace/orchestration/pulls.json"
    if not path.exists() or path.resolve() != path.absolute():
        return dict(login=None, updated=None, pulls=[])
    return json.loads(path.read_text(encoding="utf-8"))


def sync_history(root):
    result = public_pulls(repos.github_client(require_auth=True))
    directory = root / "workspace/orchestration"
    directory.mkdir(exist_ok=True, parents=True)
    with NamedTemporaryFile(dir=directory, mode="w", encoding="utf-8", delete=False) as file:
        json.dump(result, file)
    Path(file.name).replace(directory / "pulls.json")
    return result
