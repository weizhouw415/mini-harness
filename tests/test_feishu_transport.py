import asyncio
import json
import tempfile
import unittest
from base64 import b64decode
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import patch

import httpx

from harness.channels import feishu_transport
from harness.channels.feishu_transport import FeishuCardUnavailable, FeishuReplyUnavailable, FeishuTransport, FeishuTransportError


class FeishuTransportTest(unittest.IsolatedAsyncioTestCase):
    async def test_send_user_uses_open_id_and_stable_uuid(self):
        requests = []

        def respond(request):
            requests.append(request)
            if request.url.path.endswith("/tenant_access_token/internal"):
                return httpx.Response(200, json={"code": 0, "tenant_access_token": "t_test", "expire": 7200})
            return httpx.Response(200, json={"code": 0, "data": {"message_id": "om_sent"}})

        client_class = httpx.AsyncClient
        with patch.object(feishu_transport.httpx, "AsyncClient", side_effect=lambda **kwargs: client_class(
                transport=httpx.MockTransport(respond), **kwargs)):
            transport = FeishuTransport("cli_test", "secret")
            self.assertEqual(await transport.send_user("ou_test", "定时结果", "stable"), "om_sent")
            await transport.send_user_resource("ou_test", "file-stable", "file_test")
            with self.assertRaises(FeishuTransportError):
                await transport.send_user("invalid", "结果", "stable")
        self.assertEqual(len(requests), 3)
        for request in requests[1:]:
            self.assertEqual(request.url.path, "/open-apis/im/v1/messages")
            self.assertEqual(request.url.params["receive_id_type"], "open_id")
            self.assertEqual(request.headers["Authorization"], "Bearer t_test")
        self.assertEqual(json.loads(requests[1].content), {
            "receive_id": "ou_test", "uuid": "stable", "msg_type": "text", "content": '{"text": "定时结果"}',
        })
        self.assertEqual(json.loads(requests[2].content)["msg_type"], "file")

    async def test_download_uses_message_resource_endpoint_and_enforces_limit(self):
        def respond(request):
            if request.url.path.endswith("/tenant_access_token/internal"):
                return httpx.Response(200, json={"code": 0, "tenant_access_token": "t_test", "expire": 7200})
            self.assertEqual(request.url.path, "/open-apis/im/v1/messages/om_source/resources/file_test")
            self.assertEqual(request.method, "GET")
            self.assertEqual(request.url.params["type"], "file")
            self.assertEqual(request.headers["Authorization"], "Bearer t_test")
            return httpx.Response(200, content=b"file", headers={
                "Content-Type": "text/plain", "Content-Disposition": "attachment; filename*=UTF-8''%E8%AF%B4%E6%98%8E.txt",
            })

        client = httpx.AsyncClient
        with patch.object(feishu_transport.httpx, "AsyncClient", side_effect=lambda **kwargs: client(
            transport=httpx.MockTransport(respond), **kwargs,
        )):
            transport = FeishuTransport("cli_test", "test-secret")
            self.assertEqual(await transport.download_resource("om_source", "file_test", "file", limit=4),
                             (b"file", "说明.txt", "text/plain"))
            with self.assertRaisesRegex(FeishuTransportError, "20 MiB"):
                await transport.download_resource("om_source", "file_test", "file", limit=3)

    async def test_presentation_is_uploaded_and_replied_as_a_file(self):
        requests = []

        def respond(request):
            requests.append(request)
            if request.url.path.endswith("/tenant_access_token/internal"):
                return httpx.Response(200, json={"code": 0, "tenant_access_token": "t_test", "expire": 7200})
            return httpx.Response(200, json={"code": 0, "data": {"file_key": "file_test"}})

        client_class = httpx.AsyncClient
        with tempfile.TemporaryDirectory() as directory, patch.object(
            feishu_transport.httpx, "AsyncClient", side_effect=lambda **kwargs: client_class(
                transport=httpx.MockTransport(respond), **kwargs
            ),
        ):
            path = Path(directory) / "stored-content"
            path.write_bytes(b"slide contents")
            transport = FeishuTransport("cli_test", "test-secret")
            key = await transport.upload_resource(path, "deck.pptx", "application/octet-stream")
            await transport.reply_resource("om_source", "stable-file", key)

        _, upload, reply = requests
        self.assertEqual(upload.url.path, "/open-apis/im/v1/files")
        self.assertIn(b'name="file_type"\r\n\r\nppt\r\n', upload.content)
        self.assertIn(b'filename="deck.pptx"', upload.content)
        self.assertIn(b"slide contents", upload.content)
        self.assertEqual(reply.url.path, "/open-apis/im/v1/messages/om_source/reply")
        self.assertEqual(json.loads(reply.content), {
            "msg_type": "file", "uuid": "stable-file", "content": '{"file_key": "file_test"}',
        })

    async def test_permission_error_retains_reported_scopes(self):
        def respond(request):
            return httpx.Response(400, json={"code": 99991672, "error": {"permission_violations": [
                {"type": "action_scope_required", "subject": "im:resource:upload"},
                {"type": "action_scope_required", "subject": "im:resource"},
                {"type": "action_scope_required", "subject": "invalid scope\n"},
            ]}})

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond), base_url="https://example.test") as http:
            with self.assertRaises(FeishuTransportError) as error:
                await FeishuTransport("cli_test", "secret")._post(http, "/upload", "上传飞书附件")
        self.assertEqual(error.exception.code, 99991672)
        self.assertEqual(error.exception.scopes, ("im:resource:upload", "im:resource"))

    async def test_event_is_acknowledged_after_the_inbox_accepts_it(self):
        try:
            from lark_channel.ws.pb.pbbp2_pb2 import Frame
        except ImportError:
            self.skipTest("Feishu SDK is an optional dependency")

        payload = {
            "header": {"app_id": "cli_test", "event_type": "im.message.receive_v1"},
            "event": {
                "sender": {"sender_type": "user", "sender_id": {"open_id": "ou_test"}},
                "message": {"chat_type": "p2p", "message_type": "text", "message_id": "om_test",
                            "content": json.dumps({"text": "你好"})},
            },
        }
        frames = asyncio.Queue()
        sent = asyncio.Queue()
        accepting = asyncio.Event()
        release = asyncio.Event()
        states = []
        received = []

        class Socket:
            async def send(self, data):
                await sent.put(Frame.FromString(data))

            async def recv(self):
                return await frames.get()

        @asynccontextmanager
        async def socket(url, **kwargs):
            self.assertEqual(url, "wss://msg-frontier.feishu.cn/ws/v2?service_id=1")
            yield Socket()

        async def receive(*message):
            received.append(message)
            accepting.set()
            await release.wait()

        def enqueue(event, kind="event"):
            frame = Frame(SeqID=1, LogID=2, service=1, method=1, payload=json.dumps(event).encode())
            frame.headers.add(key="type", value=kind)
            frames.put_nowait(frame.SerializeToString())

        def submit(chat_type):
            payload["event"]["message"]["chat_type"] = chat_type
            enqueue(payload)

        def decide(sender, value):
            self.assertEqual(sender, "ou_test")
            self.assertEqual(value, {"approved": True})
            return {"toast": {"type": "success", "content": "已同意"}}

        transport = FeishuTransport("cli_test", "test-secret")
        endpoint = {"data": {"URL": "wss://msg-frontier.feishu.cn/ws/v2?service_id=1"}}
        with patch.object(transport, "_post", return_value=endpoint), patch.object(feishu_transport, "connect", socket):
            task = asyncio.create_task(transport.run(receive, states.append, on_action=decide))
            try:
                ping = await asyncio.wait_for(sent.get(), 2)
                self.assertEqual(ping.headers[0].value, "ping")
                submit("group")
                self.assertEqual(json.loads((await asyncio.wait_for(sent.get(), 2)).payload), {"code": 200})
                self.assertFalse(received)
                submit("p2p")
                await asyncio.wait_for(accepting.wait(), 2)
                self.assertTrue(sent.empty())
                self.assertEqual(received, [("om_test", "ou_test", "text", {"text": "你好"})])
                release.set()
                self.assertEqual(json.loads((await asyncio.wait_for(sent.get(), 2)).payload), {"code": 200})
                enqueue({"header": {"app_id": "cli_test", "event_type": "card.action.trigger"},
                         "event": {"operator": {"open_id": "ou_test"}, "action": {"value": {"approved": True}}}},
                        "card")
                ack = json.loads((await asyncio.wait_for(sent.get(), 2)).payload)
                self.assertEqual(ack["code"], 200)
                self.assertEqual(json.loads(b64decode(ack["data"]))["toast"]["content"], "已同意")
            finally:
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
        self.assertEqual(states, [True, False])

    async def test_reply_uses_stable_uuid_and_classifies_recalled_source(self):
        requests = []
        error_codes = iter((230011, 230020))

        def respond(request):
            requests.append(request)
            if request.url.path.endswith("/tenant_access_token/internal"):
                return httpx.Response(200, json={"code": 0, "tenant_access_token": "t_test", "expire": 7200})
            return httpx.Response(400, json={"code": next(error_codes)})

        client_class = httpx.AsyncClient
        with patch.object(feishu_transport.httpx, "AsyncClient", side_effect=lambda **kwargs: client_class(
                transport=httpx.MockTransport(respond), **kwargs)):
            transport = FeishuTransport("cli_test", "test-secret")
            with self.assertRaises(FeishuReplyUnavailable):
                await transport.reply("om_test", "回复", "stable")
            with self.assertRaises(FeishuTransportError) as error:
                await transport.reply("om_test", "回复", "stable")
            self.assertNotIsInstance(error.exception, FeishuReplyUnavailable)

        self.assertEqual(len(requests), 3)
        for request in requests[1:]:
            self.assertEqual(request.url.path, "/open-apis/im/v1/messages/om_test/reply")
            self.assertEqual(request.headers["Authorization"], "Bearer t_test")
            body = json.loads(request.content)
            self.assertEqual(body["uuid"], "stable")
            self.assertEqual(json.loads(body["content"]), {"text": "回复"})

    async def test_patch_updates_the_card_returned_by_reply(self):
        requests = []

        def respond(request):
            requests.append(request)
            if request.url.path.endswith("/tenant_access_token/internal"):
                return httpx.Response(200, json={"code": 0, "tenant_access_token": "t_test", "expire": 7200})
            if request.method == "POST":
                return httpx.Response(200, json={"code": 0, "data": {"message_id": "om_progress"}})
            return httpx.Response(200, json={"code": 0})

        def card(content):
            return {
                "schema": "2.0", "config": {"update_multi": True},
                "body": {"elements": [{"tag": "markdown", "content": content}]},
            }

        client_class = httpx.AsyncClient
        with patch.object(feishu_transport.httpx, "AsyncClient", side_effect=lambda **kwargs: client_class(
                transport=httpx.MockTransport(respond), **kwargs)):
            transport = FeishuTransport("cli_test", "test-secret")
            sent_id = await transport.reply("om_source", "", "stable", card=card("开始"))
            self.assertEqual(sent_id, "om_progress")
            await transport.update_card(sent_id, card("完成"))

        _, send, update = requests
        sent_body = json.loads(send.content)
        self.assertEqual((send.method, send.url.path), ("POST", "/open-apis/im/v1/messages/om_source/reply"))
        self.assertEqual(sent_body["msg_type"], "interactive")
        self.assertEqual(json.loads(sent_body["content"]), card("开始"))
        self.assertEqual((update.method, update.url.path), ("PATCH", "/open-apis/im/v1/messages/om_progress"))
        self.assertEqual(update.headers["Authorization"], "Bearer t_test")
        updated_body = json.loads(update.content)
        self.assertEqual(list(updated_body), ["content"])
        self.assertEqual(json.loads(updated_body["content"]), card("完成"))

    async def test_terminal_card_errors_are_distinguished_from_rate_limits(self):
        transport = FeishuTransport("cli_test", "test-secret")
        for code in (230011, 230031, 230110, 404, 230020):
            with self.subTest(code=code), patch.object(
                transport, "_message_request", side_effect=FeishuTransportError("test error", code=code),
            ):
                with self.assertRaises(FeishuTransportError) as error:
                    await transport.update_card("om_progress", {"config": {"update_multi": True}})
                self.assertEqual(error.exception.code, code)
                self.assertEqual(isinstance(error.exception, FeishuCardUnavailable), code != 230020)

    async def test_reply_only_falls_back_to_text_when_one_is_provided(self):
        transport = FeishuTransport("cli_test", "test-secret")
        card = {"body": {"elements": []}}
        invalid_card = FeishuTransportError("invalid card", code=230099)
        with patch.object(transport, "_message_request", side_effect=invalid_card) as request:
            with self.assertRaises(FeishuTransportError):
                await transport.reply("om_source", "", "stable", card=card)
            self.assertEqual(request.await_count, 1)

        sent = {"data": {"message_id": "om_text"}}
        with patch.object(transport, "_message_request", side_effect=[invalid_card, sent]) as request:
            self.assertEqual(await transport.reply("om_source", "回复", "stable", card=card), "om_text")
            self.assertEqual(request.await_args.kwargs["json"], {
                "msg_type": "text", "uuid": "stable-text", "content": json.dumps({"text": "回复"}, ensure_ascii=False),
            })
