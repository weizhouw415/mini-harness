import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx

from harness.core.agent import Agent
from harness.core.llm import ModelError, OpenAICompatible, TransientModelError
from tests.test_model_retry import Store


def _event(delta=None, *, finish=None, usage=None):
    choices = [] if delta is None else [{"index": 0, "delta": delta, "finish_reason": finish}]
    return ("data: " + json.dumps({"choices": choices, "usage": usage}, ensure_ascii=False) + "\r\n\r\n").encode()


class _Frames(httpx.AsyncByteStream):
    def __init__(self, frames):
        self.frames = frames

    async def __aiter__(self):
        for frame in self.frames:
            if callable(frame):
                frame()
            else:
                yield frame


class ModelStreamingTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.model = OpenAICompatible(SimpleNamespace(values={
            "model": "fixture", "api_key": "test", "base_url": "https://model.test/v1",
        }))
        self.requests = []

    def _mock(self, response):
        def handle(request):
            self.requests.append(request)
            return response

        client = httpx.AsyncClient
        return patch("harness.core.llm.httpx.AsyncClient", side_effect=lambda **kwargs: client(
            **kwargs, transport=httpx.MockTransport(handle),
        ))

    async def test_turn_recovers_from_malformed_stream_and_http_429(self):
        malformed = {"index": 0, "id": "call_a", "type": "function", "function": "invalid"}
        stream = _event({"content": "discarded"}) + _event({"tool_calls": [malformed]})
        responses = iter([
            httpx.Response(200, headers={"content-type": "text/event-stream"}, content=stream),
            httpx.Response(429, json={"error": {"message": "rate limited"}}),
            httpx.Response(200, json={"choices": [{"message": {"content": "complete"}}]}),
        ])
        handler = httpx.MockTransport(lambda _: next(responses))
        client = httpx.AsyncClient
        store = Store()
        with patch("harness.core.llm.httpx.AsyncClient", side_effect=lambda **kwargs: client(
            **kwargs, transport=handler,
        )), patch("harness.core.agent.asyncio.sleep", new_callable=AsyncMock):
            await Agent(None, store, None, self.model)._complete_turn("run", [])
        self.assertEqual([item["data"]["attempt"] for item in store.items if item["type"] == "model_retry"], [1, 2])
        self.assertEqual(store.items[-1]["data"]["message"]["content"], "complete")
        self.assertEqual(store.items[-1]["data"]["calls"], [])

    async def test_noninteractive_completion_retries_transient_provider_failures(self):
        response = httpx.Response(503, json={"error": {"message": "temporary failure"}})
        with self._mock(response), patch("harness.core.llm.asyncio.sleep", new_callable=AsyncMock):
            with self.assertRaisesRegex(TransientModelError, "HTTP 503"):
                await self.model.complete([], [])
        self.assertEqual(len(self.requests), 3)

    async def test_compatibility_resend_shares_the_turn_retry_limit(self):
        message = "Function tools with reasoning_effort are not supported. Set reasoning_effort to 'none'."
        requests = []

        def handle(request):
            requests.append(json.loads(request.content))
            if len(requests) == 1:
                return httpx.Response(400, json={"error": {"message": message}})
            return httpx.Response(503, json={"error": {"message": "unavailable"}})

        client = httpx.AsyncClient
        with patch("harness.core.llm.httpx.AsyncClient", side_effect=lambda **kwargs: client(
            **kwargs, transport=httpx.MockTransport(handle),
        )), patch("harness.core.agent.asyncio.sleep", new_callable=AsyncMock):
            with self.assertRaisesRegex(TransientModelError, "HTTP 503"):
                await Agent(None, Store(), None, self.model)._complete_turn("run", [])
        self.assertEqual([request.get("reasoning_effort") for request in requests], [None, "none", "none"])

    async def test_emits_progress_before_more_network_data_and_assembles_interleaved_calls(self):
        updates = []
        reasoning = _event({"reasoning_content": "正在检查"})
        boundary = reasoning.index("正".encode()) + 1

        def calls(index, **kwargs):
            return {"tool_calls": [{"index": index, **kwargs}]}

        frames = _Frames([
            b"\xef\xbb\xbf: heartbeat\r\n\r\n", reasoning[:boundary], reasoning[boundary:],
            lambda: self.assertEqual(updates, [{"reasoning_content": "正在检查"}]),
            _event({"reasoning": "。", "content": "One "}),
            _event(calls(1, id="call_b", type="function", function={"name": "bash", "arguments": '{"command":'})),
            _event(calls(0, id="call_a", type="function", function={"name": "bash", "arguments": '{"command":'})),
            _event(calls(1, function={"arguments": '"ls"}'})),
            _event(calls(0, function={"arguments": '"pwd"}'})),
            _event({"content": "moment."}), _event({}, finish="tool_calls"),
            b'data: {"choices": [],\r\ndata: "usage": {"total_tokens": 42}}\r\n\r\n',
            b"data: [DONE]\r\n\r\n",
        ])
        response = httpx.Response(200, headers={"content-type": "text/event-stream; charset=utf-8"}, stream=frames)
        with self._mock(response):
            result = await self.model.stream_complete([{"role": "user", "content": "task"}], [], on_delta=updates.append)

        self.assertEqual(result["content"], "One moment.")
        self.assertEqual(result["reasoning_content"], "正在检查。")
        self.assertEqual(result["_usage"], {"total_tokens": 42})
        self.assertEqual([item["id"] for item in result["tool_calls"]], ["call_a", "call_b"])
        self.assertEqual([json.loads(item["function"]["arguments"]) for item in result["tool_calls"]], [
            {"command": "pwd"}, {"command": "ls"},
        ])
        self.assertEqual(updates[-2:], [{"reasoning_content": "。", "content": "One "}, {"content": "moment."}])
        [request] = self.requests
        self.assertIs(json.loads(request.content)["stream"], True)
        self.assertEqual(json.loads(request.content)["stream_options"], {"include_usage": True})
        self.assertEqual(request.extensions["timeout"]["read"], 900)

    async def test_wrapper_streams_once_when_provider_responds_with_ordinary_json(self):
        body = {"choices": [{"message": {"role": "assistant", "content": "answer", "reasoning": "plan"}}],
                "usage": {"total_tokens": 3}}
        with self._mock(httpx.Response(200, json=body)):
            result = await self.model.complete([], [])
        self.assertEqual(result["content"], "answer")
        self.assertEqual(result["reasoning_content"], "plan")
        self.assertEqual(result["_usage"], {"total_tokens": 3})
        [request] = self.requests
        self.assertIs(json.loads(request.content)["stream"], True)

    async def test_incomplete_or_limited_calls_never_become_a_completion(self):
        partial = _event({"tool_calls": [{"index": 0, "id": "call_a", "type": "function",
                                         "function": {"name": "bash", "arguments": '{"command":'}}]})
        for finish in (b"", b"data: [DONE]\n\n", _event({}, finish="length"), _event({}, finish="tool_calls")):
            with self.subTest(finish=finish):
                response = httpx.Response(200, headers={"content-type": "text/event-stream"}, content=partial + finish)
                with self._mock(response), self.assertRaises(ModelError):
                    await self.model.stream_complete([], [])

    async def test_limit_reports_last_partial_text_and_reasoning_before_error(self):
        updates = []
        delta = {"content": "unfinished", "reasoning_content": "partial plan"}
        response = httpx.Response(200, headers={"content-type": "text/event-stream"},
                                  content=_event(delta, finish="length"))
        with self._mock(response), self.assertRaisesRegex(ModelError, "output limit"):
            await self.model.stream_complete([], [], on_delta=updates.append)
        self.assertEqual(updates, [delta])

    async def test_full_finish_at_eof_and_provider_errors(self):
        headers = {"content-type": "text/event-stream"}
        with self._mock(httpx.Response(200, headers=headers, content=_event({"content": "done"}, finish="stop"))):
            self.assertEqual((await self.model.complete([], []))["content"], "done")
        provider_error = b'event: error\ndata: {"error": {"message": "fixture failed"}}\n\n'
        with self._mock(httpx.Response(200, headers=headers, content=provider_error)):
            with self.assertRaisesRegex(ModelError, "fixture failed"):
                await self.model.complete([], [])
        with self._mock(httpx.Response(400, json={"error": {"message": "unsupported model"}})):
            with self.assertRaisesRegex(ModelError, r"HTTP 400\. unsupported model"):
                await self.model.complete([], [])

    async def test_explicit_incompatible_reasoning_error_retries_once_with_none(self):
        error = ("Function tools with reasoning_effort are not supported for gpt-6.1-terra in "
                 "/v1/chat/completions. To use function tools, use /v1/responses or set reasoning_effort to 'none'.")
        client = httpx.AsyncClient

        def handle(request):
            self.requests.append(request)
            if len(self.requests) == 1:
                return httpx.Response(400, json={"error": {"message": error}})
            return httpx.Response(200, headers={"content-type": "text/event-stream"},
                                  content=_event({"content": "done"}, finish="stop"))

        with patch("harness.core.llm.httpx.AsyncClient", side_effect=lambda **kwargs: client(
            **kwargs, transport=httpx.MockTransport(handle),
        )):
            result = await self.model.complete([], [{"type": "function"}])
        first, retry = [json.loads(request.content) for request in self.requests]
        self.assertNotIn("reasoning_effort", first)
        self.assertEqual(retry, {**first, "reasoning_effort": "none"})
        self.assertEqual(result["content"], "done")
        self.assertEqual(result["_compatibility"], {"reasoning_effort": "none"})

    async def test_no_retry_without_specific_rejected_request_or_after_retry_fails(self):
        message = ("Function tools with reasoning_effort are not supported in /v1/chat/completions. "
                   "To use function tools, use /v1/responses or set reasoning_effort to 'none'.")
        cases = [
            (400, message, [], 1),
            (429, message, [{"type": "function"}], 1),
            (400, "Function tools with reasoning_effort are not supported.", [{"type": "function"}], 1),
            (400, message, [{"type": "function"}], 2),
        ]
        for status, error, tools, count in cases:
            with self.subTest(status=status, error=error, tools=tools):
                self.requests.clear()
                with self._mock(httpx.Response(status, json={"error": {"message": error}})):
                    with self.assertRaises(ModelError):
                        await self.model.stream_complete([], tools)
                self.assertEqual(len(self.requests), count)

    async def test_no_retry_for_stream_errors_even_if_message_mentions_reasoning_none(self):
        message = ("Function tools with reasoning_effort are not supported. "
                   "To use function tools, set reasoning_effort to 'none'.")
        error = ("event: error\ndata: " + json.dumps({"error": {"message": message}}) + "\n\n").encode()
        response = httpx.Response(200, headers={"content-type": "text/event-stream"}, content=error)
        with self._mock(response), self.assertRaisesRegex(ModelError, "stream error"):
            await self.model.complete([], [{"type": "function"}])
        self.assertEqual(len(self.requests), 1)
