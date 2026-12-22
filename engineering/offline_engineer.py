"""A bounded regression-first assignment for a source or issue opportunity."""
from dataclasses import asdict
import json
from pathlib import Path
import re
import tempfile
from xml.etree import ElementTree

from engineering import native, offline, plan, review, runner, universal, verification
from evaluate.inspection import TEXT, object_schema


TEST = """Write a minimal new pytest file exercising the reported public behavior. Use the existing
project style. No mocks of the implementation, skips, environment changes or timing assertions.
Use a plain assertion. Predict the specific pytest assertion fragment or exact exception type
and message on the original implementation. Return empty fields if uncertain."""
CONTROL = """ Also return a complete positive control file in control. Exercise the same public API
and assertion style on a nearby known-valid input. This file must pass on the original code.
The separate content file must exercise only the suspected failure. No shell commands."""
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


def requested_callers(row, diagnosis):
    plan_text = diagnosis.get("regression_test", "")
    return sorted({site["caller"] for site in row.get("possible_callers", [])
                   if re.search(r"\b" + re.escape(site["caller"]) + r"\b", plan_text)})


def calls_requested_api(path, body, names):
    from discovery import leads, retrieval
    for line in retrieval.test_code(path, body.splitlines()):
        if any(name in names and leads.declaration(line, path) != name for name in retrieval.CALL.findall(line)):
            return True
    return False


def run(parent, row, context, diagnosis, request, journal, job, model, *, dashboard=False, effort='medium',
        experiment=None, confirm=None):
    repo, commit = row["repo"], row["commit"]
    runtime = universal.runtime_for(row)
    if not runtime:
        raise ValueError("No suitable offline runtime for the cited file")
    parent.mkdir(exist_ok=True, parents=True)
    directory = Path(tempfile.mkdtemp(dir=parent, prefix="run-" if dashboard else "attempt-"))
    if dashboard:
        journal.artifacts(directory)
    job["directory"] = directory.name
    task = json.dumps(dict(key=row["key"], commit=commit, diagnosis=diagnosis))
    (directory / "task.txt").write_bytes(task.encode())
    with runner.checkout(repo, commit) as tree:
        entries = runner.tree_entries(tree, commit, recursive=True)
        _, blob = runner.inspect_tree(tree, commit, repo, runtime, "none")
        # No synthetic GitHub issue number for independent discoveries.
        hints = dict(actual=" ".join([row["path"], context.get("test_path", "")]))
        if runtime == "python":
            sources, test, target, _, _ = plan._select(hints, entries, True, plan.pytest_patterns(entries, blob))
            if sources != [row["path"]]:
                raise ValueError("Cannot isolate the indicated source")
            prompt = TEST
        else:
            target = context.get("test_path")
            test = native.select(runtime, row["path"], target, entries, blob)
            prompt = native.PROMPT + native.RULES[runtime]
        assignment = dict(context, diagnosis=diagnosis, regression_path=test,
                          existing_test=target, model_target=row["path"])
        probe = diagnosis.get("decision") == "PROBE"
        if probe:
            if experiment is not None:
                from discovery import experiments
                if not confirm or not experiments.valid(row, experiment):
                    raise ValueError("Unconfirmed documented experiment")
                draft = experiment
                write(directory, "experiment.json", experiment)
            else:
                callers = requested_callers(row, diagnosis) if job.get("initial_experiment") else []
                if callers:
                    assignment["required_callers"] = callers
                    prompt += (" Both files must directly invoke the same named entry point from required_callers."
                               " A helper-only test does not exercise the requested public path.")
                draft = request("probe", prompt + CONTROL, assignment,
                                object_schema(content=TEXT, signature=TEXT, control=TEXT))
                if callers and not any(all(calls_requested_api(test, draft[field], {name})
                                           for field in ("control", "content")) for name in callers):
                    job.update(status="DEFER", reason="Test pair did not exercise the requested caller")
                    return
            if not draft["control"].strip() or draft["control"].strip() == draft["content"].strip():
                job.update(status="DEFER", reason="Missing distinct positive control")
                return
        else:
            draft = request("regression", prompt, assignment, object_schema(content=TEXT, signature=TEXT))
        if not draft["content"].strip() or not draft["signature"].strip():
            job.update(status="DEFER", reason="No reliable regression or failure prediction")
            return
        signature = draft["signature"].strip()
        if runtime == "python":
            if not signature.startswith("assert ") and not re.fullmatch(r"\w+(Error|Exception): .+", signature):
                raise ValueError("Expected a specific assertion or exception")
            spec = plan.generate(repo, commit, runtime, entries, blob, hints, expected_failure=signature)
        else:
            spec = native.generate(repo, commit, runtime, row["path"], test, target, signature)
        write(directory, "plan.json", asdict(spec))
        bundle = row.get("offline_check", {}).get("bundle")
        with offline.snapshot(tree, commit, runtime) as session:
            if bundle:
                session.prepare(commit, bundle)
            elif dashboard and "offline_check" not in row and getattr(journal.args, "deps", None) == "auto":
                session.prepare(commit)
                bundle = session.bundle
            if probe:
                control = session.edit(test, None, draft["control"].rstrip() + "\n")
                result = {}
                journal.event("testing", "Checking a valid input on the original revision")
                try:
                    session.execute(control, spec.regression, spec.budget("regression"), result)
                except ElementTree.ParseError as error:
                    raise ValueError("Invalid JUnit report for control") from error
                finally:
                    write(directory, "control.json", result)
                if result.get("returncode") != 0 or set(result.get("tests", {}).values()) != {"passed"}:
                    job.update(status="DEFER", reason="Positive control did not pass")
                    return
            test_patch = session.edit(test, None, draft["content"].rstrip() + "\n")
            (directory / "regression.patch").write_bytes(test_patch)
            if dashboard:
                journal.event("testing", "Reproducing the original failure")
            record = {}
            messages = None
            try:
                messages = session.execute(test_patch, spec.regression, spec.budget("regression"), record)
            except ElementTree.ParseError as error:
                raise ValueError("Invalid JUnit report during reproduction") from error
            finally:
                write(directory, "reproduction.json", dict(result=record, failures=messages))
            if not verification.reproduced(record, messages, signature):
                if probe and (record.get("returncode") or set(record["tests"].values()) != {"passed"}):
                    job.update(status="DEFER", reason="Experiment inconclusive, unexpected test outcome")
                else:
                    job.update(status="NO_REPRODUCTION", reason="Expected failure did not reproduce")
                return
            job["reproduced"] = True
            if experiment is not None:
                if list(record["tests"].values()) != ["failed"] or len(result["tests"]) != 1:
                    job.update(status="DEFER", reason="Expected one control and one regression")
                    return
                context["observation"] = dict(control="passed", failure=record["excerpt"][:1200])
                diagnosis = confirm()
                job["diagnosis"] = diagnosis
                if diagnosis["decision"] not in ("READY", "PROBE"):
                    job.update(status="PASS_OVER" if diagnosis["decision"] == "PASS" else "DEFER",
                               reason=diagnosis["reason"])
                    return
                if (not all(diagnosis[k].strip() for k in ("root_cause", "actual", "expected", "regression_test"))
                        or diagnosis["actual"].strip() == diagnosis["expected"].strip()):
                    job.update(status="DEFER", reason="Unconfirmed cause of documented failure")
                    return
                assignment["diagnosis"] = diagnosis
                write(directory, "diagnosis.json", diagnosis)
                if diagnosis["decision"] == "PROBE":
                    # A request for new caller evidence cannot confirm the original unit test.
                    job.pop("reproduced")
                    job.update(status="PROBE", initial_experiment=directory.name)
                    return
            edit = request("engineering", FIX, dict(assignment, regression=draft, failure=record["excerpt"]),
                           object_schema(before=TEXT, after=TEXT))
            data = blob(row["path"])
            fixed = replacement(data.decode(), edit)
            patch = session.combine(test_patch, session.edit(row["path"], ("100644", data), fixed))
        (directory / "changes.patch").write_bytes(patch)
        env = dict(repository=repo, commit=commit, runtime=runtime, profile="registry" if bundle else "none", postgres=False,
                   images={runtime: universal.IMAGES[runtime]}, dependencies_sha256=bundle)
        # Recreate the snapshot and the diff, then test every side in its own disposable container.
        with offline.snapshot(tree, commit, runtime) as clean:
            if bundle:
                clean.prepare(commit, bundle)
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
        result = dict(repository=repo, commit=commit, runtime=runtime, deps=env["profile"], postgres=False,
                      preflight=dict(images=env["images"], dependencies_sha256=bundle),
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
