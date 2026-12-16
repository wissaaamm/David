"""GitHub Copilot SDK adapter. Only David's sandbox callbacks are model tools."""

import asyncio
from contextlib import asynccontextmanager
from tempfile import TemporaryDirectory

from copilot import (
    CopilotClient, JsonRpcError, RuntimeConnection, SessionEventType, Tool, ToolResult, ToolSet,
)
from copilot.generated.rpc import ModelPolicyState, ModelsListRequest, PermissionDecisionReject

from engineering.providers import Model, ModelResult, ToolCall
from engineering.providers.operations import (
    INSTRUCTIONS, MAX_CALLS, MAX_INPUT, MAX_OUTPUT, TOOLS, TURN_SECONDS, invoke,
)


class Turn:
    def __init__(self, call: ToolCall | None):
        self.call = call
        self.calls = self.inputs = self.outputs = 0
        self.models = set()
        self.stopped = asyncio.Event()

    def on_event(self, event):
        if event.type == SessionEventType.ASSISTANT_USAGE:
            self.models.add(event.data.model)
            self.inputs += event.data.input_tokens or 0
            self.outputs += event.data.output_tokens or 0
            if self.inputs >= MAX_INPUT or self.outputs >= MAX_OUTPUT:
                self.stopped.set()

    def tool(self, name):
        schema, description = TOOLS[name]

        def handle(invocation):
            if self.call is None or self.stopped.is_set() or self.calls >= MAX_CALLS:
                self.stopped.set()
                return ToolResult("Engineering budget exhausted", "denied")
            self.calls += 1
            text, ok = invoke(self.call, name, invocation.arguments)
            return ToolResult(text, "success" if ok else "failure")

        return Tool(name, description, handler=handle, parameters=schema.model_json_schema(),
                    skip_permission=True, defer="never")


class Copilot:
    def __init__(self, client):
        self.client = client

    async def list_models(self):
        async with asyncio.timeout(30):
            if not (await self.client.get_auth_status()).isAuthenticated:
                raise RuntimeError("Sign in with copilot login before using David.")
            # The high-level list_models() drops the separate Auto metadata.
            # Student accounts can have Auto access with zero named models.
            catalog = await self.client.rpc.models.list(ModelsListRequest())
        choices = [Model(m.id, m.name) for m in catalog.models
                   if m.policy is None or m.policy.state == ModelPolicyState.ENABLED]
        if catalog.auto is not None and all(m.id != "auto" for m in catalog.models):
            choices.append(Model("auto", "Auto (Copilot selects the model)"))
        if not choices:
            raise RuntimeError("No selectable models. Check the account in Copilot CLI.")
        return choices

    @asynccontextmanager
    async def session(self, model, turn):
        allowed = ToolSet()
        for name in TOOLS:
            allowed.add_custom(name)
        async with await self.client.create_session(
            model=model, tools=[turn.tool(name) for name in TOOLS], available_tools=allowed,
            system_message={"mode": "replace", "content": INSTRUCTIONS},
            on_permission_request=lambda *_: PermissionDecisionReject(),
            on_event=turn.on_event, allow_multiple_tool_calls=False,
            enable_config_discovery=False, enable_file_hooks=False, enable_skills=False,
            enable_host_git_operations=False, enable_session_store=False,
            skip_custom_instructions=True, enable_on_demand_instruction_discovery=False,
            included_builtin_agents=[], skip_embedding_retrieval=True,
            custom_agents_local_only=True, memory={"enabled": False},
            enable_session_telemetry=False, manage_schedule_enabled=False,
            large_output={"enabled": False}, infinite_sessions={"enabled": False},
        ) as session:
            current = await session.rpc.model.get_current()
            if current.model_id != model:
                raise RuntimeError("Copilot did not activate the requested model")
            metadata = await session.rpc.tools.get_current_metadata()
            if sorted(t.name for t in metadata.tools or []) != sorted(TOOLS):
                raise RuntimeError("Copilot did not restrict this session to David's five tools")
            yield session

    async def check_model(self, model):
        async with asyncio.timeout(30), self.session(model, Turn(None)):
            pass

    async def run(self, model, task, call):
        turn = Turn(call)
        async with asyncio.timeout(TURN_SECONDS), self.session(model, turn) as session:
            response = asyncio.create_task(session.send_and_wait(task, timeout=TURN_SECONDS))
            stop = asyncio.create_task(turn.stopped.wait())
            try:
                await asyncio.wait((response, stop), return_when=asyncio.FIRST_COMPLETED)
                if turn.stopped.is_set():
                    raise RuntimeError("Engineering budget exhausted")
                try:
                    message = response.result()
                except Exception as error:
                    # The SDK raises a plain Exception for session.error events.
                    raise RuntimeError(f"Copilot task failed: {error}") from error
                if not message or not message.data.content:
                    raise RuntimeError("Copilot returned no final message")
                return ModelResult(message.data.content, turn.calls, turn.inputs, turn.outputs,
                                   tuple(sorted(turn.models)))
            finally:
                stop.cancel()
                if not response.done():
                    response.cancel()
                    await session.abort()
                await asyncio.gather(response, stop, return_exceptions=True)


@asynccontextmanager
async def connect():
    # Use the SDK's protocol-matched runtime. CLI mode supports the existing
    # Copilot login. Never use the assigned checkout as the SDK working directory.
    runtime = RuntimeConnection.for_stdio()
    with TemporaryDirectory(prefix="david-copilot-") as directory:
        try:
            async with CopilotClient(mode="copilot-cli", connection=runtime,
                                     working_directory=directory, use_logged_in_user=True) as client:
                yield Copilot(client)
        except JsonRpcError as error:
            raise RuntimeError(f"Copilot request failed: {error}") from error
