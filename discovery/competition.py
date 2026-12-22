"""Screen public competing work without treating every cross-reference as a fix."""

from datetime import datetime, timedelta, timezone
import re

from discovery import leads
from discovery.find_repos import GitHubUnavailable
from evaluate.github_evidence import SECURITY_ISSUE

URL = re.compile(r"https://github\.com/([\w.-]+/[\w.-]+)/pull/([1-9]\d{0,8})\b", re.I)
PR_NUMBER = re.compile(r"\b(?:pr|pull request)\s*#([1-9]\d{0,8})\b", re.I)
ISSUE_TARGET = (r"[:\s]+(?:issue\s+)?(?:(?:https://github\.com/)?([\w.-]+/[\w.-]+))?"
                r"(?:#|/issues/)(\d+)\b")
FIX = re.compile(r"\b(?:fix(?:es|ed)?|clos(?:e|es|ed)|resolv(?:e|es|ed)|address(?:es|ed)?)" + ISSUE_TARGET, re.I)
REFERENCE = re.compile(r"\bref(?:s|erences)?" + ISSUE_TARGET, re.I)
PARTIAL = re.compile(r"\b(?:partial(?:ly)?|part [1-9]|first step|follow[- ]up|remaining work)\b", re.I)
PERF_WORK = re.compile(r"\b(?:perf|optimi[sz]\w*|allocat\w*|faster|speedup|overhead|"
                       r"short.circuit|lazy|eager|generator|comprehension|benchmark\w*)\b", re.I)
DUPLICATE = re.compile(r"^\s*(?:this is (?:a )?)?duplicate of\s+#([1-9]\d{0,8})\b", re.I | re.M)
NOISE = {"issue", "error", "fails", "change", "report", "update", "fixed", "fixes",
         "tests", "adds", "improve", "support", "failure", "missing", "incorrect", "wrong"}
MAX_DETAILS = 16
MAX_SEARCHES = 2
FIELDS = """number url state title body isDraft updatedAt
    files(first: 50) { nodes { path } pageInfo { hasNextPage } }
    closingIssuesReferences(first: 25) { nodes { url } pageInfo { hasNextPage } }"""


def number(repo, pr):
    match = URL.fullmatch(pr.get("url", ""))
    return int(match[2]) if match and match[1].casefold() == repo.casefold() else None


def mentions(repo, issue, text, pattern):
    return any((not owner or owner.casefold() == repo.casefold()) and int(n) == issue
               for owner, n in pattern.findall(text))


def fixes(repo, issue, text):
    return mentions(repo, issue, text, FIX)


def similarity(lead, pr):
    title = pr.get("title", "")
    overlap = (leads.words(title) & leads.words(lead.title)) - NOISE
    symbol = len(lead.symbol) >= 5 and lead.symbol.lower() not in leads.GENERIC and bool(
        re.search(r"\b" + re.escape(lead.symbol) + r"\b", title, re.I))
    exact = " ".join(title.casefold().split()) == " ".join(lead.title.casefold().split())
    return exact, symbol, len(overlap)


def candidates(repo, lead, issue, recent):
    """Resolve numbers against the upstream only. Never fetch an issue-supplied URL."""
    ids = {}
    if issue:
        for pr in issue["related_prs"]:
            n = number(repo, pr)
            if n:
                ids[n] = "timeline"
            elif pr.get("state") != "CLOSED":
                lead.hold = lead.hold or "Check unresolved related pull request"
        for comment in issue["comments"]:
            if comment["authorAssociation"] in {"OWNER", "MEMBER", "COLLABORATOR"}:
                duplicate = DUPLICATE.search(comment["body"])
                if duplicate and int(duplicate[1]) != lead.number:
                    lead.hold = lead.hold or f"Maintainer marked duplicate of #{duplicate[1]}"
        for text in [issue["body"], *(c["body"] for c in issue["comments"])]:
            for line in text.splitlines():
                mentioned = {int(n) for n in PR_NUMBER.findall(line)}
                for owner, n in URL.findall(line):
                    if owner.casefold() == repo.casefold():
                        mentioned.add(int(n))
                    else:
                        lead.hold = lead.hold or "Check external related pull request"
                for n in sorted(mentioned):
                    if leads.EXISTING_WORK.search(URL.sub("", line)):
                        ids[n] = "claimed"
                    else:
                        ids.setdefault(n, "discussion")
                if (not mentioned and leads.EXISTING_WORK.search(line)
                        and not re.search(r"\b(?:not|never|haven't|hasn't)\s+(?:yet\s+)?"
                                          r"(?:opened|submitted|created|sent|raised)\b", line, re.I)):
                    lead.hold = lead.hold or "Check competing work mentioned in the discussion"
    for pr in recent:
        if pr.get("state") == "CLOSED":
            continue
        exact, symbol, overlap = similarity(lead, pr)
        text = pr.get("title", "") + "\n" + (pr.get("body") or "")
        linked = lead.number and (fixes(repo, lead.number, text) or mentions(repo, lead.number, text, REFERENCE))
        if not (exact or symbol or overlap >= 3 or linked):
            continue
        n = number(repo, pr)
        if n:
            ids.setdefault(n, "recent")
        else:
            lead.hold = lead.hold or "Check competing PR with incomplete metadata"
    return ids


def targeted(repo, github, lead):
    """Find older PRs that mention a distinctive symbol, including closed attempts."""
    try:
        result = github.client.get("/search/issues",
            q=f'repo:{repo} is:public is:pr in:title,body "{lead.symbol}"', per_page=10)
    except GitHubUnavailable:
        raise
    except OSError:
        lead.hold = lead.hold or "Competing PR search unavailable"
        return []
    items = result.get("items", [])
    if result.get("incomplete_results", True) or result.get("total_count", 0) > len(items):
        lead.hold = lead.hold or "Competing PR search incomplete"
    matches = []
    for pr in items:
        text = pr["title"] + "\n" + (pr.get("body") or "")
        if not re.search(r"\b" + re.escape(lead.symbol) + r"\b", text, re.I):
            continue
        n = number(repo, {"url": pr.get("html_url", "")})
        if n:
            matches.append(n)
    return matches


def details(repo, github, ids):
    """Bound the extra work to one batched query. Missing responses stay unresolved."""
    if not ids:
        return {}
    fields = "\n".join(f"p{n}: pullRequest(number:{n}) {{ {FIELDS} }}" for n in ids)
    query = "query($owner:String!, $name:String!) {repository(owner:$owner, name:$name) {" + fields + "}}"
    try:
        data = github.repository(repo, query)
    except GitHubUnavailable:
        raise
    except OSError:
        return {}
    return {n: data[f"p{n}"] for n in ids if data.get(f"p{n}") and number(repo, data[f"p{n}"]) == n}


def different_intent(lead, title, body):
    """A merged edit to a symbol need not address an independently observed operation."""
    if lead.number or not lead.symbol or not lead.evidence:
        return False
    text = re.sub(r"\b" + re.escape(lead.symbol) + r"\b", "", title + "\n" + body, flags=re.I)
    if len(leads.words(text) - NOISE) < 2:
        return False
    if lead.kind == "performance":
        return not (leads.PERF.search(text) or PERF_WORK.search(text) or
                    re.search(r"\b(?:split|join|compile|unpack|formatting|regexp)\b", text, re.I))
    if lead.kind == "todo":
        terms = leads.words(lead.evidence) - NOISE
        if re.search(r"\b(?:todo|fixme|duplicate\w*|dedup\w*|redundant)\b", text, re.I):
            return False
        return len(terms) >= 2 and not (terms & leads.words(text))
    return False


def unrelated_test_trace(lead, title, body, paths):
    """An old test failure may print a shared method on a different receiver."""
    if (not lead.number or not lead.symbol or not lead.path or not lead.evidence
            or (lead.match or {}).get("confidence") != "high"
            or not lead.match.get("test") or not all(map(leads.is_test, paths))):
        return False
    # Require a named class in the report and a different concrete receiver in
    # the traceback. A bare mention or a similar title is insufficient.
    classes = set(re.findall(r"\b[A-Z][a-zA-Z0-9]*[a-z][A-Z][a-zA-Z0-9]*\b", lead.title))
    if len(classes) != 1 or next(iter(classes)).casefold() in (title + body).casefold():
        return False
    receiver = re.search(r"self = <(?:\w+\.)*(\w+) object at 0x[\da-fA-F]+>\s+def (\w+)\(", body)
    return bool(receiver and receiver[2] == lead.symbol and body.count(lead.symbol) == 1)


def classify(repo, lead, pr, origin):
    if not pr or pr.get("state") not in {"CLOSED", "MERGED", "OPEN"}:
        return "review", "PR details unavailable"
    if pr["state"] == "CLOSED":
        return "historical", "Closed without merging"
    body = pr.get("body") or ""
    title = pr.get("title", "")
    text = title + "\n" + body
    if SECURITY_ISSUE.search(text):
        return "review", "Restricted PR context"
    closing = pr.get("closingIssuesReferences") or {}
    target = f"https://github.com/{repo}/issues/{lead.number}".casefold()
    explicit = lead.number and (fixes(repo, lead.number, text) or any(
        (i.get("url") or "").casefold() == target for i in closing.get("nodes") or []))
    exact, symbol, overlap = similarity(lead, pr)
    files = pr.get("files") or {}
    paths = {f["path"] for f in files.get("nodes") or [] if f and f.get("path")}
    test = (lead.match or {}).get("test")
    same_file = bool(paths & {lead.path, test})
    if PARTIAL.search(text) and (origin != "recent" or explicit or exact or symbol or same_file):
        return "partial", "Possible partial coverage"
    if explicit or exact:
        return "competing", "Explicit issue fix" if explicit else "Same title"
    if lead.number and mentions(repo, lead.number, text, REFERENCE):
        return "review", "PR references this issue without closing it"
    if origin == "claimed":
        return "review", "Discussion reports an implementation"
    complete = (paths and not files.get("pageInfo", {}).get("hasNextPage", True)
                and not closing.get("pageInfo", {}).get("hasNextPage", True))
    if (complete and origin in {"search", "recent"} and pr["state"] == "MERGED"
            and overlap < 2 and different_intent(lead, title, body)):
        return "context", "Earlier merged edit with different intent"
    # A shared file or identifier can identify the code under test rather than a fix.
    # Keep earlier work visible for a current-source comparison. Issue links, partial
    # fixes, overlapping behavior and incomplete metadata still require a hold.
    if (complete and origin in {"search", "recent"} and pr["state"] == "MERGED"
            and not lead.number and lead.kind == "correctness" and lead.path and lead.symbol
            and test and lead.evidence and lead.check and title.strip() and not pr.get("isDraft")
            and (same_file or symbol or lead.symbol.casefold() in text.casefold())):
        subject = leads.terms(lead.title + " " + lead.check) - leads.terms(lead.symbol) - NOISE
        if overlap < 2 and not (subject & leads.terms(text)):
            return "prior", "Merged change shares code. Compare its behavior with the pinned source"
    if same_file:
        return "review", "Overlapping implementation or test"
    if symbol or overlap >= 2:
        return "review", "Shared symbol or title terms"
    if pr.get("isDraft"):
        return "review", "Draft still open"
    if (complete and origin == "search" and pr["state"] == "MERGED" and not overlap
            and unrelated_test_trace(lead, title, body, paths)):
        return "prior", "Historical test traceback on another class. Compare with the pinned source"
    if pr["state"] == "OPEN" and pr.get("updatedAt"):
        updated = datetime.fromisoformat(pr["updatedAt"])
        if datetime.now(timezone.utc) - updated > timedelta(days=90):
            return "review", "Inactive but still open"
    if not lead.path or not complete:
        return "review", "Incomplete overlap evidence"
    if overlap or (lead.symbol and re.search(r"\b"+re.escape(lead.symbol)+r"\b", body, re.I)):
        return "review", "Possible shared behavior"
    return "context", "Different files and subject, no closing link"


def assess(repo, github, found, issues, recent):
    """Apply hard holds first and retain every decision, including closed attempts."""
    notes, checks = {}, []
    for lead in found:
        issue = issues.get(lead.number)
        key = lead.number or (lead.path, lead.symbol)
        if issue:
            for pr in issue["closing_prs"]:
                notes.setdefault(key, []).append(dict(number=number(repo, pr), state=pr["state"],
                    decision="historical" if pr["state"] == "CLOSED" else "linked",
                    reason="Closed without merging" if pr["state"] == "CLOSED" else "Linked as a fix"))
        if lead.hold:
            continue
        ids = candidates(repo, lead, issue, recent)
        checks.append((lead, key, ids))
    checks.sort(key=lambda check: (bool(check[0].hold), not check[0].number,
                                   not check[0].path, -check[0].record()["score"]))
    searches = 0
    for lead, _, group in checks:
        if searches == MAX_SEARCHES:
            break
        if (lead.record()["status"] != "ELIGIBLE" or lead.symbol.lower() in leads.GENERIC
                or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{7,79}", lead.symbol)
                or lead.kind == "performance" and not leads.performance_evidence(lead.record())):
            continue
        for n in targeted(repo, github, lead):
            group.setdefault(n, "search")
        searches += 1
    ids = list(dict.fromkeys(n for _, _, group in checks for n in group))[:MAX_DETAILS]
    metadata = details(repo, github, ids)
    for lead, key, group in checks:
        for n, origin in group.items():
            if lead.number and any(note["number"] == n for note in notes.get(key, ())):
                continue
            pr = metadata.get(n)
            decision, reason = classify(repo, lead, pr, origin)
            note = dict(number=n, state=pr["state"] if pr else "UNKNOWN", decision=decision, reason=reason)
            if decision == "prior":
                note["title"] = pr["title"][:180]
            notes.setdefault(key, []).append(note)
            if decision not in {"context", "historical", "prior"}:
                lead.hold = lead.hold or f"Check competing work at https://github.com/{repo}/pull/{n} ({reason})"
    return notes
