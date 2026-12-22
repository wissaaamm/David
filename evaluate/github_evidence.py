"""Read public issue and contribution evidence with the discovery API client."""

import base64
import json
import re
from urllib.error import HTTPError
from urllib.parse import unquote, urlsplit


ISSUE_QUERY = """
query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) {
    issue(number: $number) {
      number title url body state updatedAt
      assignees(first: 1) { totalCount }
      labels(first: 25) { nodes { name } }
      comments(last: 30) {
        pageInfo { hasPreviousPage }
        nodes { url body authorAssociation }
      }
      closedByPullRequestsReferences(first: 30, includeClosedPrs: true) {
        pageInfo { hasNextPage }
        nodes { url title state repository { isPrivate } }
      }
      timelineItems(last: 50, itemTypes: [CROSS_REFERENCED_EVENT]) {
        pageInfo { hasPreviousPage }
        nodes {
          ... on CrossReferencedEvent {
            source { ... on PullRequest { url title state body repository { isPrivate } } }
          }
        }
      }
    }
  }
}
"""
BUG_LABEL = re.compile(r"(?:^|[^a-z])bugs?(?:$|[^a-z])", re.I)
SECURITY_ISSUE = re.compile(
    r"\b(?:securit(?:y|ies)|vulnerabilit\w*|CVE-\d{4}|exploit\w*|"
    r"code execution|privilege escalation|(?:authentication|authorization) bypass|"
    r"(?:SQL|command|script) injection|cross.site scripting|SSRF|XSS|"
    r"denial.of.service|remote crash|buffer overflow|use.after.free)\b", re.I,
)
NON_BUG = re.compile(r"\b(?:feature request|enhancement|question|support request|documentation|"
                     r"proposal|duplicate|wontfix|invalid)\b", re.I)
SYMPTOM = re.compile(
    r"\b(?:bug|regression|crash(?:es|ed)?|fails?|broken|incorrect|wrong|unexpected|"
    r"actual (?:behavior|behaviour|result|output)|instead of|does(?:n't| not) work)\b|\bactual:", re.I)
REPRO = re.compile(r"\b(?:to reproduce|steps to reproduce|repro(?:duction)?|minimal example|"
                   r"expected (?:behavior|behaviour|result|output))\b|\bexpected:|```\w*\s*\S", re.I)
ERROR = re.compile(r"Traceback \(most recent call last\)|\b[A-Z]\w*(?:Error|Exception):\s*\S|"
                   r"\bSQLSTATE\[\w+\]")


def likely_bug(issue):
    """Cheap screening only. Full eligibility, policy and model triage still apply."""
    labels = [label["name"] for label in issue["labels"]["nodes"]]
    title = issue["title"]
    body = (issue.get("body") or "")[:6000]
    if (issue["assignees"]["totalCount"] or issue["labels"]["pageInfo"]["hasNextPage"]
            or any(NON_BUG.search(label) for label in labels)
            or NON_BUG.match(title.lstrip("[ ")) or SECURITY_ISSUE.search(" ".join([title, body, *labels]))):
        return False
    text = title + "\n" + body
    signals = (SYMPTOM.search(text), REPRO.search(body), ERROR.search(text))
    return bool(body.strip()) and sum(map(bool, signals)) >= 2


class GitHubEvidence:
    def __init__(self, client):
        self.client = client

    def repository(self, name, query, **variables):
        owner, repo = name.split("/")
        body = json.dumps({
            "query": query, "variables": {"owner": owner, "name": repo, **variables},
        }).encode()
        response = self.client.request("/graphql", body)
        if response.get("errors"):
            raise OSError(response["errors"][0]["message"])
        result = response["data"]["repository"]
        if not result:
            raise OSError(f"GitHub did not return {name}")
        return result

    def metadata(self, name):
        return self.repository(name, """
            query($owner: String!, $name: String!) {
              repository(owner: $owner, name: $name) {
                isPrivate isArchived isDisabled hasIssuesEnabled
                diskUsage licenseInfo { spdxId }
                goMod: object(expression: "HEAD:go.mod") { ... on Blob { text } }
                goSum: object(expression: "HEAD:go.sum") { __typename }
                vendorModules: object(expression: "HEAD:vendor/modules.txt") { __typename }
                primaryLanguage { name }
                languages(first: 10, orderBy: {field: SIZE, direction: DESC}) { nodes { name } }
                labels(first: 30, query: "bug") { nodes { name } }
              }
            }
        """)

    def contribution_guide(self, name):
        profile = self.client.get(f"/repos/{name}/community/profile")
        guide = profile["files"].get("contributing")
        if not guide:
            return ""
        url = urlsplit(guide["url"])
        prefix = "/repos/"
        pieces = unquote(url.path).removeprefix(prefix).split("/")
        if (
            url.netloc != "api.github.com" or not url.path.startswith(prefix)
            or len(pieces) < 4 or pieces[2] != "contents"
            or any(part in ("", ".", "..") for part in pieces)
            or not all(re.fullmatch(r"[\w. -]+", part) for part in pieces)
        ):
            raise ValueError("GitHub returned an unexpected contribution guide path")
        try:
            content = self.client.get(url.path)
        except OSError as exc:
            # An inherited guide can have the project's API URL but the
            # organization's HTML URL. Only follow that exact file on a 404.
            owner = pieces[0]
            guide_path = "/".join(pieces[3:])
            inherited = re.fullmatch(
                rf"https://github\.com/{re.escape(owner)}/\.github/blob/([\w.-]+)/{re.escape(guide_path)}",
                unquote(guide.get("html_url") or ""))
            if (not isinstance(exc.__cause__, HTTPError) or exc.__cause__.code != 404
                    or "/".join(pieces[:2]).casefold() != name.casefold()
                    or not inherited or inherited[1] in (".", "..")):
                raise
            content = self.client.get(f"/repos/{owner}/.github/contents/{guide_path}", ref=inherited[1])
        if content.get("encoding") != "base64":
            raise ValueError("GitHub did not return a readable contribution guide")
        return base64.b64decode(content["content"]).decode("utf-8", "replace")

    def recent_bugs(self, name, metadata):
        labels = [
            item["name"] for item in metadata["labels"]["nodes"]
            if BUG_LABEL.search(item["name"]) and not SECURITY_ISSUE.search(item["name"])
        ]
        # Passing several labels to Repository.issues requires all of them.
        # Aliases collect each label's newest issues in the same request.
        fields = " ".join(
            f'list{index}: issues(first: 5, states: OPEN, labels: [{json.dumps(label)}], '
            'orderBy: {field: CREATED_AT, direction: DESC}) { nodes { number createdAt } }'
            for index, label in enumerate(labels)
        )
        result = self.repository(name, """
            query($owner: String!, $name: String!) {
              repository(owner: $owner, name: $name) {
                recent: issues(first: 20, states: OPEN, orderBy: {field: CREATED_AT, direction: DESC}) {
                  nodes {
                    number createdAt title body assignees(first: 1) { totalCount }
                    labels(first: 25) { nodes { name } pageInfo { hasNextPage } }
                  }
                }
              """ + fields + """ }
            }
        """)
        numbers = {
            issue["number"]: issue["createdAt"]
            for key, connection in result.items() if key != "recent" for issue in connection["nodes"]
        }
        for issue in result["recent"]["nodes"]:
            if likely_bug(issue):
                numbers[issue["number"]] = issue["createdAt"]
        return sorted(numbers, key=lambda number: (numbers[number], number), reverse=True)[:5]

    def issue(self, name, number):
        issue = self.repository(name, ISSUE_QUERY, number=number)["issue"]
        if not issue:
            return None
        discussion = issue["comments"]
        if SECURITY_ISSUE.search(" ".join([
            issue["title"], issue.get("body") or "",
            *(label["name"] for label in issue["labels"]["nodes"]),
            *(comment.get("body") or "" for comment in discussion["nodes"]),
        ])):
            return None

        fixes = issue["closedByPullRequestsReferences"]
        references = issue["timelineItems"]
        return {
            "number": issue["number"], "title": issue["title"], "url": issue["url"],
            "body": (issue.get("body") or "")[:6000], "state": issue["state"],
            "assigned": issue["assignees"]["totalCount"] > 0, "updated_at": issue["updatedAt"],
            "comments": [
                dict(comment, body=(comment.get("body") or "")[:1600])
                for comment in discussion["nodes"]
            ],
            "closing_prs": [
                {"state": pr["state"]} if pr["repository"]["isPrivate"]
                else {key: pr[key] for key in ("state", "url", "title")}
                for pr in fixes["nodes"]
            ],
            "related_prs": [
                {"url": pr["url"], "title": pr["title"], "state": pr["state"], "body": (pr.get("body") or "")[:1200]}
                for event in references["nodes"]
                if (pr := event.get("source")) and not pr["repository"]["isPrivate"]
                and not SECURITY_ISSUE.search(f"{pr['title']} {pr.get('body') or ''}")
            ],
            "incomplete_pr_history": fixes["pageInfo"]["hasNextPage"],
            "older_context_omitted": (
                discussion["pageInfo"]["hasPreviousPage"] or references["pageInfo"]["hasPreviousPage"]
            ),
        }


def availability(issue):
    if issue is None or issue["state"] != "OPEN":
        return "The issue is no longer eligible."
    if issue["assigned"]:
        return "The issue is assigned."
    if any(pr["state"] == "OPEN" for pr in issue["closing_prs"]):
        return "An open PR is linked as a fix."
    if any(pr["state"] == "MERGED" for pr in issue["closing_prs"]):
        return "A merged PR is linked as a fix."
    if issue["incomplete_pr_history"]:
        return "GitHub returned incomplete information on linked fixes."
    return ""
