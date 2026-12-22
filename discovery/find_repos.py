"""Find public repositories with recent PR activity from GitHub contributors."""

import argparse
import gzip
import hashlib
import io
import json
import logging
import math
import os
import re
import shutil
import subprocess
import sys
import time
from collections import defaultdict
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from email import message_from_bytes
from http.client import HTTPException
from pathlib import Path
from tempfile import NamedTemporaryFile, gettempdir
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen


ROOT = Path(__file__).resolve().parents[1]
API = "https://api.github.com"
REPO_PREFIX = f"{API}/repos/"
OUTSIDE_ASSOCIATIONS = {"NONE", "FIRST_TIMER", "FIRST_TIME_CONTRIBUTOR", "CONTRIBUTOR"}
REPOSITORIES_PER_SEARCH = 8
MAX_SEARCH_SPLITS = 16
GITHUB_LOGIN = re.compile(r"[a-zA-Z\d](?:[a-zA-Z\d-]{0,37}[a-zA-Z\d])?", re.ASCII)
REPO_LINK = re.compile(r"https://github\.com/([a-zA-Z0-9-]+/[a-zA-Z0-9_.-]+)/?")
PR_SEARCH = """
query($filter: String!, $cursor: String) {
  search(type: ISSUE, query: $filter, first: 100, after: $cursor) {
    issueCount
    pageInfo { hasNextPage endCursor }
    nodes {
      ... on PullRequest {
        id
        authorAssociation
        author { __typename login }
        repository { nameWithOwner url isPrivate isArchived isDisabled }
      }
    }
  }
}
"""


def parse_contributors(content, path):
    contributors = set()
    for number, line in enumerate(content.splitlines(), 1):
        entry = line.strip()
        if not entry or entry.startswith("#"):
            continue
        entry = re.sub(r"^[-*+]\s+", "", entry).removeprefix("@")
        if not GITHUB_LOGIN.fullmatch(entry):
            raise ValueError(f"{path}:{number}: expected one GitHub username per line")
        contributors.add(entry.lower())
    return contributors


def read_contributors(path):
    contributors = parse_contributors(path.read_text(encoding="utf-8-sig"), path)
    if not contributors:
        raise ValueError(f"{path}: add at least one GitHub username")
    return sorted(contributors)


def read_repo_flags(path):
    names = {}
    seen = set()
    for number, line in enumerate(path.read_text(encoding="utf-8-sig").splitlines(), 1):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        entry, *flags = line.strip().split(" | ")
        entry = re.sub(r"^[-*+]\s+", "", entry)
        link = re.fullmatch(r"\[[^\]]+\]\(([^)]+)\)", entry)
        entry = link[1] if link else entry
        url = REPO_LINK.fullmatch(entry.removeprefix("<").removesuffix(">"))
        if not url or url[1].split("/")[1] in {".", ".."}:
            raise ValueError(f"{path}:{number}: expected one GitHub repository URL")
        name = url[1]
        values = dict(flag.split("=", 1) for flag in flags)
        if values and (values.keys() != {"contributors_checked", "processed"}
                       or any(value not in {"yes", "no"} for value in values.values())):
            raise ValueError(f"{path}:{number}: expected contributors_checked and processed flags")
        if name.lower() not in seen:
            names[name] = (values.get("contributors_checked") == "yes", values.get("processed") == "yes")
            seen.add(name.lower())
    return names


def read_repos(path):
    return list(read_repo_flags(path))


@contextmanager
def exclusive_update(path):
    identity = os.path.normcase(str(path.resolve())).encode("utf-8")
    lock_path = Path(gettempdir()) / f"david-{hashlib.sha256(identity).hexdigest()}.lock"
    with lock_path.open("a+b") as lock:
        try:
            if os.name == "nt":
                import msvcrt

                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise OSError(f"Another process is updating {path.name}.") from exc
        yield


def mark_repos(path, repos, *, contributors_checked=False, processed=False):
    selected = {repo.lower() for repo in repos}
    with exclusive_update(path):
        flags = read_repo_flags(path)
        for repo, (checked, done) in flags.items():
            if repo.lower() in selected:
                flags[repo] = (checked or contributors_checked, done or processed)
        write_repo_flags(path, flags)


class GitHubUnavailable(OSError):
    """A shared access or rate limit failure. Don't retry once per contributor."""


class SearchError(OSError):
    """A search failed without providing a complete result."""


class SearchLimit(SearchError):
    """A smaller date range might succeed."""


class GitHub:
    checkpoint = None

    def __init__(self, token=None, cli=None):
        self.cli = cli
        self.headers = {"Accept": "application/vnd.github+json", "Accept-Encoding": "gzip"}
        if token:
            self.headers["Authorization"] = f"Bearer {token}"

    def read_response(self, endpoint, body=None):
        url = f"{API}{endpoint}"
        if self.cli:
            command = [self.cli, "api", "--include", "--hostname", "github.com"]
            command.extend(["--method", "POST", "--input", "-"] if body else ["--method", "GET"])
            result = subprocess.run(
                [*command, endpoint], input=body, capture_output=True, timeout=60, check=False,
            )
            header, separator, payload = result.stdout.partition(b"\r\n\r\n")
            if not separator:
                header, separator, payload = result.stdout.partition(b"\n\n")
            status_line, _, fields = header.partition(b"\n")
            if not separator or not status_line.startswith(b"HTTP/"):
                raise URLError(result.stderr.decode(errors="replace").strip() or "Invalid GitHub CLI response")
            status = int(status_line.split()[1])
            if status >= 400:
                raise HTTPError(url, status, "Request failed", message_from_bytes(fields), io.BytesIO(payload))
            return payload

        headers = self.headers | {"Content-Type": "application/json"} if body else self.headers
        with urlopen(Request(url, data=body, headers=headers), timeout=30) as response:
            payload = response.read()
            if response.headers.get("Content-Encoding") == "gzip":
                payload = gzip.decompress(payload)
            return payload

    def get(self, path, **params):
        endpoint = f"{path}?{urlencode(params)}" if params else path
        return self.request(endpoint)

    def request(self, endpoint, body=None):
        for attempt in range(3):
            if self.checkpoint:
                self.checkpoint()
            try:
                return json.loads(self.read_response(endpoint, body))
            except HTTPError as exc:
                message = exc.reason
                try:
                    message = json.loads(exc.read(4096)).get("message", message)
                except (ValueError, HTTPException):
                    pass
                finally:
                    exc.close()
                kind = GitHubUnavailable if exc.code in (401, 403, 429) else OSError
                failure = kind(f"GitHub API returned {exc.code}: {message}")
                if attempt == 2:
                    raise failure from exc
                if exc.code in {403, 429} and exc.headers.get("Retry-After"):
                    delay = int(exc.headers["Retry-After"])
                elif (
                    exc.code in {403, 429}
                    and exc.headers.get("X-RateLimit-Remaining") == "0"
                    and exc.headers.get("X-RateLimit-Reset")
                ):
                    delay = math.ceil(int(exc.headers["X-RateLimit-Reset"]) - time.time())
                elif exc.code in {429, 500, 502, 503, 504}:
                    delay = 2**attempt
                elif exc.code == 403 and "secondary rate limit" in message.lower():
                    delay = 60 * 2**attempt
                else:
                    raise failure from exc
                if delay > 120:
                    raise failure from exc
                logging.info("GitHub returned %d. Retrying in %d seconds.", exc.code, max(1, delay))
                time.sleep(max(1, delay))
            except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                # A connection can terminate mid-body even after HTTP 200.
                if attempt == 2:
                    raise OSError("GitHub returned invalid or incomplete JSON after three attempts") from exc
                time.sleep(2**attempt)
            except (HTTPException, URLError, TimeoutError, ConnectionError, EOFError, subprocess.TimeoutExpired) as exc:
                if attempt == 2:
                    raise OSError(f"Could not read the GitHub API response: {exc}") from exc
                time.sleep(2**attempt)

    def search_prs(self, qualifiers, date_field, start, end):
        """Retry expensive searches with smaller, disjoint, inclusive date ranges."""
        windows = [(start, end)]
        splits = 0
        while windows:
            first, last = windows.pop()
            query = f"is:pr is:public {qualifiers} {date_field}:{first}..{last}"
            try:
                # A later page can fail. Don't expose this window until every page succeeds.
                rows = list(self._search_window(query))
            except SearchLimit as error:
                if first >= last or splits >= MAX_SEARCH_SPLITS:
                    raise SearchError(f"{error} ({first}..{last}, {splits} splits)") from error
                splits += 1
                middle = first + (last - first) // 2
                logging.info("Splitting %s at %s (%s)", query, middle, error)
                windows.extend([(middle + timedelta(days=1), last), (first, middle)])
                continue
            yield from rows

    def _search_window(self, query):
        for page in range(1, 11):
            result = self.get("/search/issues", q=query, sort="created", order="asc", per_page=100, page=page)
            if result["incomplete_results"] or result["total_count"] > 1000:
                raise SearchLimit("GitHub returned incomplete results")
            yield from result["items"]
            if page * 100 >= result["total_count"] or not result["items"]:
                return


class AuthenticatedGitHub(GitHub):
    def _search_window(self, query):
        cursor = None
        seen = set()
        while True:
            body = json.dumps({"query": PR_SEARCH, "variables": {"filter": query, "cursor": cursor}}).encode()
            result = self.request("/graphql", body)
            errors = result.get("errors")
            if errors:
                # GraphQL may include partial data and repeat the same error for many nodes.
                if all(error.get("type") == "RESOURCE_LIMITS_EXCEEDED"
                       or "resource limits for this query exceeded" in error["message"].lower()
                       for error in errors):
                    raise SearchLimit("GitHub query resource limit exceeded")
                messages = "; ".join(dict.fromkeys(error["message"] for error in errors))
                if any(error.get("type") in ("RATE_LIMITED", "FORBIDDEN", "UNAUTHORIZED")
                       for error in errors):
                    raise GitHubUnavailable(messages)
                raise SearchError(messages)
            search = result["data"]["search"]
            if search["issueCount"] > 1000:
                raise SearchLimit("GitHub search exceeded 1,000 results")
            for pr in search["nodes"]:
                if not pr:
                    continue
                repo = pr["repository"]
                user = pr["author"] or {}
                yield {
                    "id": pr["id"],
                    "repository_url": REPO_PREFIX + repo["nameWithOwner"],
                    "author_association": pr["authorAssociation"],
                    "user": {"type": user.get("__typename"), "login": user.get("login")},
                    "repository": {
                        "private": repo["isPrivate"], "archived": repo["isArchived"],
                        "disabled": repo["isDisabled"], "html_url": repo["url"],
                    },
                }
            page_info = search["pageInfo"]
            if not page_info["hasNextPage"]:
                return
            next_cursor = page_info["endCursor"]
            if not next_cursor or next_cursor in seen:
                raise SearchError("GitHub did not advance the cursor")
            seen.add(next_cursor)
            cursor = next_cursor


def search_batch(github, scope, field, start, end, warn):
    """Isolate one failed contributor or repository batch without caching partial results."""
    try:
        return list(github.search_prs(scope, field, start, end))
    except GitHubUnavailable:
        raise
    except (OSError, ValueError) as error:
        if warn is None and not isinstance(error, SearchError):
            raise
        (warn or logging.warning)(f"Skipped {scope} ({field}) — {error}"[:300])
        return None


def discover(github, contributors, today, seed_days, recent_days, min_merges, min_authors, *, warn=logging.warning):
    seed_start = today - timedelta(days=seed_days - 1)
    repositories = {}
    for login in contributors:
        for status, field in (("is:merged", "merged"), ("is:closed is:unmerged", "closed")):
            results = search_batch(github, f"author:{login} {status}", field, seed_start, today, warn)
            if results is None:
                break
            for pr in results:
                name = pr["repository_url"].removeprefix(REPO_PREFIX)
                repositories[name.lower()] = name

    return rank_repositories(github, repositories, today, recent_days, min_merges, min_authors, warn=warn)


def rank_repositories(github, repositories, today, recent_days, min_merges, min_authors,
                      *, min_outside=0, warn=logging.warning):
    recent_start = today - timedelta(days=recent_days - 1)
    logging.info("Checking recent merges in %d candidate repositories.", len(repositories))
    recent_prs = defaultdict(list)
    names = sorted(repositories)
    for offset in range(0, len(names), REPOSITORIES_PER_SEARCH):
        if offset and offset % 40 == 0:
            logging.info("Checked %d of %d repositories.", offset, len(names))
        batch = names[offset:offset + REPOSITORIES_PER_SEARCH]
        scopes = " ".join(f"repo:{repositories[name]}" for name in batch)
        for pr in search_batch(github, f"{scopes} is:merged", "merged", recent_start, today, warn) or ():
            name = pr["repository_url"].removeprefix(REPO_PREFIX).lower()
            if name in batch:
                recent_prs[name].append(pr)

    matches = []
    for name in names:
        authors = set()
        outside_authors = set()
        merges = set()
        for pr in recent_prs[name]:
            user = pr.get("user") or {}
            if user.get("type") != "User" or not user.get("login"):
                continue
            login = user["login"].lower()
            if login.endswith("[bot]"):
                continue
            merges.add(pr["id"])
            authors.add(login)
            if pr.get("author_association") in OUTSIDE_ASSOCIATIONS:
                outside_authors.add(login)
        if len(merges) >= min_merges and len(authors) >= min_authors and len(outside_authors) >= min_outside:
            repo = recent_prs[name][0].get("repository") or github.get(f"/repos/{repositories[name]}")
            if not (repo["private"] or repo["archived"] or repo["disabled"]):
                matches.append((len(outside_authors), len(merges), len(authors), repo["html_url"]))

    matches.sort(key=lambda match: (-match[0], -match[1], -match[2], match[3].lower()))
    return [match[3] for match in matches], len(repositories)


def write_repo_flags(path, flags):
    with NamedTemporaryFile(dir=path.parent, encoding="utf-8", mode="w", delete=False) as output:
        temporary_path = Path(output.name)
        try:
            for repo, (checked, processed) in flags.items():
                output.write(
                    f"- <https://github.com/{repo}> | contributors_checked={'yes' if checked else 'no'}"
                    f" | processed={'yes' if processed else 'no'}\n"
                )
            output.close()
            temporary_path.replace(path)
        finally:
            temporary_path.unlink(missing_ok=True)


def write_links(path, links):
    with exclusive_update(path):
        flags = read_repo_flags(path) if path.exists() else {}
        known = {repo.lower() for repo in flags}
        for link in links:
            repo = link.removeprefix("https://github.com/")
            if repo.lower() not in known:
                flags[repo] = (False, False)
                known.add(repo.lower())
        write_repo_flags(path, flags)


def positive_int(value):
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return number


def github_login(cli):
    """A slow CLI startup is recoverable. Never retry a rejected login."""
    for timeout in (15, 30):
        try:
            return subprocess.run([cli, "auth", "status", "--hostname", "github.com"],
                                  capture_output=True, timeout=timeout, check=False).returncode == 0
        except subprocess.TimeoutExpired as exc:
            if timeout == 30:
                raise OSError("GitHub login check timed out twice. Check GitHub connectivity.") from exc


def github_client(*, require_auth=False):
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    cli = shutil.which("gh")
    if cli and not github_login(cli):
        cli = None
    if token or cli:
        return AuthenticatedGitHub(token, cli)
    if require_auth:
        raise OSError("Sign in with gh auth login or set GH_TOKEN to search GitHub.")
    return GitHub()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seed-days", type=positive_int, default=180)
    parser.add_argument("--recent-days", type=positive_int, default=90)
    parser.add_argument("--min-merges", type=positive_int, default=10)
    parser.add_argument("--min-authors", type=positive_int, default=5)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(message)s")

    try:
        contributors = read_contributors(ROOT / "data" / "contributers.md")
        github = github_client()
        links, seen = discover(github, contributors, datetime.now(timezone.utc).date(), **vars(args))
        write_links(ROOT / "repos.md", links)
    except KeyboardInterrupt:
        print("Discovery canceled.", file=sys.stderr)
        return 130
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        print(f"Discovery failed: {exc}", file=sys.stderr)
        return 1
    print(f"Wrote {len(links)} of {seen} candidate repositories to repos.md.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
