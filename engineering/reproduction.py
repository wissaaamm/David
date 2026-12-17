"""Turn a bounded public Python API example into a test, then prove it offline."""

from dataclasses import replace
import hashlib
import json
import keyword
import math
import re
import xml.etree.ElementTree as ET

from engineering import verification
from engineering.tools import AgentTools


def _identifier(value):
    return (isinstance(value, str) and re.fullmatch(r"[A-Za-z_]\w{0,79}", value, re.ASCII)
            and not keyword.iskeyword(value) and not value.startswith("__"))


def _scalar(value):
    return (value is None or type(value) in (int, bool)
            or (type(value) is float and math.isfinite(value))
            or (isinstance(value, str) and len(value) <= 512))


def _anchored(value, text):
    if isinstance(value, str):
        return any(quote + value + quote in text for quote in ("'", '"', "`")) or text.strip() == value
    return bool(re.search(r"(?<![\w.-])" + re.escape(repr(value)) + r"(?!\w|\.\d)", text))


def example(report, sources):
    """Only emit controller-authored code. No snippets or expressions from the issue."""
    data = report["python_example"]
    try:
        module, function = data["module"], data["function"]
        args, kwargs, actual, expected = [
            json.loads(data[key]) for key in ("args_json", "kwargs_json", "actual_json", "expected_json")]
    except (KeyError, TypeError, ValueError, RecursionError) as error:
        raise ValueError("Invalid Python reproduction data") from error
    if (not isinstance(module, str) or not all(_identifier(p) for p in module.split("."))
            or not _identifier(function)):
        raise ValueError("Invalid Python reproduction import")
    path = module.replace(".", "/")
    paths = [p.removeprefix("src/") for p in sources]
    if not any(p == path + ".py" or p.startswith(path + "/") for p in paths):
        raise ValueError("Reproduction module outside the selected project source")
    if (not isinstance(args, list) or not isinstance(kwargs, dict) or len(args) + len(kwargs) > 24
            or not all(_identifier(k) for k in kwargs)
            or not all(_scalar(v) for v in [*args, *kwargs.values(), actual, expected])
            or actual == expected or not _anchored(actual, report["actual"])
            or not _anchored(expected, report["expected"])):
        raise ValueError("Unsupported or uncorroborated Python reproduction")
    signature = f"assert {actual!r} == {expected!r}"
    if len(signature) > 512:
        raise ValueError("Oversized reproduction assertion")
    arguments = [repr(v) for v in args] + [f"{k}={v!r}" for k, v in kwargs.items()]
    source = (f"from {module} import {function}\n\n\n"
              f"def test_{function}_regression():\n"
              f"    result = {function}({', '.join(arguments)})\n"
              f"    assert result == {expected!r}\n")
    return source, signature


def capture(fresh, plan, source, directory):
    """Run the generated test alone before exposing any implementation edits."""
    record = {"test": plan.test, "commit": plan.commit, "argv": plan.regression}
    try:
        with fresh() as session:
            tools = AgentTools(session)
            tools.edit_file(plan.test, source)
            patch = tools.get_diff().encode()
            (directory / "reproduction.patch").write_bytes(patch)
            record["test_patch_sha256"] = hashlib.sha256(patch).hexdigest()
            messages = verification.run_check(session, plan.regression, plan.budgets.get("regression", 30), record)
        if list(record["tests"].values()) != ["failed"]:
            raise ValueError("Expected exactly one failing reproduction on the original")
        message = next(iter(messages.values())).partition("\n")[0]
        observed = message.removeprefix("AssertionError: ")
        record["observed"] = observed[:512]
        if observed != plan.expected_failure:
            raise ValueError("Original assertion differs from the evaluated behavior")
        record["matched_failure"] = observed
        return replace(plan, expected_failure=observed), patch
    except ET.ParseError as error:
        raise ValueError("Malformed reproduction report") from error
    finally:
        (directory / "reproduction.json").write_text(json.dumps(record, indent=2), encoding="utf-8")
