"""A bounded evidence loop over the already screened, pinned public snapshot."""
import json
from pathlib import PurePosixPath
import re

from discovery import leads, retrieval
from evaluate.inspection import TEXT, choices, object_schema

MAX_FOLLOWUPS = 2
MAX_TOKENS = 40_000
DECISION = object_schema(decision=choices("READ", "PROBE", "READY", "PASS", "DEFER"),
                         reason=TEXT, root_cause=TEXT, actual=TEXT, expected=TEXT, regression_test=TEXT,
                         question=TEXT, scope=choices("source", "tests", "docs", "callers", ""),
                         query=TEXT, path=TEXT)
PROMPT = """Trace a concrete public call. Identify the project requirement and relevant prior work.
Check the documented scope against actual caller inputs, implementation branches and test assertions.
Refute the prediction if callers normalize that input or the examples establish another contract.
Use READ for missing decisive evidence. A comment by itself is insufficient to justify a change.
For an uncertain assessment, use the expanded source and tests to resolve the specific gap.
Compare merged changes with the current implementation. If the same behavior is already covered,
PASS. If you cannot establish a distinct outstanding defect, DEFER before proposing a test.
A test name, missing case or inconsistent API alone cannot establish a bug. PASS on counterevidence,
unreachable cases and duplicates. DEFER if ambiguous and no specific next check is possible.
READ for a decisive missing fact. Give one question, scope, a short literal query (symbol or phrase),
and optionally the exact repository path. Search callers by symbol. No regexes, commands or tools.
PROBE to test a specific, supported contract with a valid control and one suspected counterexample.
If observation already records a failing experiment, use READY only if that exact test establishes
a reachable defect. Use PROBE for a different test needed to prove it through the real caller.
Explain the requirement and cause, predict actual vs expected behavior and outline both inputs in
regression_test. Use READY only for an already clear, important, small correctness bug with a
deterministic regression plan. Both routes must prove failure before any fix. A test gap needs a
control. Respect remaining follow-ups. Leave unused fields empty. Keep each field under 400 chars."""


def lookup(source, row, answer):
    """Literal search only. Model strings never become filesystem paths or Git arguments."""
    scope, query, path = (answer[k].strip() for k in ("scope", "query", "path"))
    if not scope or not 2 <= len(query) <= 96 or not query.isprintable():
        return []
    suffix = PurePosixPath(row["path"]).suffix
    hits = []
    for name in source.files:
        if (path and name != path or not source.safe_path(name)
                or leads.IGNORED_PATHS.intersection(name.lower().split("/"))
                or leads.SECURITY_ISSUE.search(name)):
            continue
        ext = PurePosixPath(name).suffix
        if scope == "docs":
            if ext.lower() not in (".md", ".rst", ".adoc"):
                continue
        elif (leads.EXTENSIONS.get(ext) != leads.EXTENSIONS[suffix]
              or leads.is_test(name) != (scope == "tests")):
            continue
        hits.append(name)
    preferred = (row["path"], row.get("match", {}).get("test"))
    hits.sort(key=lambda p: (p not in preferred, query.lower() not in p.lower(), p.count("/"), p))
    pattern = re.compile(re.escape(query) + (r"\s*\(" if scope == "callers" else ""), re.I)
    excerpts, definitions = [], []
    seek_definition = scope == "source" and query.isidentifier()
    for name, data in source.blobs(hits[:240]):
        if b"\0" in data:
            continue
        lines = data.decode("utf-8", "replace").splitlines()
        if retrieval.GENERATED.search("\n".join(lines[:6])):
            continue
        if seek_definition:
            found = next(((a, b) for a, b, name_ in retrieval.definitions(name, lines)
                          if name_ == query), None)
            if found:
                start, end = found
                excerpt = retrieval.definition_excerpt(lines, start, end)
                if not leads.SECURITY_ISSUE.search(excerpt):
                    definitions.append(dict(path=name, line=start+1, excerpt=excerpt))
                if len(definitions) == 3:
                    break
                continue
        if len(excerpts) == 3:
            continue
        for pos, line in enumerate(lines):
            if not pattern.search(line[:1000]):
                continue
            if scope == "callers" and (retrieval.COMMENT.match(line) or leads.declaration(line, name) == query):
                continue
            excerpt = "\n".join(s[:240] for s in lines[max(0, pos-4):pos+13])[:1800]
            if not leads.SECURITY_ISSUE.search(excerpt):
                excerpts.append(dict(path=name, line=pos+1, excerpt=excerpt))
                break
        if len(excerpts) == 3 and not seek_definition:
            break
    return (definitions + excerpts)[:3]


def room(log, key, step, reserve):
    """Check reported usage before new requests. Completed checkpoints remain reusable."""
    spent = 0
    for saved, usage in log.db.execute(
            "SELECT step,usage FROM calls WHERE job IS ? AND phase IN ('investigation','followup')",
            (log.job,)):
        if saved == step:
            return True  # Journal.begin still validates the exact inputs and pending calls.
        if saved == key or saved.startswith(key + "/read/"):
            counts = json.loads(usage or "null") or {}
            spent += sum(counts.get(k) or 0 for k in ("input_tokens", "output_tokens"))
    return (spent < MAX_TOKENS and log.args.max_calls - log.calls > reserve
            and log.args.max_tokens - log.tokens > reserve * 15_000
            and log.attempts < log.args.max_attempts)


def assess(source, row, context, log, ask):
    key = row["key"]
    history = []
    for turn in range(MAX_FOLLOWUPS + 1):
        step = key if not turn else f"{key}/read/{turn}"
        if not room(log, key, step, 3):
            return dict(decision="DEFER", reason="Preserving resources for regression, fix and review")
        answer = ask("followup" if turn else "investigation", step, PROMPT,
                     dict(context, followups_remaining=MAX_FOLLOWUPS-turn, checks=list(history)), DECISION)
        decision = answer["decision"]
        probe = decision == "PROBE" or (decision == "READY" and row.get("match", {}).get("test_gap"))
        if decision != "READ" and not probe:
            break
        # The last read may produce a complete controlled regression plan. Hand it
        # to verification without another lookup or another investigator request.
        if turn == MAX_FOLLOWUPS and decision != "PROBE":
            return dict(decision="DEFER", reason="Follow-up limit reached. " + answer["reason"])
        if probe:
            if (not all(answer[k].strip() for k in ("actual", "expected", "root_cause", "regression_test"))
                    or answer["actual"].strip() == answer["expected"].strip()):
                return dict(decision="DEFER", reason="Incomplete controlled regression plan")
            if not room(log, key, key + "/probe", 2):
                return dict(decision="DEFER", reason="Insufficient budget for a controlled experiment")
            answer["decision"] = "PROBE"
            log.event("probe", "Controlled regression · " + answer["regression_test"][:240])
            break
        question = answer["question"].strip()
        request = {k: answer[k].strip() for k in ("scope", "query", "path")}
        if not question or any(h["request"] == request for h in history):
            return dict(decision="DEFER", reason="No distinct evidence request. " + answer["reason"])
        found = lookup(source, row, answer)
        log.event("evidence", f"Follow-up {turn+1} · {question[:200]} · {len(found)} excerpts")
        history.append(dict(question=question[:400], request=request, excerpts=found))
    if history:
        context["checks"] = history
    return {k: answer[k] for k in ("decision", "reason", "actual", "expected", "root_cause", "regression_test")}
