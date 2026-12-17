"""Find active outside GitHub contributors and add them to the seed list."""

import argparse
import json
import logging
import re
import sqlite3
import subprocess
import sys
from collections import defaultdict
from contextlib import closing, nullcontext
from datetime import datetime, timedelta, timezone
from functools import cache
from pathlib import Path
from tempfile import NamedTemporaryFile

if not __package__:
    # A direct script launch puts discovery/ itself on the import path.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from discovery.find_repos import (
    GITHUB_LOGIN,
    OUTSIDE_ASSOCIATIONS,
    REPOSITORIES_PER_SEARCH,
    REPO_PREFIX,
    ROOT,
    exclusive_update,
    github_client,
    mark_repos,
    parse_contributors,
    positive_int,
    read_repo_flags,
    search_batch,
)


def outside_author(pr):
    author = pr.get("user") or {}
    login = author.get("login") or ""
    if (
        author.get("type") == "User"
        and GITHUB_LOGIN.fullmatch(login)
        and not login.lower().endswith("-bot")
        and pr.get("author_association") in OUTSIDE_ASSOCIATIONS
        and not (pr.get("repository") or {}).get("private")
    ):
        return login
    return None


SCHEMA = """
CREATE TABLE IF NOT EXISTS scans (
    day TEXT, days INTEGER, repo TEXT, authors TEXT NOT NULL, PRIMARY KEY (day, days, repo)
);
CREATE TABLE IF NOT EXISTS checks (
    day TEXT, days INTEGER, login TEXT, repos INTEGER, merges INTEGER,
    PRIMARY KEY (day, days, login)
);
"""


def open_state(path, dry_run):
    connection = sqlite3.connect(":memory:" if dry_run else path)
    if dry_run and path.is_file():
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as source:
            source.backup(connection)
    connection.executescript(SCHEMA)
    return connection


def find_contributors(get_github, repo_file, existing, today, recent_days, min_repos, max_candidates,
                      state, max_seed_repos=None, dry_run=False, min_merges=10, priority=(), warn=None):
    start = today - timedelta(days=recent_days - 1)
    repos = read_repo_flags(repo_file)
    window = (today.isoformat(), recent_days)
    saved = dict(state.execute("SELECT repo, authors FROM scans WHERE day=? AND days=?", window))
    # Undated scans from older installations must be refreshed before qualification.
    legacy = set()
    if state.execute("SELECT 1 FROM sqlite_master WHERE name='seed_scans'").fetchone():
        legacy = {r[0] for r in state.execute("SELECT repo FROM seed_scans WHERE days=?", (recent_days,))}
    stale = {r[0] for r in state.execute("SELECT DISTINCT repo FROM scans")} - saved.keys()
    unscanned = [repo for repo, (checked, _) in repos.items() if not checked or repo.lower() in legacy]
    unscanned.sort(key=lambda name: name.lower() not in priority)
    queued = set(unscanned)
    unscanned.extend(r for r in repos if r.lower() in stale and r not in queued)
    unscanned = unscanned[:max_seed_repos]
    logging.info("Scanning %d seed repositories.", len(unscanned))
    for offset in range(0, len(unscanned), REPOSITORIES_PER_SEARCH):
        batch = unscanned[offset:offset + REPOSITORIES_PER_SEARCH]
        authors = {repo.lower(): defaultdict(set) for repo in batch}
        scopes = " ".join(f"repo:{repo}" for repo in batch)
        logging.info("Scanning seed repositories %d to %d of %d.", offset + 1, offset + len(batch), len(unscanned))
        results = search_batch(get_github(), f"{scopes} is:merged", "merged", start, today, warn)
        if results is None:
            continue  # Keep the batch unchecked for a later scan.
        for pr in results:
            login = outside_author(pr)
            repo = pr["repository_url"].removeprefix(REPO_PREFIX).lower()
            if login and repo in authors:
                authors[repo][login.lower()].add(pr["id"])
        completed = {
            repo: json.dumps({login: len(merges) for login, merges in entries.items()})
            for repo, entries in authors.items()
        }
        if not dry_run:
            with state:
                state.executemany("INSERT OR REPLACE INTO scans VALUES (?, ?, ?, ?)",
                                  ((*window, repo, entry) for repo, entry in completed.items()))
                if legacy:
                    state.executemany("DELETE FROM seed_scans WHERE days=? AND repo=?",
                                      ((recent_days, repo) for repo in completed))
            mark_repos(repo_file, batch, contributors_checked=True)
        saved.update(completed)

    seed_repos = defaultdict(int)
    seed_merges = defaultdict(int)
    for repo in repos:
        for login, merges in json.loads(saved.get(repo.lower(), "{}")).items():
            if login not in existing:
                seed_repos[login] += 1
                seed_merges[login] += merges

    checks = {login: count >= min_repos and merges >= min_merges for login, count, merges in
              state.execute("SELECT login, repos, merges FROM checks WHERE day=? AND days=?", window)}
    qualifying = [login for login in seed_repos if checks.get(login)]
    candidates = sorted(
        (login for login in seed_repos if login not in checks),
        key=lambda login: (-seed_repos[login], -seed_merges[login], login),
    )
    selected = candidates[:max_candidates]
    checked = 0
    for index, login in enumerate(selected, 1):
        if index == 1 or index % 10 == 0:
            logging.info("Checking contributor %d of %d.", index, len(selected))
        contributed_to = set()
        merged = set()
        results = search_batch(get_github(), f"author:{login} is:merged", "merged", start, today, warn)
        if results is None:
            continue  # A failed search is not a negative eligibility decision.
        checked += 1
        for pr in results:
            if (outside_author(pr) or "").lower() == login and pr["repository_url"].startswith(REPO_PREFIX):
                contributed_to.add(pr["repository_url"].removeprefix(REPO_PREFIX).lower())
                merged.add(pr["id"])
        qualified = len(contributed_to) >= min_repos and len(merged) >= min_merges
        if not dry_run:
            with state:
                state.execute("INSERT OR REPLACE INTO checks VALUES (?, ?, ?, ?, ?)",
                              (*window, login, len(contributed_to), len(merged)))
        if qualified:
            qualifying.append(login)
    return qualifying, checked, len(candidates)


def append_contributors(path, usernames):
    if not usernames:
        return []
    with exclusive_update(path):
        original = path.read_bytes() if path.exists() else b""
        content = original.decode("utf-8-sig")
        existing = parse_contributors(content, path)
        additions = []
        for login in usernames:
            if login.lower() not in existing:
                additions.append(login)
                existing.add(login.lower())
        if not additions:
            return []

        first_break = re.search(rb"\r\n|\r|\n", original)
        newline = first_break[0] if first_break else b"\n"
        separator = newline if content and not original.endswith((b"\n", b"\r")) else b""
        with NamedTemporaryFile(dir=path.parent, delete=False) as output:
            temporary = Path(output.name)
        try:
            additions_bytes = newline.join(login.encode("ascii") for login in additions) + newline
            temporary.write_bytes(original + separator + additions_bytes)
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)
    return additions


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--recent-days", type=positive_int, default=90)
    parser.add_argument("--min-merges", type=positive_int, default=10)
    parser.add_argument("--min-repos", type=positive_int, default=5)
    parser.add_argument("--max-candidates", type=positive_int, default=100)
    parser.add_argument("--max-seed-repos", type=positive_int, help="Limit new repository scans in this run")
    parser.add_argument("--dry-run", action="store_true", help="Preview additions without saving progress or usernames")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s")

    try:
        repo_file = ROOT / "repos.md"
        seed_file = ROOT / "data" / "contributers.md"
        existing = parse_contributors(seed_file.read_text(encoding="utf-8-sig"), seed_file)
        state_file = ROOT / "workspace" / "contributor-discovery" / "state.sqlite3"
        if not args.dry_run:
            state_file.parent.mkdir(parents=True, exist_ok=True)
        lock = nullcontext() if args.dry_run else exclusive_update(state_file)
        with lock, closing(open_state(state_file, args.dry_run)) as state:
            qualifying, checked, found = find_contributors(
                cache(lambda: github_client(require_auth=True)), repo_file, existing, datetime.now(timezone.utc).date(),
                args.recent_days, args.min_repos, args.max_candidates,
                state, args.max_seed_repos, args.dry_run, args.min_merges,
            )
            names = qualifying if args.dry_run else append_contributors(seed_file, qualifying)
    except KeyboardInterrupt:
        print("Contributor discovery canceled.", file=sys.stderr)
        return 130
    except (OSError, ValueError, OverflowError, sqlite3.Error, subprocess.TimeoutExpired) as exc:
        print(f"Contributor discovery failed: {exc}", file=sys.stderr)
        return 1

    print(f"Checked {checked} of {found} new contributor candidates.")
    action = "Would add" if args.dry_run else "Added"
    noun = "contributor" if len(names) == 1 else "contributors"
    details = f" ({', '.join(names)})" if names else ""
    print(f"{action} {len(names)} {noun}{details}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
