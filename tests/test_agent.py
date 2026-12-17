import asyncio
import importlib.util
import json
import os
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as Record
from unittest.mock import AsyncMock, MagicMock, Mock, patch

from engineering import agent
from engineering.providers import Model, ModelResult, select_model


class PythonBenchmarkTests(unittest.TestCase):
    def test_missing_regression_rejected_before_docker(self):
        from tests.benchmarks import benchmark_python

        with patch.object(benchmark_python, "fixture") as fixture:
            with self.assertRaisesRegex(ValueError, "regression"):
                benchmark_python.verify(b"diff --git a/pagination.py b/pagination.py\n"
                                        b"--- a/pagination.py\n+++ b/pagination.py\n"
                                        b"@@ -1 +1 @@\n-old\n+new\n", {})
            fixture.assert_not_called()

    @unittest.skipUnless(os.getenv("DAVID_DOCKER_TEST") == "1", "requires local Docker")
    def test_replay_rejects_fix_specific_to_example(self):
        from tests.benchmarks import benchmark_python
        from engineering.tools import AgentTools

        with benchmark_python.fixture() as session:
            tools = AgentTools(session)
            source = tools.read_file("pagination.py")
            tools.edit_file("pagination.py", source.replace(
                "return total // page_size + 1",
                "return 2 if total == 20 else total // page_size + 1"))
            tools.edit_file("test_regression.py", "from pagination import page_count\n"
                            "def test_full():\n    assert page_count(20, 10) == 2\n")
            diff = tools.get_diff().encode()
        evidence = {}
        with self.assertRaisesRegex(RuntimeError, "boundary_checks"):
            benchmark_python.verify(diff, evidence)
        self.assertIn("assert 3 == 2", evidence["stages"][0]["before"]["excerpt"])
        self.assertEqual(evidence["stages"][-1]["after"]["returncode"], 1)


class AgentTests(unittest.IsolatedAsyncioTestCase):
    def test_agy_settings(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "settings.toml"
            path.write_text('[engineering]\nprovider="agy"\nmodel="family"\neffort="low"')
            args = Record(provider=None, model=None, effort=None)
            self.assertEqual(agent.settings(args, path), ("agy", "family", "low"))
            args.effort = "high"
            self.assertEqual(agent.settings(args, path), ("agy", "family", "high"))
            args.effort = None
            args.model = "another-medium"
            self.assertEqual(agent.settings(args, path), ("agy", "another-medium", None))
            args.provider, args.model = "copilot", "auto"
            self.assertEqual(agent.settings(args, path), ("copilot", "auto", None))

    def test_explicit_selection(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "settings.toml"
            args = Record(provider=None, model=None, effort=None)
            self.assertEqual(agent.settings(args, path), ("copilot", "", None))
            path.write_text('[engineering]\nprovider="copilot"\nmodel="saved"', encoding="utf-8")
            self.assertEqual(agent.settings(args, path), ("copilot", "saved", None))
            args.model = "override"
            self.assertEqual(agent.settings(args, path), ("copilot", "override", None))
        for invalid in ("", "auto", "unknown", "Display name"):
            with self.assertRaises(ValueError):
                select_model([Model("exact-id", "Display name")], invalid)

    @patch("engineering.agent.runner.agent_session")
    async def test_inspection_and_invalid_choice_never_start_docker(self, session):
        provider = AsyncMock()
        provider.list_models.return_value = [Model("one", "First model")]
        args = Record(provider="copilot", model=None, list_models=True, check_model=False)
        with patch("builtins.print") as output:
            await agent.execute(provider, args, "")
            output.assert_called_once_with("one\tFirst model")
            args.list_models = False
            args.check_model = True
            await agent.execute(provider, args, "one")
            provider.check_model.assert_awaited_once_with("one")
        args.check_model = False
        with self.assertRaisesRegex(ValueError, "Unavailable"):
            await agent.execute(provider, args, "unknown")
        session.assert_not_called()
        provider.run.assert_not_awaited()

    @patch("engineering.agent.runner.agent_session")
    async def test_patch_saved_before_exit_even_on_model_error(self, session):
        args = Record(provider="copilot", model="two", task="fix", list_models=False, check_model=False,
                      repo="a/b", commit="a"*40, runtime="php", postgres=True, deps="composer")
        provider = AsyncMock()
        provider.list_models.return_value = [Model("one", "A"), Model("two", "B")]
        tools = session.return_value.__enter__.return_value
        tools.call.return_value = "patch\n"
        for failed in (False, True):
            with tempfile.TemporaryDirectory() as directory, patch("builtins.print"):
                root = Path(directory)
                session.return_value.__exit__.side_effect = lambda *_: self.assertTrue(
                    next(root.glob("*/changes.patch")).is_file())
                if failed:
                    provider.run.side_effect = RuntimeError("model error")
                    with self.assertRaisesRegex(RuntimeError, "model error"):
                        await agent.execute(provider, args, "two", root)
                else:
                    provider.run.return_value = ModelResult("done", 3, 100, 10)
                    await agent.execute(provider, args, "two", root)
                provider.run.assert_awaited_with("two", "fix", tools.call)
                tools.call.assert_called_with("get_diff", {})
                report = json.loads(next(root.glob("*/result.json")).read_text())
                self.assertEqual(report["status"], "incomplete" if failed else "unverified_patch")
                self.assertEqual(report["model"], "two")
                self.assertEqual(next(root.glob("*/changes.patch")).read_bytes(), b"patch\n")


@unittest.skipUnless(importlib.util.find_spec("pydantic"), "requires engineering/requirements.txt")
class AntigravityTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        from engineering.providers import agy
        self.agy = agy
        self.catalog = "family-low\tExample (Low)\nfamily-xhigh\tExample (XHigh)\nother\tOther\n"

    def test_model_effort_selection(self):
        models = self.agy.parse_models(self.catalog)
        self.assertEqual(select_model(models, "family", "xhigh"), "family-xhigh")
        self.assertEqual(select_model(models, "family-low"), "family-low")
        self.assertEqual(select_model(models, "other"), "other")
        for name, effort in (("family", None), ("family", "max"), ("family-low", "xhigh"),
                             ("other", "low"), ("auto", "low")):
            with self.assertRaises(ValueError):
                select_model(models, name, effort)
        with self.assertRaisesRegex(RuntimeError, "No models"):
            self.agy.parse_models("loading...")

    @patch("engineering.agent.runner.agent_session")
    async def test_effort_override_before_docker(self, session):
        provider = AsyncMock()
        provider.list_models.return_value = self.agy.parse_models(self.catalog)
        args = Record(provider="agy", model=None, effort="xhigh", list_models=False, check_model=True)
        with patch("builtins.print"):
            await agent.execute(provider, args, "family-low", effort="xhigh")
        provider.check_model.assert_awaited_once_with("family-xhigh")
        args.check_model = False
        with self.assertRaisesRegex(ValueError, "Unsupported"):
            await agent.execute(provider, args, "family", effort="max")
        session.assert_not_called()

    def process(self, events):
        stream = asyncio.StreamReader()
        for event in events:
            stream.feed_data(json.dumps(event).encode() + b"\n")
        stream.feed_eof()
        return Record(stdout=stream, stdin=Record(write=Mock(), drain=AsyncMock(), close=Mock()),
                      communicate=AsyncMock())

    async def test_checked_startup_before_any_prompt(self):
        with tempfile.TemporaryDirectory() as directory:
            provider = self.agy.Antigravity("agy", Path(directory))
            provider.query = AsyncMock(side_effect=[self.catalog, self.agy.AGENT, self.agy.AGENT])
            await provider.list_models()
            init = dict(agent=self.agy.AGENT, model="family-low", permission_mode="request-review",
                        cwd=directory, json_schema=self.agy.SCHEMA)
            with patch("asyncio.create_subprocess_exec") as spawn:
                process = self.process([dict(event="init", init=init)])
                spawn.return_value = process
                await provider.check_model("family-low")
                args = spawn.call_args.args
                self.assertEqual(args[args.index("--effort")+1], "low")
                self.assertEqual(args[args.index("--model")+1], "family-low")
                self.assertIn("--disable-slash-commands", args)
                settings = json.loads(args[args.index("--settings")+1])
                self.assertIn("command(*)", settings["permissions"]["deny"])
                self.assertIn("tools: [finish]", self.agy.PROFILE)
                for tool, expected in (("finish", "allow"), ("run_command", "deny"),
                                       ("manage_task", "deny"), (None, "deny")):
                    result = subprocess.check_output(
                        [sys.executable, "-I", "-B", ".agents/deny.py"], cwd=directory,
                        input=json.dumps({"toolCall": {"name": tool}}).encode())
                    self.assertEqual(json.loads(result)["decision"], expected)
                process.stdin.write.assert_not_called()
                process.stdin.close.assert_called_once()
                init["model"] = "other"
                spawn.return_value = self.process([dict(event="init", init=init)])
                with self.assertRaisesRegex(RuntimeError, "session settings"):
                    await provider.run("family-low", "task", Mock())
                spawn.return_value.stdin.write.assert_not_called()

    def result(self, data, inputs=200, outputs=40):
        return {"event": "result", "result": {
            "status": "SUCCESS", "usage": {"input_tokens": inputs, "output_tokens": outputs},
            **data,
        }}

    async def test_conversation_and_cumulative_usage(self):
        edit = json.dumps(dict(operation="edit_file", path="a", content="b", expected="c"))
        process = self.process([
            {"event": "step_update", "step_update": {"step_type": "user_input"}},
            {"event": "step_update", "step_update": {"step_type": "tool", "tool_name": "finish"}},
            self.result({"structured_output": None, "response": (edit+"\n") * 4}),
            self.result({"structured_output": {"operation": "finish", "summary": "done"}}, 420, 85),
        ])
        call = Mock(return_value={"bytes": 1})
        result = await self.agy.conversation(process, "family-low", "test task", call)
        call.assert_called_once_with("edit_file", dict(path="a", content="b", expected="c"))
        self.assertEqual(result, ModelResult("done", 1, 420, 85, ("family-low",)))
        second = json.loads(process.stdin.write.call_args.args[0])
        self.assertIn("untrusted_result", second["message"]["content"])

    async def test_reject_invalid_output_and_native_tools(self):
        for event in [
            {"event": "step_update", "step_update": {"step_type": "tool"}},
            {"event": "step_update", "step_update": {"step_type": "tool", "tool_name": "run_command"}},
            self.result({"response": '{"operation":"get_diff"}\n{"operation":"list_files"}'}),
            self.result({"structured_output": {"operation": "get_diff"}}, 150_000),
            self.result({"structured_output": {"operation": "shell"}}),
            self.result({"response": "not json"}),
            {"event": "result", "result": {"status": "ERROR"}},
        ]:
            call = Mock()
            with self.subTest(event=event), self.assertRaises((RuntimeError, ValueError)):
                await self.agy.conversation(self.process([event]), "family-low", "task", call)
            call.assert_not_called()

    @unittest.skipUnless(os.getenv("DAVID_DOCKER_TEST") == "1", "requires local Docker")
    async def test_simulated_stream_with_real_sandbox(self):
        from engineering.sandbox import sandbox
        from engineering.tools import AgentTools

        operations = [
            dict(operation="list_files"),
            dict(operation="edit_file", path="test.py", content="print(42)\n"),
            dict(operation="read_file", path="test.py"),
            dict(operation="run_command", argv=["python", "test.py"]),
            dict(operation="get_diff"),
            dict(operation="finish", summary="done"),
        ]
        process = self.process([self.result({"structured_output": op}) for op in operations])
        with tempfile.TemporaryFile() as source:
            with tarfile.open(fileobj=source, mode="w"):
                pass
            source.seek(0)
            with sandbox("python", source) as session:
                run = await self.agy.conversation(process, "family-low", "test", AgentTools(session).call)
        self.assertEqual(run.tool_calls, 5)
        replies = [json.loads(json.loads(item.args[0])["message"]["content"])
                   for item in process.stdin.write.call_args_list[1:]]
        self.assertTrue(all(reply["success"] for reply in replies))
        self.assertEqual(json.loads(replies[3]["untrusted_result"])["output"].strip(), "42")
        self.assertIn("+print(42)", replies[4]["untrusted_result"])


@unittest.skipUnless(importlib.util.find_spec("copilot"), "requires engineering/requirements.txt")
class CopilotTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        from engineering.providers import copilot
        self.sdk = copilot
        self.client = AsyncMock()
        self.provider = copilot.Copilot(self.client)
        self.session = MagicMock()
        self.client.create_session.return_value.__aenter__.return_value = self.session
        self.session.rpc.model.get_current = AsyncMock(return_value=Record(model_id="chosen"))
        self.tools = [Record(name=n) for n in ("read_file", "edit_file", "list_files",
                                              "run_command", "get_diff")]
        self.session.rpc.tools.get_current_metadata = AsyncMock(return_value=Record(tools=self.tools))
        self.session.send_and_wait = AsyncMock(return_value=Record(data=Record(content="done")))

    async def test_catalog(self):
        self.client.get_auth_status.return_value = Record(isAuthenticated=False)
        with self.assertRaisesRegex(RuntimeError, "copilot login"):
            await self.provider.list_models()
        self.client.get_auth_status.return_value = Record(isAuthenticated=True)
        catalog = self.client.rpc.models.list
        catalog.return_value = Record(auto=None, models=[
            Record(id="chosen", name="A", policy=None),
            Record(id="disabled", name="B", policy=Record(state=self.sdk.ModelPolicyState.DISABLED))])
        self.assertEqual(await self.provider.list_models(), [Model("chosen", "A")])
        catalog.return_value = Record(auto=None, models=[])
        with self.assertRaisesRegex(RuntimeError, "No selectable"):
            await self.provider.list_models()
        catalog.return_value = Record(auto=object(), models=[])
        choices = await self.provider.list_models()
        self.assertEqual(select_model(choices, "auto"), "auto")
        with self.assertRaisesRegex(ValueError, "only --model auto"):
            select_model(choices, "chosen")

    async def test_reject_unexpected_runtime_before_prompt(self):
        self.session.rpc.model.get_current.return_value.model_id = "fallback"
        with self.assertRaisesRegex(RuntimeError, "requested model"):
            await self.provider.run("chosen", "task", Mock())
        self.session.rpc.model.get_current.return_value.model_id = "chosen"
        self.tools.append(Record(name="shell"))
        with self.assertRaisesRegex(RuntimeError, "five tools"):
            await self.provider.run("chosen", "task", Mock())
        self.session.send_and_wait.assert_not_called()

    async def test_session_and_dispatch(self):
        call = Mock(return_value={"returncode": 0})

        async def send(task, timeout):
            options = self.client.create_session.call_args.kwargs
            self.assertEqual(options["model"], "chosen")
            self.assertFalse(options["enable_host_git_operations"])
            self.assertEqual(options["on_permission_request"](None, None).kind, "reject")
            self.assertCountEqual(options["available_tools"], ["custom:"+t.name for t in self.tools])
            tools = {tool.name: tool for tool in options["tools"]}
            self.assertCountEqual(tools, [t.name for t in self.tools])
            invalid = tools["run_command"].handler(Record(arguments={"argv": "ls"}))
            self.assertEqual(invalid.result_type, "failure")
            invalid = tools["get_diff"].handler(Record(arguments={"path": "host"}))
            self.assertEqual(invalid.result_type, "failure")
            call.assert_not_called()
            tools["edit_file"].handler(Record(arguments=dict(path="x", content="b", expected="a")))
            call.assert_called_once_with("edit_file", dict(path="x", content="b", expected="a"))
            options["on_event"](Record(type=self.sdk.SessionEventType.ASSISTANT_USAGE,
                                       data=Record(input_tokens=200, output_tokens=5, model="chosen")))
            return Record(data=Record(content="done"))

        self.session.send_and_wait.side_effect = send
        result = await self.provider.run("chosen", "task", call)
        self.assertEqual(result, ModelResult("done", 3, 200, 5, ("chosen",)))

    async def test_limits_stop_dispatch(self):
        call = Mock(return_value="x")
        turn = self.sdk.Turn(call)
        tool = turn.tool("get_diff")
        for _ in range(36):
            tool.handler(Record(arguments={}))
        self.assertEqual(call.call_count, 35)
        self.assertTrue(turn.stopped.is_set())

    async def test_token_budget_aborts_session(self):
        async def send(task, timeout):
            notify = self.client.create_session.call_args.kwargs["on_event"]
            notify(Record(type=self.sdk.SessionEventType.ASSISTANT_USAGE,
                          data=Record(input_tokens=150_000, output_tokens=10, model="chosen")))
            await asyncio.Event().wait()

        self.session.abort = AsyncMock()
        self.session.send_and_wait.side_effect = send
        with self.assertRaisesRegex(RuntimeError, "budget exhausted"):
            await self.provider.run("chosen", "task", Mock())
        self.session.abort.assert_awaited_once()

    @unittest.skipUnless(os.getenv("DAVID_DOCKER_TEST") == "1", "requires local Docker")
    def test_sdk_callbacks_on_real_sandbox(self):
        from copilot import ToolInvocation
        from engineering.sandbox import sandbox
        from engineering.tools import AgentTools

        with tempfile.TemporaryFile() as source:
            with tarfile.open(fileobj=source, mode="w"):
                pass
            source.seek(0)
            with sandbox("python", source) as session:
                turn = self.sdk.Turn(AgentTools(session).call)

                def invoke(name, **arguments):
                    result = turn.tool(name).handler(ToolInvocation(tool_name=name, arguments=arguments))
                    self.assertEqual(result.result_type, "success")
                    return result.text_result_for_llm

                invoke("edit_file", path="hello.py", content="print(42)\n")
                self.assertIn("hello.py", json.loads(invoke("list_files"))["files"])
                self.assertEqual(invoke("read_file", path="hello.py"), "print(42)\n")
                output = json.loads(invoke("run_command", argv=["python", "hello.py"]))
                self.assertEqual(output["returncode"], 0)
                self.assertEqual(output["output"].strip(), "42")
                self.assertIn("+print(42)", invoke("get_diff"))
