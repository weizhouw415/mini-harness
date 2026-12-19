import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx

from harness.core.compaction import is_compact_command, run_compact_command, summarize_previous
from harness.core.context import build_messages
from harness.core.llm import ContextOverflowError, ModelError, OpenAICompatible, _exceeds_context, _provider_failure
from harness.api.server import create_app
from harness.config import Settings
from harness.storage.sqlite import RunStore
from tests.harness_support import tool_call, wait_for_run
from tests.test_capability_runs import RecordingWorker

OVERFLOW_MESSAGE = ("This model's maximum context length is 131072 tokens. However, your prompt contains at least "
                    "131073 input tokens, which exceeds this limit even without any output tokens. Please reduce "
                    "the length of the input prompt. (parameter=input_tokens, value=131073)")

SUMMARY = {"goal": "finish the task", "constraints": [], "completed": ["first step"],
           "pending": ["second step"], "paths": ["/workspace/result.txt"], "current_issue": ""}


class OverflowModel:
    """Fails with a context overflow while a large marker is present in the prompt."""

    def __init__(self, marker, first_command="printf done"):
        self.marker = marker
        self.first_command = first_command
        self.calls = []
        self.summaries = 0

    async def complete(self, messages, tools):
        if not tools and messages[0]["content"].startswith("Summarize"):
            self.summaries += 1
            return {"content": json.dumps(SUMMARY)}
        self.calls.append(messages)
        if self.marker in json.dumps(messages, ensure_ascii=False):
            raise ContextOverflowError(f"Model service returned HTTP 400. {OVERFLOW_MESSAGE}")
        if any(message["role"] == "tool" for message in messages):
            return {"content": "done"}
        return tool_call("call", "bash", {"command": self.first_command})


class LargeOutputWorker(RecordingWorker):
    def __init__(self, output):
        super().__init__()
        self.output = output

    async def bash(self, worker_id, run_id, call_id, command, timeout, *, cli_capabilities=None):
        return {"exit_code": 0, "stdout": self.output, "stderr": ""}


class ContextOverflowDetectionTest(unittest.IsolatedAsyncioTestCase):
    def test_recognizes_provider_context_overflow_reports(self):
        for error in (OVERFLOW_MESSAGE,
                      {"message": "Input length exceeds the context window of the model."},
                      {"code": "context_length_exceeded", "message": "too many tokens"},
                      {"message": "请求超出模型上下文长度限制"},
                      "prompt is too long: 200000 tokens > 131072 maximum"):
            self.assertTrue(_exceeds_context(error), error)
        for error in ("rate limit reached", {"message": "invalid api key"}, None,
                      {"message": "image input is not supported"}):
            self.assertFalse(_exceeds_context(error), error)

    def test_stream_errors_are_classified_as_context_overflow(self):
        error = _provider_failure("Model service reported a stream error.", {"code": "context_length_exceeded"})
        self.assertIsInstance(error, ContextOverflowError)

    async def test_http_400_context_overflow_raises_dedicated_error(self):
        model = OpenAICompatible(SimpleNamespace(values={
            "model": "fixture", "api_key": "test", "base_url": "https://model.test/v1",
        }))
        client = httpx.AsyncClient
        for message, expected in ((OVERFLOW_MESSAGE, ContextOverflowError), ("invalid request", ModelError)):
            with patch("harness.core.llm.httpx.AsyncClient", side_effect=lambda **kwargs: client(
                **kwargs, transport=httpx.MockTransport(
                    lambda _: httpx.Response(400, json={"error": {"message": message}})),
            )):
                with self.assertRaises(expected) as caught:
                    await model.complete([{"role": "user", "content": "hi"}], [])
                if expected is ModelError:
                    self.assertNotIsInstance(caught.exception, ContextOverflowError)


class CompactedMessagesTest(unittest.TestCase):
    def test_compacted_previous_runs_replace_raw_history(self):
        with tempfile.TemporaryDirectory() as directory:
            store = RunStore(Path(directory))
            run = store.create("current task", None, None)
            previous = [{"id": "prior", "task": "old task", "status": "completed", "error": None,
                         "output": "old answer", "events": [
                             {"seq": 1, "type": "tool_result", "data": {"call_id": "c", "result": {"stdout": "q" * 90_000}}},
                         ]}]
            compaction = {"reason": "budget", "previous": {"prior": SUMMARY}, "truncate": False}
            messages = build_messages(run, {}, [], previous, [], Path(directory), 100, compaction=compaction)
            text = json.dumps(messages, ensure_ascii=False)
            self.assertIn("Compacted record of an earlier run", text)
            self.assertIn("old task", text)
            self.assertIn("/workspace/result.txt", text)
            self.assertNotIn("q" * 90_000, text)
            full = build_messages(run, {}, [], previous, [], Path(directory), 100)
            self.assertIn("q" * 90_000, json.dumps(full, ensure_ascii=False))

    def test_truncation_stage_caps_large_tool_results(self):
        with tempfile.TemporaryDirectory() as directory:
            store = RunStore(Path(directory))
            run = store.create("task", None, None)
            call = {"call_id": "1", "provider_id": "1", "name": "bash", "arguments": "{}"}
            store.event(run["id"], "assistant", {"message": {"role": "assistant", "content": None}, "calls": [call]})
            store.event(run["id"], "tool_result", {"call_id": "1", "result": {"stdout": "z" * 100_000}})
            events = store.events(run["id"])
            compaction = {"reason": "context_overflow", "previous": {}, "truncate": True}
            messages = build_messages(run, {}, [], [], events, Path(directory), 100, compaction=compaction)
            text = json.dumps(messages, ensure_ascii=False)
            self.assertNotIn("z" * 100_000, text)
            self.assertIn("truncated during context compaction", text)
            self.assertLess(len(text), 20_000)


class PreviousSummaryTest(unittest.IsolatedAsyncioTestCase):
    async def test_summaries_are_durable_and_reused(self):
        class Model:
            calls = 0

            async def complete(self, messages, tools):
                self.calls += 1
                return {"content": json.dumps(SUMMARY)}

        with tempfile.TemporaryDirectory() as directory:
            store = RunStore(Path(directory))
            prior = store.create("old task", None, None)
            store.event(prior["id"], "tool_result", {"call_id": "c", "result": {"stdout": "done"}})
            store.transition(prior["id"], {"queued"}, "completed", output="old answer")
            current = store.create("new task", prior["session_id"], None)
            model = Model()
            previous = store.previous(prior["session_id"], current["id"])
            first = await summarize_previous(previous, model, store)
            second = await summarize_previous(store.previous(prior["session_id"], current["id"]), model, store)
            self.assertEqual(first, {prior["id"]: SUMMARY})
            self.assertEqual(second, first)
            self.assertEqual(model.calls, 1)

    async def test_model_failure_falls_back_to_extractive_summary(self):
        class Model:
            async def complete(self, messages, tools):
                raise RuntimeError("model unavailable")

        with tempfile.TemporaryDirectory() as directory:
            store = RunStore(Path(directory))
            prior = store.create("old task", None, None)
            store.event(prior["id"], "tool_result",
                        {"call_id": "c", "result": {"stdout": "see /workspace/result.txt"}})
            store.transition(prior["id"], {"queued"}, "completed", output="old answer")
            current = store.create("new task", prior["session_id"], None)
            summaries = await summarize_previous(store.previous(prior["session_id"], current["id"]), Model(), store)
            summary = summaries[prior["id"]]
            self.assertEqual(summary["goal"], "old task")
            self.assertEqual(summary["completed"], ["old answer"])
            self.assertIn("/workspace/result.txt", summary["paths"])


class CompactCommandTest(unittest.TestCase):
    def test_command_matching_is_standalone_and_literal(self):
        for command in ("harness compact", " harness compact ", "harness compact --help", "'harness' 'compact'"):
            self.assertTrue(is_compact_command(command), command)
        for command in ("harness compact && rm -rf /", "harness compact extra", "echo harness compact",
                        "harness memory search x"):
            self.assertFalse(is_compact_command(command), command)

    def test_command_schedules_compaction_once(self):
        with tempfile.TemporaryDirectory() as directory:
            store = RunStore(Path(directory))
            run = store.create("task", None, None)
            first = run_compact_command("harness compact", run, store)
            second = run_compact_command("harness compact", run, store)
            self.assertEqual(first["exit_code"], 0)
            self.assertIn("scheduled", first["stdout"])
            self.assertIn("already_scheduled", second["stdout"])
            requests = [event for event in store.events(run["id"]) if event["type"] == "compaction_requested"]
            self.assertEqual(len(requests), 1)
            self.assertEqual(requests[0]["data"], {"source": "agent"})


class CompactionRunTest(unittest.IsolatedAsyncioTestCase):
    async def _run(self, worker, model, task="Test", session_id=None):
        with tempfile.TemporaryDirectory() as directory:
            app = create_app(Settings(data_dir=Path(directory), api_token="token"),
                             worker_manager=worker, llm=model)
            async with app.router.lifespan_context(app), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1",
                headers={"Authorization": "Bearer token"},
            ) as client:
                run = (await client.post("/v1/runs", json={
                    "task": task, "session_id": session_id, "approval_mode": "allow",
                })).json()
                completed = await wait_for_run(client, run["id"], "completed")
                events = (await client.get(f"/v1/runs/{run['id']}/events")).json()
                return completed, events

    async def test_context_overflow_triggers_compaction_then_truncation(self):
        marker = "x" * 80_000
        model = OverflowModel(marker)
        completed, events = await self._run(LargeOutputWorker(marker), model)
        self.assertEqual(completed["status"], "completed")
        compactions = [event["data"] for event in events if event["type"] == "context_compaction"]
        self.assertEqual([item["reason"] for item in compactions], ["context_overflow", "context_overflow"])
        self.assertEqual([item["truncate"] for item in compactions], [False, True])
        self.assertNotIn(marker, json.dumps(model.calls[-1], ensure_ascii=False))
        self.assertGreater(len(model.calls), 2)

    async def test_large_session_history_is_compacted_before_the_first_call(self):
        marker = "y" * 60_000

        class SessionModel:
            def __init__(self):
                self.calls = []
                self.summaries = 0
                self.first_run = True

            async def complete(self, messages, tools):
                if not tools and messages[0]["content"].startswith("Summarize"):
                    self.summaries += 1
                    return {"content": json.dumps(SUMMARY)}
                self.calls.append(messages)
                if any(message["role"] == "tool" for message in messages):
                    return {"content": marker if self.first_run else "done"}
                return tool_call("call", "bash", {"command": "printf done"})

        model = SessionModel()
        with tempfile.TemporaryDirectory() as directory:
            app = create_app(Settings(data_dir=Path(directory), api_token="token"),
                             worker_manager=RecordingWorker(), llm=model)
            async with app.router.lifespan_context(app), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1",
                headers={"Authorization": "Bearer token"},
            ) as client:
                first = (await client.post("/v1/runs", json={"task": "First", "approval_mode": "allow"})).json()
                await wait_for_run(client, first["id"], "completed")
                model.first_run = False
                second = (await client.post("/v1/runs", json={
                    "task": "Second", "session_id": first["session_id"], "approval_mode": "allow",
                })).json()
                completed = await wait_for_run(client, second["id"], "completed")
                events = (await client.get(f"/v1/runs/{second['id']}/events")).json()
        self.assertEqual(completed["status"], "completed")
        compactions = [event["data"] for event in events if event["type"] == "context_compaction"]
        self.assertEqual([item["reason"] for item in compactions], ["budget"])
        self.assertEqual(model.summaries, 1)
        text = json.dumps(model.calls[2], ensure_ascii=False)
        self.assertIn("Compacted record of an earlier run", text)
        self.assertNotIn(marker, text)

    async def test_harness_compact_command_is_intercepted_and_applied(self):
        model = OverflowModel("never-present", first_command="harness compact")
        worker = RecordingWorker()
        completed, events = await self._run(worker, model)
        self.assertEqual(completed["status"], "completed")
        self.assertEqual(worker.calls, [])
        self.assertTrue(any(event["type"] == "compaction_requested" and event["data"] == {"source": "agent"}
                            for event in events))
        compactions = [event["data"] for event in events if event["type"] == "context_compaction"]
        self.assertEqual([item["reason"] for item in compactions], ["requested"])
        results = [event["data"]["result"] for event in events if event["type"] == "tool_result"]
        self.assertIn("scheduled", results[0]["stdout"])

    async def test_compact_endpoint_rejects_terminal_runs_and_schedules_active_ones(self):
        with tempfile.TemporaryDirectory() as directory:
            app = create_app(Settings(data_dir=Path(directory), api_token="token"),
                             worker_manager=RecordingWorker(), llm=OverflowModel("never-present"))
            async with app.router.lifespan_context(app), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1",
                headers={"Authorization": "Bearer token"},
            ) as client:
                run = (await client.post("/v1/runs", json={"task": "Test", "approval_mode": "allow"})).json()
                await wait_for_run(client, run["id"], "completed")
                rejected = await client.post(f"/v1/runs/{run['id']}/compact")
                self.assertEqual(rejected.status_code, 409)
                manual = (await client.post("/v1/runs", json={"task": "Approve", "approval_mode": "manual"})).json()
                await wait_for_run(client, manual["id"], "awaiting_approval")
                accepted = await client.post(f"/v1/runs/{manual['id']}/compact")
                self.assertEqual(accepted.status_code, 202)
                events = (await client.get(f"/v1/runs/{manual['id']}/events")).json()
                self.assertTrue(any(event["type"] == "compaction_requested" and event["data"] == {"source": "api"}
                                    for event in events))
                await client.post(f"/v1/runs/{manual['id']}/cancel")


if __name__ == "__main__":
    unittest.main()
