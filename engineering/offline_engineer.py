"""A bounded regression-first assignment for a source or issue opportunity."""
from dataclasses import asdict
import json
from pathlib import Path
import re
import tempfile
from xml.etree import ElementTree

from engineering import offline, plan, review, runner, verification
from evaluate.inspection import TEXT, object_schema


TEST = """Write a minimal new pytest file exercising the reported public behavior. Use the existing
project style. No mocks of the implementation, skips, environment changes or timing assertions.
Use a plain assertion. Predict the specific pytest assertion fragment or exact exception type
and message on the original implementation. Return empty fields if uncertain."""
FIX = """The regression failed as predicted. Fix only this root cause using a single local edit
in the indicated implementation file. Return the unique exact original substring and its replacement
as plain text. Preserve surrounding formatting. Do not edit tests or change behavior to detect tests.
If a safe fix requires more scope, return empty fields."""


def write(directory, name, data):
    (directory / name).write_text(json.dumps(data, indent=2), encoding="utf-8")


def replacement(original, edit):
    before, after = edit["before"], edit["after"]
    if not before.strip() or before == after or original.count(before) != 1 or "\0" in after:
        raise ValueError("Expected one unique source edit")
    return original.replace(before, after, 1)


def run(parent, row, context, diagnosis, request, journal, job, model, *, dashboard=False, effort='medium'):
    repo, commit = row["repo"], row["commit"]
    parent.mkdir(exist_ok=True, parents=True)
    directory = Path(tempfile.mkdtemp(dir=parent, prefix="run-" if dashboard else "attempt-"))
    if dashboard:
        journal.artifacts(directory)
    job["directory"] = directory.name
    task = json.dumps(dict(key=row["key"], commit=commit, diagnosis=diagnosis))
    (directory / "task.txt").write_bytes(task.encode())
    with runner.checkout(repo, commit) as tree:
        entries = runner.tree_entries(tree, commit, recursive=True)
        _, blob = runner.inspect_tree(tree, commit, repo, "python", "none")
        # No synthetic GitHub issue number for independent discoveries.
        hints = dict(actual=" ".join([row["path"], context.get("test_path", "")]))
        sources, test, target, _, _ = plan._select(hints, entries, True)
        if sources != [row["path"]]:
            raise ValueError("Cannot isolate the indicated source")
        assignment = dict(context, diagnosis=diagnosis, regression_path=test,
                          existing_test=target, model_target=row["path"])
        draft = request("regression", TEST, assignment, object_schema(content=TEXT, signature=TEXT))
        signature = draft["signature"].strip()
        if not signature.startswith("assert ") and not re.fullmatch(r"\w+(Error|Exception): .+", signature):
            raise ValueError("Expected a specific assertion or exception")
        spec = plan.generate(repo, commit, "python", entries, blob, hints, expected_failure=signature)
        write(directory, "plan.json", asdict(spec))
        with offline.snapshot(tree, commit) as session:
            test_patch = session.edit(test, None, draft["content"].rstrip() + "\n")
            (directory / "regression.patch").write_bytes(test_patch)
            if dashboard:
                journal.event("testing", "Reproducing the original failure")
            record = {}
            messages = None
            try:
                messages = session.execute(test_patch, spec.regression, verification.LIMITS["regression"], record)
            except ElementTree.ParseError as error:
                raise ValueError("Invalid JUnit report during reproduction") from error
            finally:
                write(directory, "reproduction.json", dict(result=record, failures=messages))
            if not verification.reproduced(record, messages, signature):
                job.update(status="NO_REPRODUCTION", reason="Expected failure did not reproduce")
                return
            job["reproduced"] = True
            edit = request("engineering", FIX, dict(assignment, regression=draft, failure=record["excerpt"]),
                           object_schema(before=TEXT, after=TEXT))
            data = blob(row["path"])
            fixed = replacement(data.decode(), edit)
            patch = session.combine(test_patch, session.edit(row["path"], ("100644", data), fixed))
        (directory / "changes.patch").write_bytes(patch)
        env = dict(repository=repo, commit=commit, runtime="python", profile="none", postgres=False,
                   images={"python": "opensource-python:3.13"}, dependencies_sha256=None)
        # Recreate the snapshot and the diff, then test every side in its own disposable container.
        with offline.snapshot(tree, commit) as clean:
            replay = clean.combine(clean.edit(test, None, draft["content"].rstrip() + "\n"),
                                   clean.edit(row["path"], ("100644", blob(row["path"])), fixed))
            if replay != patch:
                raise ValueError("Patch replay mismatch")
            if dashboard:
                journal.event("testing", "Replaying the regression and existing suites")
            verdict = verification.verify_stages(clean.execute, patch, spec, env)
        write(directory, "verification.json", verdict)
        job.update(status=verdict["status"], reason=verdict["reason"])
        if not verdict["verified"]:
            return
        result = dict(repository=repo, commit=commit, runtime="python", deps="none", postgres=False,
                      preflight=dict(images=env["images"], dependencies_sha256=None),
                      verification_status="VERIFIED", stop_reason="verified", patch_sha256=verdict["patch_sha256"])
        write(directory, "result.json", result)
        review._evidence(directory)
        job["verified_sha256"] = verdict["patch_sha256"]
        decision = review.review(directory, model=model, effort=effort, tree=tree, journal=journal)
        result["review_decision"] = decision["decision"]
        write(directory, "result.json", result)
        job.update(status=decision["decision"], reason=decision["summary"])
        if decision["approved"]:
            path = review.approved_patch(directory, repo, commit, task)
            job.update(status="APPROVED", patch=path.name)
