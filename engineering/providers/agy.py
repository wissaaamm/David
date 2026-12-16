"""Drive the signed-in Antigravity CLI with a single structured JSON conversation."""

import asyncio
import json
import shutil
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

from engineering.providers import Model, ModelResult
from engineering.providers.operations import (
    INSTRUCTIONS, MAX_CALLS, MAX_INPUT, MAX_OUTPUT, TOOLS, TURN_SECONDS, invoke,
)


EFFORTS = {"none", "low", "medium", "high", "xhigh", "max"}
AGENT = "david-engineer"
PROFILE = f"""---
name: {AGENT}
description: Return engineering decisions for David's offline sandbox.
mainAgent: true
subagent: false
excludeDefaultComponents: true
tools: [finish]
inheritMcp: false
inheritCustomizations: false
hooks: ["//.agents/hooks.json"]
---
{INSTRUCTIONS}

Each turn, call Antigravity's finish exactly once to submit a single JSON
decision to David. Use no other native tools. Do not emit plain text.
Set operation and put only its arguments alongside it at the top level.
David executes the operation and sends back untrusted data. For example:
{{"operation":"read_file","path":"src/file.php","start":1,"end":50}}
Use the finish tool even for intermediate decisions such as read_file.
Only when the entire assignment is done or blocked set operation to
"finish" and include a summary.
"""
SCHEMA = {
    "type": "object", "required": ["operation"], "additionalProperties": False,
    "properties": {
        "operation": {"type": "string", "enum": [*TOOLS, "finish"]},
        "summary": {"type": "string"},
        **{key: field for schema, _ in TOOLS.values()
           for key, field in schema.model_json_schema()["properties"].items()},
    },
}


def parse_models(output):
    models = []
    for line in output.splitlines():
        identifier, _, name = line.partition("\t")
        if not identifier or not name:
            continue
        suffix = identifier.rsplit("-", 1)[-1]
        effort = suffix if suffix in EFFORTS else None
        models.append(Model(identifier, name, effort))
    if not models:
        raise RuntimeError("No models returned by agy models. Check your Antigravity login.")
    return models


async def read_event(stream):
    line = await stream.readline()
    if not line:
        raise RuntimeError("Antigravity ended the conversation unexpectedly")
    event = json.loads(line)
    if not isinstance(event, dict):
        raise ValueError("Invalid Antigravity event")
    return event


async def exchange(process, content):
    message = {"event": "user", "message": {"content": json.dumps(content, ensure_ascii=False)}}
    process.stdin.write(json.dumps(message).encode() + b"\n")
    await process.stdin.drain()
    while True:
        event = await read_event(process.stdout)
        if event.get("event") == "step_update":
            step = event.get("step_update")
            if not isinstance(step, dict) or (
                step.get("step_type") == "tool" and step.get("tool_name") != "finish"
            ):
                raise RuntimeError("Unexpected native Antigravity tool call")
            continue
        if event.get("event") != "result":
            raise RuntimeError("Unexpected Antigravity event")
        result = event.get("result", {})
        if not isinstance(result, dict):
            raise ValueError("Malformed Antigravity result")
        if result.get("status") != "SUCCESS":
            raise RuntimeError("Antigravity failed: " + str(result.get("error", "unknown error"))[:300])
        return result


def parse_decision(result):
    decision = result.get("structured_output")
    if decision is None:
        # CLI 1.5.32 can return several copies of the same JSON object in
        # response with no structured_output. Never replay a repeated edit.
        raw = result.get("response")
        if not isinstance(raw, str):
            raise ValueError("Missing Antigravity decision")
        decoder = json.JSONDecoder()
        raw = raw.strip()
        decision, end = decoder.raw_decode(raw)
        while end < len(raw):
            while raw[end].isspace():
                end += 1
            other, end = decoder.raw_decode(raw, end)
            if other != decision:
                raise ValueError("Conflicting Antigravity decisions")
    if not isinstance(decision, dict):
        raise ValueError("Invalid Antigravity decision")
    return dict(decision)


async def conversation(process, model, task, call):
    content = {"assignment": task, "operations": {
        name: {"description": description, "parameters": schema.model_json_schema()}
        for name, (schema, description) in TOOLS.items()
    }}
    for calls in range(MAX_CALLS + 1):
        result = await exchange(process, content)
        # Antigravity's stream reports cumulative totals, including prior turns.
        usage = result.get("usage")
        if not isinstance(usage, dict):
            raise RuntimeError("Missing Antigravity token usage")
        inputs, outputs = usage.get("input_tokens"), usage.get("output_tokens")
        if any(type(n) is not int or n < 0 for n in (inputs, outputs)):
            raise RuntimeError("Missing Antigravity token usage")
        if inputs >= MAX_INPUT or outputs >= MAX_OUTPUT:
            raise RuntimeError("Engineering budget exhausted")
        decision = parse_decision(result)
        operation = decision.pop("operation", None)
        if operation == "finish":
            summary = decision.get("summary")
            if set(decision) != {"summary"} or not isinstance(summary, str) or not summary.strip():
                raise ValueError("Expected a final Antigravity summary")
            return ModelResult(summary, calls, inputs, outputs, (model,))
        if calls == MAX_CALLS:
            raise RuntimeError("Engineering tool limit reached")
        if not isinstance(operation, str) or operation not in TOOLS:
            raise ValueError("Unknown Antigravity operation")
        text, ok = invoke(call, operation, decision)
        content = {"operation": operation, "success": ok, "untrusted_result": text}


class Antigravity:
    def __init__(self, executable, directory):
        self.executable = executable
        self.directory = directory
        self.models = {}

    async def query(self, *args):
        process = await asyncio.create_subprocess_exec(
            self.executable, *args, cwd=self.directory, stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        try:
            stdout, stderr = await asyncio.wait_for(process.communicate(), 30)
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()
        if process.returncode:
            raise RuntimeError("Antigravity CLI failed: " + stderr.decode(errors="replace")[-350:])
        return stdout.decode("utf-8")

    async def list_models(self):
        models = parse_models(await self.query("models"))
        self.models = {m.id: m for m in models}
        return models

    @asynccontextmanager
    async def session(self, identifier):
        model = self.models[identifier]
        # Trust only a disposable directory populated by David. No checkout,
        # prompt, command output or model-generated files go in this directory.
        profile = self.directory / ".agents" / "agents" / f"{AGENT}.md"
        profile.parent.mkdir(parents=True, exist_ok=True)
        profile.write_text(PROFILE, encoding="utf-8")
        # Only finish transports the JSON decision. Veto native actions before
        # execution in addition to the profile and session permission rules.
        (self.directory / ".agents" / "deny.py").write_text(
            """import json, sys
decision = "deny"
try:
    if json.load(sys.stdin)["toolCall"]["name"] == "finish":
        decision = "allow"
except (ValueError, TypeError, KeyError):
    pass
print(json.dumps({"decision": decision}))
""",
            encoding="utf-8")
        veto = {"type": "command", "command": f'"{sys.executable}" -I -B .agents/deny.py'}
        hooks = {"david": {"PreToolUse": [{"matcher": ".*", "hooks": [veto]}]}}
        (self.directory / ".agents" / "hooks.json").write_text(json.dumps(hooks), encoding="utf-8")
        settings = json.dumps({
            "trustedWorkspaces": [str(self.directory), str(self.directory.resolve())],
            "toolPermission": "request-review",
            "permissions": {"deny": [f"{kind}(*)" for kind in
                            ("read_file", "write_file", "command", "read_url", "execute_url", "mcp")]},
        })
        if AGENT not in (await self.query("--settings", settings, "agents")).splitlines():
            raise RuntimeError("Antigravity did not discover the restricted David agent")
        flags = ["--settings", settings, "--agent", AGENT, "--model", model.id,
                 "--disable-slash-commands", "--input-format", "stream-json",
                 "--output-format", "stream-json", "--json-schema", json.dumps(SCHEMA)]
        if model.effort:
            flags.extend(["--effort", model.effort])
        process = await asyncio.create_subprocess_exec(
            self.executable, *flags, cwd=self.directory, stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL, limit=2**22)
        try:
            event = await asyncio.wait_for(read_event(process.stdout), 30)
            init = event.get("init", {})
            if (event.get("event") != "init" or not isinstance(init, dict) or init.get("agent") != AGENT
                    or init.get("model") != model.id or init.get("permission_mode") != "request-review"
                    or Path(init.get("cwd", "")).resolve() != self.directory.resolve()
                    or init.get("json_schema") != SCHEMA):
                raise RuntimeError("Antigravity did not activate the requested session settings")
            yield process
        finally:
            process.stdin.close()
            try:
                await asyncio.wait_for(process.communicate(), 3)
            except TimeoutError:
                process.kill()
                await process.communicate()

    async def check_model(self, model):
        async with self.session(model):
            pass

    async def run(self, model, task, call):
        async with asyncio.timeout(TURN_SECONDS), self.session(model) as process:
            return await conversation(process, model, task, call)


@asynccontextmanager
async def connect():
    executable = shutil.which("agy")
    if not executable:
        raise RuntimeError("Install Antigravity CLI and sign in with agy login.")
    with TemporaryDirectory(prefix="david-agy-") as directory:
        yield Antigravity(executable, Path(directory))
