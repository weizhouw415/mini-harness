import io
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from PIL import Image

from harness.api.server import create_app
from harness.config import Settings
from harness.core.context import VISUAL_TOOL_ERROR, build_messages
from harness.core.llm import (
    ModelError, OpenAICompatible, TransientModelError, UnsupportedImageInput, _rejects_image_input,
)
from harness.execution.router import WorkerDisconnected
from tests.harness_support import tool_call, wait_for_run
from tests.test_capability_runs import RecordingWorker


def image_bytes():
    output = io.BytesIO()
    Image.new("RGB", (5, 5), "blue").save(output, "PNG")
    return output.getvalue()


def has_images(messages):
    return any(isinstance(message.get("content"), list) and any(
        block.get("type") == "image_url" for block in message["content"]
    ) for message in messages)


def reply(message):
    return httpx.Response(200, json={"choices": [{"message": message}]})


class PreviewWorker(RecordingWorker):
    def __init__(self):
        super().__init__()
        self.commands = []
        self.staged = []

    async def bash(self, worker_id, run_id, call_id, command, timeout, *, cli_capabilities=None):
        self.commands.append(command)
        if command.startswith("harness view"):
            return {"exit_code": 0, "stdout": "file created", "stderr": "", "content": [
                {"type": "text", "text": "preview metadata"},
                {"type": "image", "name": command.split()[-1], "mime_type": "image/png", "data": image_bytes()},
            ]}
        return {"exit_code": 0, "stdout": "other command completed", "stderr": ""}

    async def stage_artifact(self, worker_id, run_id, path, data):
        self.staged.append((path, data))


class VisualCompatibilityTest(unittest.IsolatedAsyncioTestCase):
    def test_error_recognition_requires_an_explicit_unsupported_capability(self):
        cases = {
            "minicpm5 is not a multimodal model": True,
            "This model is a text-only model": True,
            "The model does not support image inputs": True,
            "Image inputs are not supported": True,
            "The model does not support multi-modal input": True,
            "The model only supports text input": True,
            "Only text inputs are supported": True,
            "该模型不支持多模态输入": True,
            "The model does not support image format PNG": False,
            "The model does not support image input format PNG": False,
            "Image format is not supported": False,
            "Image input exceeds the size limit": False,
            "该模型不支持图像格式": False,
            "该模型不支持图片输入格式": False,
        }
        for message, expected in cases.items():
            with self.subTest(message=message):
                self.assertEqual(_rejects_image_input({"message": message}), expected)

    async def test_provider_error_requires_an_image_and_client_error_status(self):
        model = OpenAICompatible(SimpleNamespace(values={
            "model": "fixture", "api_key": "", "base_url": "https://model.test/v1",
        }))
        image = {"role": "user", "content": [{"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}}]}
        text = {"role": "user", "content": "hello"}
        message = "fixture is not a multimodal model"
        cases = [
            (400, image, message, UnsupportedImageInput),
            (422, image, message, UnsupportedImageInput),
            (400, text, message, ModelError),
            (429, image, message, TransientModelError),
            (400, image, "Image format is not supported", ModelError),
        ]
        original_client = httpx.AsyncClient
        for status, request, error, expected in cases:
            with self.subTest(status=status, request=request, error=error):
                transport = httpx.MockTransport(lambda _: httpx.Response(status, json={"error": {"message": error}}))
                with patch("harness.core.llm.httpx.AsyncClient", side_effect=lambda **kwargs: original_client(
                    **kwargs, transport=transport,
                )):
                    with self.assertRaises(expected) as raised:
                        await model.stream_complete([request], [])
                self.assertIs(type(raised.exception), expected)

    async def test_provider_error_in_successful_json_or_stream_is_recognized(self):
        model = OpenAICompatible(SimpleNamespace(values={
            "model": "fixture", "api_key": "", "base_url": "https://model.test/v1",
        }))
        image = {"role": "user", "content": [{"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}}]}
        error = {"error": {"message": "fixture is not a multimodal model"}}
        original_client = httpx.AsyncClient
        responses = [
            httpx.Response(200, json=error),
            httpx.Response(200, headers={"content-type": "text/event-stream"}, content=(
                'data: {"choices": [{"index": 0, "delta": {"content": "partial"}}]}\n\n'
                + "event: error\ndata: " + json.dumps(error) + "\n\n"
            )),
        ]
        for response in responses:
            with self.subTest(content_type=response.headers.get("content-type")):
                transport = httpx.MockTransport(lambda _: response)
                with patch("harness.core.llm.httpx.AsyncClient", side_effect=lambda **kwargs: original_client(
                    **kwargs, transport=transport,
                )):
                    with self.assertRaises(UnsupportedImageInput):
                        await model.stream_complete([image], [])

    async def test_provider_error_can_use_top_level_message_or_detail(self):
        model = OpenAICompatible(SimpleNamespace(values={
            "model": "fixture", "api_key": "", "base_url": "https://model.test/v1",
        }))
        image = {"role": "user", "content": [{"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}}]}
        original_client = httpx.AsyncClient
        for field in ("message", "detail"):
            transport = httpx.MockTransport(lambda _: httpx.Response(400, json={
                field: "fixture is not a multimodal model",
            }))
            with self.subTest(field=field), patch("harness.core.llm.httpx.AsyncClient", side_effect=lambda **kwargs: original_client(
                **kwargs, transport=transport,
            )):
                with self.assertRaisesRegex(UnsupportedImageInput, "fixture is not a multimodal model"):
                    await model.stream_complete([image], [])

    async def test_rejected_tool_image_returns_tool_error_and_run_continues(self):
        requests = []
        initial = tool_call("preview", "bash", {"command": "harness view first.png"})
        initial["tool_calls"].extend(tool_call("other", "bash", {"command": "printf done"})["tool_calls"])

        def provider(request):
            requests.append(json.loads(request.content))
            if len(requests) == 1:
                return reply(initial)
            if len(requests) == 2:
                return httpx.Response(400, json={"error": {"message": "fixture is not a multimodal model"}})
            if len(requests) == 3:
                return reply(tool_call("again", "bash", {"command": "harness view second.png"}))
            return reply({"role": "assistant", "content": "Continued with text."})

        worker = PreviewWorker()
        with tempfile.TemporaryDirectory() as directory:
            settings = Settings(data_dir=Path(directory), api_token="token", model="fixture",
                                llm_base_url="https://model.test/v1")
            app = create_app(settings, worker_manager=worker)
            original_client = httpx.AsyncClient
            async with app.router.lifespan_context(app), original_client(
                transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1",
                headers={"Authorization": "Bearer token"},
            ) as client:
                with patch("harness.core.llm.httpx.AsyncClient", side_effect=lambda **kwargs: original_client(
                    **kwargs, transport=httpx.MockTransport(provider),
                )):
                    run = (await client.post("/v1/runs", json={"task": "Test", "approval_mode": "allow"})).json()
                    finished = await wait_for_run(client, run["id"])
                events = app.state.store.events(run["id"], include_deltas=False)

        self.assertEqual(finished["status"], "completed", finished)
        self.assertEqual(worker.commands, ["harness view first.png", "printf done", "harness view second.png"])
        self.assertEqual(len(requests), 4)
        self.assertFalse(has_images(requests[0]["messages"]))
        self.assertTrue(has_images(requests[1]["messages"]))
        self.assertTrue(all(not has_images(request["messages"]) for request in requests[2:]))
        fallback = {m["tool_call_id"]: json.loads(m["content"]) for m in requests[2]["messages"] if m["role"] == "tool"}
        self.assertEqual(fallback["preview"]["error"], VISUAL_TOOL_ERROR)
        self.assertEqual(fallback["preview"]["exit_code"], 0)
        self.assertEqual(fallback["preview"]["stdout"], "file created")
        self.assertNotIn("error", fallback["other"])
        self.assertIn("cannot receive images", requests[2]["messages"][0]["content"])
        self.assertNotIn("checking rendered appearance", str(requests[2]["tools"]))
        followup = {m["tool_call_id"]: json.loads(m["content"]) for m in requests[3]["messages"] if m["role"] == "tool"}
        self.assertEqual(followup["again"]["error"], VISUAL_TOOL_ERROR)
        self.assertEqual(len([event for event in events if event["type"] == "model_compatibility"]), 1)
        self.assertEqual(len([event for event in events if event["type"] == "tool_result"]), 3)
        self.assertEqual(len([file for file in finished["files"] if file["source"] == "preview"]), 2)

    async def test_rejected_attachment_preserves_file_and_continues_without_images(self):
        requests = []

        def provider(request):
            requests.append(json.loads(request.content))
            if len(requests) == 1:
                return httpx.Response(400, json={"error": {"message": "fixture is not a multimodal model"}})
            return reply({"role": "assistant", "content": "Cannot visually inspect it."})

        worker = PreviewWorker()
        with tempfile.TemporaryDirectory() as directory:
            settings = Settings(data_dir=Path(directory), api_token="token", model="fixture",
                                llm_base_url="https://model.test/v1")
            app = create_app(settings, worker_manager=worker)
            original_client = httpx.AsyncClient
            async with app.router.lifespan_context(app), original_client(
                transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1",
                headers={"Authorization": "Bearer token"},
            ) as client:
                upload = (await client.post("/v1/uploads", content=image_bytes(), headers={
                    "Content-Type": "application/octet-stream", "X-File-Name": "input.png",
                })).raise_for_status().json()
                with patch("harness.core.llm.httpx.AsyncClient", side_effect=lambda **kwargs: original_client(
                    **kwargs, transport=httpx.MockTransport(provider),
                )):
                    run = (await client.post("/v1/runs", json={
                        "task": "Inspect the attachment", "upload_ids": [upload["id"]], "approval_mode": "allow",
                    })).json()
                    finished = await wait_for_run(client, run["id"])
                events = app.state.store.events(run["id"], include_deltas=False)

        self.assertEqual(finished["status"], "completed", finished)
        self.assertEqual(len(requests), 2)
        self.assertTrue(has_images(requests[0]["messages"]))
        self.assertFalse(has_images(requests[1]["messages"]))
        user = next(message["content"] for message in requests[1]["messages"]
                    if message["role"] == "user" and "Inspect the attachment" in message["content"])
        self.assertIn("Uploaded file:", user)
        self.assertIn("input.png", user)
        self.assertIn("do not claim to have viewed it", user)
        self.assertEqual(worker.staged[0][1], image_bytes())
        compatibility = [event["data"] for event in events if event["type"] == "model_compatibility"]
        self.assertEqual(compatibility, [{"image_input": "unsupported", "call_ids": []}])

    async def test_visual_fallback_survives_worker_disconnect_and_resume(self):
        class DisconnectingWorker(PreviewWorker):
            async def bash(self, worker_id, run_id, call_id, command, timeout, *, cli_capabilities=None):
                if command == "interrupted action":
                    self.commands.append(command)
                    raise WorkerDisconnected(worker_id)
                return await super().bash(worker_id, run_id, call_id, command, timeout,
                                          cli_capabilities=cli_capabilities)

        requests = []

        def provider(request):
            requests.append(json.loads(request.content))
            if len(requests) == 1:
                return reply(tool_call("preview", "bash", {"command": "harness view first.png"}))
            if len(requests) == 2:
                return httpx.Response(400, json={"error": {"message": "fixture is not a multimodal model"}})
            if len(requests) == 3:
                return reply(tool_call("interrupted", "bash", {"command": "interrupted action"}))
            if len(requests) == 4:
                return reply(tool_call("later", "bash", {"command": "harness view second.png"}))
            return reply({"role": "assistant", "content": "Continued after reconnecting."})

        worker = DisconnectingWorker()
        with tempfile.TemporaryDirectory() as directory:
            settings = Settings(data_dir=Path(directory), api_token="token", model="fixture",
                                llm_base_url="https://model.test/v1")
            app = create_app(settings, worker_manager=worker)
            original_client = httpx.AsyncClient
            async with app.router.lifespan_context(app), original_client(
                transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1",
                headers={"Authorization": "Bearer token"},
            ) as client:
                with patch("harness.core.llm.httpx.AsyncClient", side_effect=lambda **kwargs: original_client(
                    **kwargs, transport=httpx.MockTransport(provider),
                )):
                    run = (await client.post("/v1/runs", json={"task": "Test", "approval_mode": "allow"})).json()
                    paused = await wait_for_run(client, run["id"], "paused")
                    self.assertEqual(paused["status"], "paused", paused)
                    (await client.post(f"/v1/runs/{run['id']}/resume")).raise_for_status()
                    finished = await wait_for_run(client, run["id"])
                events = app.state.store.events(run["id"], include_deltas=False)

        self.assertEqual(finished["status"], "completed", finished)
        self.assertEqual(worker.commands, ["harness view first.png", "interrupted action", "harness view second.png"])
        self.assertEqual(len(requests), 5)
        self.assertTrue(has_images(requests[1]["messages"]))
        self.assertTrue(all(not has_images(request["messages"]) for request in requests[2:]))
        results = {m["tool_call_id"]: json.loads(m["content"]) for m in requests[-1]["messages"] if m["role"] == "tool"}
        self.assertTrue(results["interrupted"]["outcome_unknown"])
        self.assertEqual(results["later"]["error"], VISUAL_TOOL_ERROR)
        self.assertEqual(len([event for event in events if event["type"] == "model_compatibility"]), 1)

    def test_only_rejected_and_later_visual_results_receive_errors(self):
        def turn(identifier):
            return {"type": "assistant", "data": {
                "message": {"role": "assistant", "content": None},
                "calls": [{"call_id": identifier, "provider_id": identifier}],
            }}

        def result(identifier):
            return {"type": "tool_result", "data": {"call_id": identifier, "result": {
                "exit_code": 0, "content": [{"type": "image", "mime_type": "image/png"}],
            }}}

        events = [turn("old"), result("old"), turn("rejected"), result("rejected"),
                  {"type": "model_compatibility", "data": {"image_input": "unsupported", "call_ids": ["rejected"]}},
                  turn("later"), result("later")]
        messages = build_messages({"task": "test"}, {}, [], [], events, Path.cwd(), 1000)
        results = {message["tool_call_id"]: json.loads(message["content"])
                   for message in messages if message["role"] == "tool"}
        self.assertNotIn("error", results["old"])
        self.assertEqual(results["rejected"]["error"], VISUAL_TOOL_ERROR)
        self.assertEqual(results["later"]["error"], VISUAL_TOOL_ERROR)
        self.assertNotIn("error", events[3]["data"]["result"])
