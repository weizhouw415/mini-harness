import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from harness.config import Settings
from harness.core.agent import Agent
from harness.core.context import DEFAULT_BASH_TIMEOUT, build_tools
from harness.execution.protocol import MAX_BASH_TIMEOUT
from harness.execution.router import WorkerManager
from tests.test_model_retry import Store
from workers.cloud.worker import WorkerBackend
from workers.common.transport import _Runtime


class BashTimeoutTest(unittest.IsolatedAsyncioTestCase):
    def test_default_and_configured_limits_are_visible_to_the_model(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(Settings.from_env().max_tool_seconds, 3600)
        for configured, effective in ((3600, 3600), (300, 300), (7200, 3600)):
            with self.subTest(configured=configured):
                schema = build_tools(max_tool_seconds=configured)[0]["function"]["parameters"]["properties"]["timeout"]
                self.assertEqual(schema["default"], min(DEFAULT_BASH_TIMEOUT, effective))
                self.assertEqual(schema["maximum"], effective)

    async def test_actual_model_request_uses_configured_limit(self):
        seen = []

        async def complete(messages, tools):
            seen.append(tools)
            return {"content": "done"}

        await Agent(Settings(max_tool_seconds=60), Store(), None,
                    SimpleNamespace(complete=complete))._complete_turn("run", [])
        timeout = seen[0][0]["function"]["parameters"]["properties"]["timeout"]
        self.assertEqual((timeout["default"], timeout["maximum"]), (60, 60))

    async def test_requested_timeout_reaches_worker_and_its_transport_deadline(self):
        backend = SimpleNamespace(bash=AsyncMock(return_value={"exit_code": 0}))
        runtime = _Runtime(backend)
        runtime.active_run = {"run_id": "run-1", "workspace_id": "workspace-1"}

        async def forward(call_id, method, params, timeout):
            return await runtime.execute(call_id, method, params)

        worker = SimpleNamespace(request=AsyncMock(side_effect=forward))
        manager = WorkerManager("secret")
        manager._get_worker = Mock(return_value=worker)
        agent = Agent(Settings(), None, None, None)
        for seconds in (300, MAX_BASH_TIMEOUT):
            with self.subTest(seconds=seconds):
                call = {"name": "bash", "arguments": json.dumps({"command": "printf done", "timeout": seconds})}
                args = agent._arguments(call)
                result = await manager.bash("worker", "run-1", f"call-{seconds}", **args)
                self.assertEqual(result["exit_code"], 0)
                backend.bash.assert_awaited_with("run-1", "printf done", seconds)
                self.assertEqual(worker.request.await_args.args[2]["timeout"], seconds)
                self.assertEqual(worker.request.await_args.args[3], seconds + 15)

    async def test_both_sides_reject_values_above_the_worker_limit(self):
        agent = Agent(Settings(max_tool_seconds=7200), None, None, None)
        call = {"name": "bash", "arguments": json.dumps({"command": "pwd", "timeout": 3601})}
        with self.assertRaisesRegex(ValueError, "1–3600"):
            agent._arguments(call)
        runtime = _Runtime(SimpleNamespace(bash=AsyncMock()))
        runtime.active_run = {"run_id": "run-1", "workspace_id": "workspace-1"}
        with self.assertRaisesRegex(ValueError, "between 1 and 3600"):
            await runtime.execute("call-1", "bash.execute", {
                "run_id": "run-1", "command": "pwd", "timeout": 3601,
            })
        runtime.backend.bash.assert_not_awaited()

    @unittest.skipIf(os.name == "nt", "Uses the POSIX cloud Bash executable")
    async def test_worker_executes_a_command_with_a_long_timeout(self):
        with tempfile.TemporaryDirectory() as directory:
            runtime = _Runtime(WorkerBackend(Path(directory)))
            await runtime.execute("open", "run.open", {"run_id": "run-1", "workspace_id": "workspace-1"})
            try:
                result = await runtime.execute("call-1", "bash.execute", {
                    "run_id": "run-1", "command": "printf done", "timeout": 300,
                })
                self.assertEqual(result["exit_code"], 0)
                self.assertEqual(result["stdout"], "done")
                self.assertFalse(result["timed_out"])
            finally:
                await runtime.execute("close", "run.close", {"run_id": "run-1"})
