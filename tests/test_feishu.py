import asyncio
import json
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import httpx

from harness.api.server import create_app
from harness.channels.feishu import approval_code
from harness.channels.feishu_transport import FeishuCardUnavailable, FeishuReplyUnavailable, FeishuTransportError
from harness.config import ModelConfig, Settings
from tests.harness_support import eventually, tool_call
from tests.test_artifact_workflow import image_bytes
from tests.test_approvals import API_TOKEN, ApprovalWorker


SETTINGS_URL = "/v1/settings/feishu"
APP_SECRET = "test-app-secret"
ALLOWED = ["ou_alice", "ou_bob"]
CONFIG = {"enabled": True, "app_id": "cli_test1", "app_secret": APP_SECRET, "allowed_open_ids": ALLOWED}


class FakeFeishuTransport:
    def __init__(self, app_id, app_secret):
        self.credentials = app_id, app_secret
        self.replies = []
        self.progress_cards = []
        self.card_updates = []
        self.activity = []
        self.uploaded = {}
        self.sent_users = []
        self.sent_user_resources = []
        self.uneditable_cards = set()
        self.recalled = set()
        self.stopped = False

    async def run(self, receive, set_connected, *, on_action):
        self.receive_message = receive
        self.on_action = on_action
        self.typing = set()
        self.cards = []
        set_connected(True)
        try:
            await asyncio.Future()
        finally:
            self.stopped = True

    async def receive(self, message_id, sender, text):
        await self.receive_message(message_id, sender, "text", {"text": text})

    async def reply(self, message_id, text, uuid, *, card=None):
        if message_id in self.recalled:
            raise FeishuReplyUnavailable("原消息已撤回")
        self.replies.append((message_id, text, uuid))
        is_progress = card is not None and card.get("config", {}).get("update_multi")
        self.activity.append(("card" if is_progress else "reply", message_id, text))
        reply_id = f"om_{uuid}"
        if card:
            self.cards.append((message_id, card["body"]["elements"]))
            if is_progress:
                self.progress_cards.append((reply_id, card))
        return reply_id

    async def upload_resource(self, path, name, mime_type, *, image=False):
        key = f"resource-{len(self.uploaded)}"
        self.uploaded[key] = (name, path.read_bytes())
        return key

    async def reply_resource(self, message_id, uuid, key, *, image=False):
        self.activity.append(("image" if image else "file", message_id, self.uploaded[key]))

    async def send_user(self, open_id, text, uuid, *, card=None):
        self.sent_users.append((open_id, text, uuid, card))
        return f"om_{uuid}"

    async def send_user_resource(self, open_id, uuid, key, *, image=False):
        self.sent_user_resources.append((open_id, uuid, self.uploaded[key], image))

    async def update_card(self, message_id, card):
        self.card_updates.append((message_id, card))
        if message_id in self.uneditable_cards:
            raise FeishuCardUnavailable("进度卡片已撤回")

    async def add_typing(self, message_id):
        self.typing.add(message_id)
        return message_id

    async def remove_typing(self, message_id, reaction_id):
        self.typing.discard(message_id)


class BrowserWorker(ApprovalWorker):
    async def acquire_target(self, worker_target, run_id, workspace_id, *, on_reserved=None):
        return await self.acquire(worker_target, run_id, workspace_id, on_reserved=on_reserved)


class ProgressWorker(BrowserWorker):
    def __init__(self):
        super().__init__()
        self.release_first = asyncio.Event()
        self.release_second = asyncio.Event()

    async def bash(self, worker_id, run_id, call_id, command, timeout):
        if command == "printf first":
            await self.release_first.wait()
        elif command == "printf second":
            await self.release_second.wait()
        return await super().bash(worker_id, run_id, call_id, command, timeout)


class FeishuModel:
    def __init__(self):
        self.prompts = {}

    async def complete(self, messages, tools):
        last = messages[-1]
        if last["role"] == "tool":
            return {"role": "assistant", "content": "首条回复"}
        if isinstance(last["content"], str):
            self.prompts[last["content"]] = [
                item["content"] for item in messages
                if item["role"] == "user" and not (
                    isinstance(item["content"], str) and item["content"].startswith("Current time for scheduling:")
                )
            ]
        if last["content"] == "第一条消息":
            return tool_call("feishu-risk", "bash", {"command": "rm -rf -- /"})
        if last["content"] == "普通操作":
            return tool_call("feishu-routine", "bash", {"command": "printf hello"})
        if last["content"] == "执行两条命令":
            reply = tool_call("first", "bash", {"command": "printf first"})
            reply["tool_calls"].extend(tool_call("second", "bash", {"command": "printf second"})["tool_calls"])
            return reply
        return {"role": "assistant", "content": f"收到 {last['content']}"}


class FeishuTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.settings = Settings(data_dir=Path(directory), api_token=API_TOKEN)
        self.worker = BrowserWorker()
        self.model = FeishuModel()
        self.transports = []

    def app(self):
        def transport_factory(app_id, app_secret):
            transport = FakeFeishuTransport(app_id, app_secret)
            self.transports.append(transport)
            return transport

        return create_app(self.settings, llm=self.model, worker_manager=self.worker,
                          feishu_transport_factory=transport_factory)

    @staticmethod
    def client(app, *, authorized=True):
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver",
            headers={"Authorization": f"Bearer {API_TOKEN}"} if authorized else {},
        )

    async def connected(self, client):
        async def read_status():
            config = (await client.get(SETTINGS_URL)).raise_for_status().json()
            return config if config["status"] == "connected" else None

        return await eventually(read_status, timeout=8)

    @staticmethod
    async def reply_to(transport, message_id):
        return await eventually(
            lambda: next((text for mid, text, _ in transport.replies if mid == message_id and text), None),
            timeout=8,
        )

    async def test_attachment_only_and_rich_text_use_the_web_upload_workflow(self):
        self.worker = BrowserWorker()
        original_acquire = self.worker.acquire
        staged, prompts = {}, []

        async def acquire(*args, **kwargs):
            connection = await original_acquire(*args, **kwargs)
            connection.capabilities["artifact_workspace"] = True
            return connection

        async def stage_artifact(worker_id, run_id, path, content):
            staged[path.rsplit("/", 1)[-1]] = content

        async def complete(messages, tools):
            prompts.append(messages[-1]["content"])
            return {"role": "assistant", "content": "已读取附件"}

        self.worker.acquire = acquire
        self.worker.stage_artifact = stage_artifact
        self.model.complete = complete
        picture = image_bytes()
        resources = {
            "img_test": (picture, "", "image/png"),
            "file_test": (b"notes from Feishu", "", "text/plain"),
            "audio_test": (b"voice bytes", "", "audio/opus"),
            "video_test": (b"video bytes", "", "video/mp4"),
        }
        downloads = []

        async def download(message_id, key, kind, *, limit):
            downloads.append((message_id, key, kind, limit))
            return resources[key]

        app = self.app()
        async with app.router.lifespan_context(app), self.client(app) as client:
            (await client.put(SETTINGS_URL, json=CONFIG)).raise_for_status()
            await self.connected(client)
            transport = self.transports[-1]
            transport.download_resource = download
            await transport.receive_message("om_unlisted", "ou_unlisted", "image", {"image_key": "img_test"})
            await transport.receive_message("om_picture", ALLOWED[0], "image", {"image_key": "img_test"})
            await transport.receive_message("om_picture", ALLOWED[0], "image", {"image_key": "img_test"})
            self.assertEqual(await self.reply_to(transport, "om_picture"), "已读取附件")
            await transport.receive_message("om_post", ALLOWED[0], "post", {"zh_cn": {"title": "请检查",
                "content": [[{"tag": "text", "text": "附件"},
                             {"tag": "file", "file_key": "file_test", "file_name": "说明.txt"},
                             {"tag": "audio", "file_key": "audio_test"},
                             {"tag": "media", "file_key": "video_test"}],
                            [{"tag": "img", "image_key": "img_test"}, {"tag": "img", "image_key": "img_test"}]],
            }})
            self.assertEqual(await self.reply_to(transport, "om_post"), "已读取附件")
        self.assertEqual([(mid, key, kind) for mid, key, kind, _ in downloads], [
            ("om_picture", "img_test", "image"), ("om_post", "file_test", "file"),
            ("om_post", "audio_test", "file"), ("om_post", "video_test", "file"),
            ("om_post", "img_test", "image"),
        ])
        self.assertEqual(staged, {"image.png": picture, "说明.txt": b"notes from Feishu",
                                 "audio.opus": b"voice bytes", "media.mp4": b"video bytes"})
        self.assertTrue(any(block.get("type") == "image_url" for block in prompts[0]))
        self.assertIn("请查看我上传的附件。", str(prompts[0]))
        self.assertIn("请检查", str(prompts[1]))
        self.assertIn("notes from Feishu", str(prompts[1]))

    async def test_unsupported_and_failed_attachments_get_a_reply(self):
        app = self.app()
        async with app.router.lifespan_context(app), self.client(app) as client:
            (await client.put(SETTINGS_URL, json=CONFIG)).raise_for_status()
            await self.connected(client)
            transport = self.transports[-1]

            async def download(*args, **kwargs):
                raise FeishuTransportError("请开通资源权限")

            transport.download_resource = download
            await transport.receive_message("om_sticker", ALLOWED[0], "sticker", {})
            await transport.receive_message("om_invalid", ALLOWED[0], "image", {"image_key": "../secret"})
            await transport.receive_message("om_file", ALLOWED[0], "file", {"file_key": "file_test"})
            self.assertIn("表情包", await self.reply_to(transport, "om_sticker"))
            self.assertIn("资源标识", await self.reply_to(transport, "om_invalid"))
            self.assertIn("资源权限", await self.reply_to(transport, "om_file"))
            self.assertEqual(self.model.prompts, {})

    async def test_new_resets_context_and_deduplicates_after_restart(self):
        app = self.app()
        async with app.router.lifespan_context(app), self.client(app) as client:
            (await client.put(SETTINGS_URL, json=CONFIG)).raise_for_status()
            await self.connected(client)
            transport = self.transports[-1]

            await transport.receive("om_old", ALLOWED[0], "旧会话内容")
            self.assertEqual(await self.reply_to(transport, "om_old"), "收到 旧会话内容")
            await transport.receive("om_new", ALLOWED[0], "/new")
            self.assertIn("新会话", await self.reply_to(transport, "om_new"))
            await transport.receive("om_new_task", ALLOWED[0], "新会话的第一条消息")
            self.assertEqual(await self.reply_to(transport, "om_new_task"), "收到 新会话的第一条消息")

        app = self.app()
        async with app.router.lifespan_context(app), self.client(app) as client:
            await self.connected(client)
            transport = self.transports[-1]
            await transport.receive("om_new", ALLOWED[0], "/new")
            await transport.receive("om_followup", ALLOWED[0], "新会话的后续消息")
            self.assertEqual(await self.reply_to(transport, "om_followup"), "收到 新会话的后续消息")

            runs = (await client.get("/v1/runs")).raise_for_status().json()
            sessions = {run["task"]: run["session_id"] for run in runs}
            self.assertCountEqual(sessions, ["旧会话内容", "新会话的第一条消息", "新会话的后续消息"])
            self.assertNotEqual(sessions["旧会话内容"], sessions["新会话的第一条消息"])
            self.assertEqual(sessions["新会话的第一条消息"], sessions["新会话的后续消息"])
            self.assertEqual(self.model.prompts["新会话的第一条消息"], ["新会话的第一条消息"])
            followup_prompt = self.model.prompts["新会话的后续消息"]
            self.assertIn("新会话的第一条消息", followup_prompt)
            self.assertNotIn("旧会话内容", followup_prompt)
            self.assertNotIn("/new", self.model.prompts)

    async def test_model_selection_stays_in_the_current_feishu_session(self):
        config = ModelConfig(self.settings)
        config.create("Stable service", "stable-model", "https://stable.invalid/v1", "fixture-key-stable")
        config.create("Fast service", "fast-model", "https://fast.invalid/v1", "fixture-key-fast")
        fast_provider_id = config.providers[1]["id"]

        app = self.app()
        async with app.router.lifespan_context(app), self.client(app) as client:
            (await client.put(SETTINGS_URL, json=CONFIG)).raise_for_status()
            await self.connected(client)
            transport = self.transports[-1]
            await transport.receive("om_help", ALLOWED[0], "/help")
            help_text = await self.reply_to(transport, "om_help")
            self.assertIn("/new", help_text)
            self.assertIn("/model", help_text)
            self.assertIn("/approve", help_text)

            await transport.receive("om_models", ALLOWED[0], "/model list")
            choices = await self.reply_to(transport, "om_models")
            self.assertIn("stable-model", choices)
            self.assertIn("fast-model", choices)
            self.assertNotIn("fixture-key-", choices)
            self.assertNotIn("https://", choices)

            await transport.receive("om_select", ALLOWED[0], "/model 2")
            self.assertIn("fast-model", await self.reply_to(transport, "om_select"))
            await transport.receive("om_alice_status", ALLOWED[0], "/status")
            self.assertIn("fast-model", await self.reply_to(transport, "om_alice_status"))
            await transport.receive("om_bob_model", ALLOWED[1], "/model")
            self.assertIn("stable-model", await self.reply_to(transport, "om_bob_model"))
            await transport.receive("om_alice_task", ALLOWED[0], "使用快速模型")
            self.assertEqual(await self.reply_to(transport, "om_alice_task"), "收到 使用快速模型")
            await transport.receive("om_bob_task", ALLOWED[1], "使用默认模型")
            self.assertEqual(await self.reply_to(transport, "om_bob_task"), "收到 使用默认模型")

            runs = (await client.get("/v1/runs")).raise_for_status().json()
            sessions = {run["task"]: run["session_id"] for run in runs}
            self.assertCountEqual(sessions, ["使用快速模型", "使用默认模型"])
            alice_session = sessions["使用快速模型"]
            self.assertEqual(app.state.store.session_provider(alice_session), fast_provider_id)
            self.assertIsNone(app.state.store.session_provider(sessions["使用默认模型"]))
            alice_run = next(run["id"] for run in runs if run["session_id"] == alice_session)
            self.assertEqual(app.state.store.get(alice_run)["model_provider_id"], fast_provider_id)
            self.assertEqual(ModelConfig(self.settings).values["model"], "stable-model")

            await transport.receive("om_reset_model", ALLOWED[0], "/model default")
            self.assertIn("stable-model", await self.reply_to(transport, "om_reset_model"))
            self.assertIsNone(app.state.store.session_provider(alice_session))
            self.assertCountEqual(self.model.prompts, ["使用快速模型", "使用默认模型"])

    async def test_registration_saves_scanner_as_only_allowed_user(self):
        try:
            import lark_oapi
            import qrcode  # noqa: F401
        except ImportError:
            self.skipTest("Feishu registration dependencies are optional")
        # The registration flow runs in its own thread; signal it thread-safely.
        confirmed = threading.Event()
        verification_url = "https://open.feishu.cn/page/launcher?test=1"

        async def register(**options):
            self.assertEqual(options["addons"]["callbacks"]["items"], ["card.action.trigger"])
            self.assertIn("im:resource", options["addons"]["scopes"]["tenant"])
            self.assertIn("im:message:readonly", options["addons"]["scopes"]["tenant"])
            options["on_qr_code"]({"url": verification_url, "expire_in": 3600})
            await asyncio.to_thread(confirmed.wait)
            return {"client_id": "cli_scanned", "client_secret": APP_SECRET, "user_info": {"open_id": "ou_scanner"}}

        app = self.app()
        path = SETTINGS_URL + "/registration"
        async with app.router.lifespan_context(app), self.client(app) as client:
            with patch.object(lark_oapi, "aregister_app", register):
                registration = (await client.post(path)).raise_for_status().json()
                poll_url = path + "/" + registration["id"]

                async def read_code():
                    state = (await client.get(poll_url)).raise_for_status().json()
                    return state if state["status"] == "waiting" else None

                waiting = await eventually(read_code, timeout=5)
                self.assertEqual(waiting["url"], verification_url)
                self.assertTrue(waiting["qr_png"].startswith("iVBOR"))
                self.assertEqual((await client.post(path)).status_code, 409)
                confirmed.set()
                connected = await self.connected(client)
                self.assertEqual(connected["app_id"], "cli_scanned")
                self.assertEqual(connected["allowed_open_ids"], ["ou_scanner"])
                self.assertEqual(connected["approval_mode"], "auto")
                self.assertTrue(connected["approval_buttons"])
                response = (await client.get(poll_url)).raise_for_status()
                self.assertEqual(response.json()["status"], "completed")
                self.assertNotIn(APP_SECRET, response.text)

    async def test_upload_permission_scan_updates_existing_app_without_changing_local_settings(self):
        import lark_oapi

        async def register(**options):
            self.assertEqual(options["app_id"], CONFIG["app_id"])
            self.assertNotIn("create_only", options)
            self.assertEqual(options["addons"], {
                "preset": False, "scopes": {"tenant": ["im:message:readonly", "im:resource"]},
            })
            return {"client_id": CONFIG["app_id"], "client_secret": "unused-returned-secret",
                    "user_info": {"open_id": "ou_manager"}}

        app = self.app()
        path = SETTINGS_URL + "/registration?mode=upload"
        async with app.router.lifespan_context(app), self.client(app) as client:
            self.assertEqual((await client.post(path)).status_code, 409)
            (await client.put(SETTINGS_URL, json=CONFIG)).raise_for_status()
            await self.connected(client)
            config_file = self.settings.data_dir / "feishu.json"
            original = config_file.read_bytes()
            with patch.object(lark_oapi, "aregister_app", register):
                registration = (await client.post(path)).raise_for_status().json()
                poll_url = SETTINGS_URL + "/registration/" + registration["id"]

                async def read_result():
                    state = (await client.get(poll_url)).raise_for_status().json()
                    return state if state["status"] in {"completed", "error"} else None

                result = await eventually(read_result, timeout=5)
            self.assertEqual((result["mode"], result["status"]), ("upload", "completed"))
            self.assertEqual(config_file.read_bytes(), original)
            await self.connected(client)
            self.assertEqual(self.transports[-1].credentials, (CONFIG["app_id"], APP_SECRET))

    async def test_settings_are_authenticated_write_only_and_persisted(self):
        app = self.app()
        async with app.router.lifespan_context(app), self.client(app, authorized=False) as anonymous:
            self.assertEqual((await anonymous.get(SETTINGS_URL)).status_code, 401)
            self.assertEqual((await anonymous.put(SETTINGS_URL, json=CONFIG)).status_code, 401)
            async with self.client(app) as client:
                initial = (await client.get(SETTINGS_URL)).raise_for_status().json()
                self.assertFalse(initial["enabled"])
                self.assertFalse(initial["has_app_secret"])
                self.assertEqual(initial["status"], "disabled")
                invalid = await client.put(SETTINGS_URL, json={**CONFIG, "allowed_open_ids": []})
                self.assertEqual(invalid.status_code, 422)
                self.assertNotIn(APP_SECRET, invalid.text)
                malformed = await client.put(SETTINGS_URL, json={**CONFIG, "app_secret": {"value": APP_SECRET}})
                self.assertEqual(malformed.status_code, 422)
                self.assertNotIn(APP_SECRET, malformed.text)

                saved = (await client.put(SETTINGS_URL, json=CONFIG)).raise_for_status()
                self.assertEqual(saved.headers["cache-control"], "no-store")
                self.assertNotIn(APP_SECRET, saved.text)
                self.assertTrue(saved.json()["has_app_secret"])
                connected = await self.connected(client)
                self.assertEqual(connected["allowed_open_ids"], ALLOWED)
                self.assertNotIn("app_secret", connected)
                self.assertEqual(self.transports[-1].credentials, (CONFIG["app_id"], APP_SECRET))

                changed = await client.put(SETTINGS_URL, json={**CONFIG, "app_id": "cli_other", "app_secret": None})
                self.assertEqual(changed.status_code, 422)
                saved = await client.put(SETTINGS_URL, json={**CONFIG, "app_secret": None, "enabled": False})
                self.assertEqual(saved.raise_for_status().json()["status"], "disabled")
                self.assertTrue(self.transports[-1].stopped)

        app = self.app()
        async with app.router.lifespan_context(app), self.client(app) as client:
            config = (await client.get(SETTINGS_URL)).raise_for_status().json()
            self.assertEqual(config["status"], "disabled")
            self.assertEqual(config["app_id"], CONFIG["app_id"])
            self.assertTrue(config["has_app_secret"])
            (await client.put(SETTINGS_URL, json={**CONFIG, "app_secret": None})).raise_for_status()
            await self.connected(client)
            self.assertEqual(self.transports[-1].credentials, (CONFIG["app_id"], APP_SECRET))

    async def test_assistant_updates_split_cards_and_files_arrive_before_final(self):
        finish = asyncio.Event()
        first, second = "开始制作", "已经登记，正在检查"

        async def complete(messages, tools):
            call_id = next((message["tool_call_id"] for message in reversed(messages) if message["role"] == "tool"), None)
            if call_id == "verify":
                return {"role": "assistant", "content": "最终回复"}
            if call_id == "make":
                reply = tool_call("verify", "bash", {"command": "printf verify"})
                return {**reply, "content": second}
            reply = tool_call("make", "bash", {"command": "printf make"})
            return {**reply, "content": first, "reasoning_content": "内部推理不得转发"}

        async def bash(worker_id, run_id, call_id, command, timeout):
            if command == "printf verify":
                await finish.wait()
                return {"exit_code": 0}
            return {"exit_code": 0, "content": [
                {"type": "image", "name": "preview.png", "mime_type": "image/png", "data": b"preview"},
                {"type": "artifact", "path": "deck.pptx", "data": b"slides"},
            ]}

        self.model.complete = complete
        self.worker.bash = bash
        app = self.app()
        async with app.router.lifespan_context(app), self.client(app) as client:
            (await client.put(SETTINGS_URL, json=CONFIG)).raise_for_status()
            await self.connected(client)
            transport = self.transports[-1]
            await transport.receive("om_deck", ALLOWED[0], "做 PPT")
            await eventually(lambda: len(transport.progress_cards) == 2, timeout=8)
            self.assertEqual(transport.activity, [
                ("reply", "om_deck", first), ("card", "om_deck", ""),
                ("image", "om_deck", ("preview.png", b"preview")),
                ("file", "om_deck", ("deck.pptx", b"slides")),
                ("reply", "om_deck", second), ("card", "om_deck", ""),
            ])
            self.assertIn("printf make", str(transport.progress_cards[0]))
            self.assertTrue(any(card_id == transport.progress_cards[0][0] and "本阶段完成" in str(card)
                                for card_id, card in transport.card_updates))
            self.assertIn("printf verify", str(transport.progress_cards[1]))
            self.assertNotIn("printf make", str(transport.progress_cards[1]))
            finish.set()
            await eventually(lambda: ("reply", "om_deck", "最终回复") in transport.activity, timeout=8)
            self.assertEqual(len(transport.uploaded), 2)

    async def test_stop_cancels_running_task_and_leaves_followup_queued(self):
        self.worker = ProgressWorker()
        app = self.app()
        async with app.router.lifespan_context(app), self.client(app) as client:
            (await client.put(SETTINGS_URL, json=CONFIG)).raise_for_status()
            await self.connected(client)
            transport = self.transports[-1]
            await transport.receive("om_work", ALLOWED[0], "执行两条命令")
            await eventually(lambda: transport.progress_cards, timeout=8)
            await transport.receive("om_stop_other", ALLOWED[1], "/stop")
            self.assertIn("没有", await self.reply_to(transport, "om_stop_other"))
            await transport.receive("om_next", ALLOWED[0], "继续下一条")
            await transport.receive("om_stop", ALLOWED[0], "/stop")
            self.assertIn("已取消", await self.reply_to(transport, "om_stop"))
            await transport.receive("om_stop", ALLOWED[0], "/stop")
            self.assertIn("已取消", await self.reply_to(transport, "om_work"))
            self.assertEqual(await self.reply_to(transport, "om_next"), "收到 继续下一条")
            runs = (await client.get("/v1/runs")).raise_for_status().json()
            self.assertEqual({run["task"]: run["status"] for run in runs},
                             {"执行两条命令": "cancelled", "继续下一条": "completed"})

    async def test_paused_run_does_not_lock_the_chat(self):
        """被重启打断的 paused 任务不应该把会话和 /new 一起锁死。"""
        app = self.app()
        async with app.router.lifespan_context(app), self.client(app) as client:
            (await client.put(SETTINGS_URL, json=CONFIG)).raise_for_status()
            await self.connected(client)
            transport = self.transports[-1]
            await transport.receive("om_before", ALLOWED[0], "第一条消息")

            async def runs():
                return (await client.get("/v1/runs")).raise_for_status().json()

            async def awaiting():
                return next((run for run in await runs() if run["status"] == "awaiting_approval"), None)

            first = await eventually(awaiting, timeout=8)
            # 模拟服务重启：running -> paused，错误信息与 recover_interrupted 一致
            dbs = list(self.settings.data_dir.rglob("*.sqlite3"))
            with closing(sqlite3.connect(dbs[0])) as db:
                db.execute("UPDATE runs SET status='paused', error=? WHERE id=?",
                           ("Server restarted. Resume explicitly to continue.", first["id"]))
                db.commit()

            # 新消息到达时立刻清掉占位的 paused 任务并重新起跑（事件驱动，无轮询）
            await transport.receive("om_after", ALLOWED[0], "重启之后")
            self.assertIn("重启之后", await eventually(
                lambda: next((text for mid, text, _ in transport.replies
                              if mid == "om_after" and "重启之后" in text), None), timeout=15))
            statuses = {run["task"]: run["status"] for run in await runs()}
            self.assertEqual(statuses["第一条消息"], "cancelled")
            self.assertEqual(statuses["重启之后"], "completed")

            await transport.receive("om_new_after", ALLOWED[0], "/new")
            self.assertIn("已开启新会话", await self.reply_to(transport, "om_new_after"))

    async def test_inbound_text_reuses_sessions_and_approves_from_feishu(self):
        app = self.app()
        async with app.router.lifespan_context(app), self.client(app) as client:
            (await client.put(SETTINGS_URL, json=CONFIG)).raise_for_status()
            await self.connected(client)
            transport = self.transports[-1]
            await transport.receive("om_unlisted", "ou_unlisted", "未授权的消息")
            await transport.receive("om_first", ALLOWED[0], "第一条消息")
            await transport.receive("om_first", ALLOWED[0], "重复投递")
            await transport.receive("om_second", ALLOWED[0], "第二条消息")
            await transport.receive("om_other", ALLOWED[1], "另一位用户")

            async def runs():
                return (await client.get("/v1/runs")).raise_for_status().json()

            async def awaiting_approval():
                return next((run for run in await runs() if run["status"] == "awaiting_approval"), None)

            first = await eventually(awaiting_approval, timeout=8)
            self.assertEqual(first["task"], "第一条消息")
            first_url = f"/v1/runs/{first['id']}"
            run = (await client.get(first_url)).raise_for_status().json()
            self.assertEqual(run["worker_target"], "browser")
            self.assertEqual(run["approval_mode"], "auto")
            self.assertEqual(self.worker.calls, [])
            self.assertNotIn("第二条消息", [run["task"] for run in await runs()])
            await eventually(lambda: any(mid == "om_first" and "审批" in text for mid, text, _ in transport.replies),
                             timeout=8)
            await transport.receive("om_status_busy", ALLOWED[0], "/status")
            self.assertIn("审批", await self.reply_to(transport, "om_status_busy"))
            # 有任务在跑时 /new 也必须能开新会话（旧任务留在旧会话里继续跑）
            await transport.receive("om_new_busy", ALLOWED[0], "/new")
            self.assertIn("已开启新会话", await self.reply_to(transport, "om_new_busy"))

            await eventually(lambda: "om_first" in transport.typing, timeout=8)
            approval = next(elements for mid, elements in transport.cards if mid == "om_first")
            value = approval[1]["behaviors"][0]["value"]
            self.assertEqual(transport.on_action(ALLOWED[1], value)["toast"]["type"], "error")
            self.assertEqual(transport.on_action(ALLOWED[0], value)["toast"]["type"], "success")
            self.assertEqual(transport.on_action(ALLOWED[0], value)["toast"]["type"], "info")
            expected = {("om_first", "首条回复"), ("om_second", "收到 第二条消息"), ("om_other", "收到 另一位用户")}
            await eventually(lambda: expected <= {(mid, text) for mid, text, _ in transport.replies}, timeout=10)
            await eventually(lambda: not transport.typing, timeout=8)
            first_cards = [elements[0] for mid, elements in transport.cards if mid == "om_first"]
            self.assertEqual(first_cards[-1], {"tag": "markdown", "content": "首条回复", "text_size": "reply_body"})
            records = await runs()
            self.assertCountEqual([run["task"] for run in records], ["第一条消息", "第二条消息", "另一位用户"])
            sessions = {run["task"]: run["session_id"] for run in records}
            # 已经 /new 过，第二条消息落在新会话；第一条留在旧会话
            self.assertNotEqual(sessions["第一条消息"], sessions["第二条消息"])
            self.assertNotEqual(sessions["第一条消息"], sessions["另一位用户"])
            self.assertEqual(len(self.worker.calls), 1)
            self.assertEqual(len({uid for _, _, uid in transport.replies}), len(transport.replies))

            web_run = (await client.post("/v1/runs", json={"task": "网页消息"})).raise_for_status().json()
            feishu_session_id = sessions["第一条消息"]
            response = await client.post("/v1/runs", json={"task": "跨渠道消息", "session_id": feishu_session_id})
            self.assertEqual(response.status_code, 409)
            web = (await client.get("/v1/sessions?channel=web")).raise_for_status().json()
            self.assertEqual([item["id"] for item in web], [web_run["session_id"]])
            feishu = (await client.get("/v1/sessions?channel=feishu")).raise_for_status().json()
            self.assertCountEqual([item["id"] for item in feishu], set(sessions.values()))

        # Reopen a database with the pre-channel session schema.
        with closing(sqlite3.connect(self.settings.data_dir / "runs.sqlite3")) as db:
            with db:
                db.execute("ALTER TABLE sessions DROP COLUMN channel")
        app = self.app()
        async with app.router.lifespan_context(app), self.client(app) as client:
            await self.connected(client)
            transport = self.transports[-1]
            transport.recalled.add("om_recalled")
            await transport.receive("om_second", ALLOWED[0], "重启后的重复投递")
            await transport.receive("om_recalled", ALLOWED[0], "已撤回的消息")
            await transport.receive("om_third", ALLOWED[0], "第三条消息")
            await eventually(lambda: any(mid == "om_third" for mid, _, _ in transport.replies), timeout=8)
            records = (await client.get(f"/v1/sessions/{sessions['第二条消息']}/runs")).raise_for_status().json()
            self.assertEqual([run["task"] for run in records], ["第二条消息", "已撤回的消息", "第三条消息"])
            self.assertEqual({run["channel"] for run in records}, {"feishu"})
            web = (await client.get("/v1/sessions?channel=web")).raise_for_status().json()
            self.assertEqual([item["id"] for item in web], [web_run["session_id"]])
            self.assertEqual([mid for mid, _, _ in transport.replies], ["om_third"])

    async def test_tool_progress_updates_the_same_card_until_final_reply(self):
        self.worker = ProgressWorker()
        app = self.app()
        with patch("harness.channels.feishu.PROGRESS_INTERVAL", 0):
            async with app.router.lifespan_context(app), self.client(app) as client:
                (await client.put(SETTINGS_URL, json=CONFIG)).raise_for_status()
                await self.connected(client)
                transport = self.transports[-1]
                await transport.receive("om_progress", ALLOWED[0], "执行两条命令")

                await eventually(lambda: transport.progress_cards, timeout=8)
                message_id, first = transport.progress_cards[0]
                first_summary, first_rows = first["body"]["elements"]
                first_text = first_rows["text"]["content"]
                self.assertIn("执行中 1", first_summary["content"])
                self.assertIn("printf first", first_text)
                self.assertNotIn("printf second", first_text)
                self.assertTrue(first["config"]["update_multi"])
                self.worker.release_first.set()

                await eventually(lambda: transport.card_updates, timeout=8)
                updated_id, second = transport.card_updates[0]
                second_summary, second_rows = second["body"]["elements"]
                second_text = second_rows["text"]["content"]
                self.assertEqual(updated_id, message_id)
                self.assertIn("成功 1", second_summary["content"])
                self.assertIn("printf first", second_text)
                self.assertIn("printf second", second_text)
                self.assertTrue(second["config"]["update_multi"])

                (await client.put(SETTINGS_URL, json=CONFIG)).raise_for_status()
                await self.connected(client)
                reconnected = self.transports[-1]
                self.assertIsNot(reconnected, transport)
                self.worker.release_second.set()

                await eventually(lambda: any(mid == "om_progress" and text == "首条回复"
                                             for mid, text, _ in reconnected.replies), timeout=8)
                self.assertEqual(len(transport.progress_cards), 1)
                self.assertEqual(reconnected.progress_cards, [])
                self.assertTrue(reconnected.card_updates)
                self.assertEqual({updated_id for updated_id, _ in transport.card_updates + reconnected.card_updates},
                                 {message_id})
                final_card = reconnected.card_updates[-1][1]
                final_summary = final_card["body"]["elements"][0]["content"]
                self.assertIn("已完成", final_summary)
                self.assertIn("成功 2", final_summary)
                self.assertEqual([command for _, command in self.worker.calls], ["printf first", "printf second"])

    async def test_uneditable_progress_card_does_not_prevent_final_reply(self):
        self.worker = ProgressWorker()
        self.worker.release_second.set()
        app = self.app()
        async with app.router.lifespan_context(app), self.client(app) as client:
            (await client.put(SETTINGS_URL, json=CONFIG)).raise_for_status()
            await self.connected(client)
            transport = self.transports[-1]
            await transport.receive("om_progress", ALLOWED[0], "执行两条命令")
            await eventually(lambda: transport.progress_cards, timeout=8)
            message_id, _ = transport.progress_cards[0]
            transport.uneditable_cards.add(message_id)
            self.worker.release_first.set()

            await eventually(lambda: any(mid == "om_progress" and text == "首条回复"
                                         for mid, text, _ in transport.replies), timeout=8)
            self.assertEqual([updated_id for updated_id, _ in transport.card_updates], [message_id])
            self.assertEqual(len(transport.progress_cards), 1)

    async def test_legacy_feishu_settings_cannot_skip_per_action_approval(self):
        config_path = self.settings.data_dir / "feishu.json"
        legacy = {**CONFIG, "approval_mode": "allow", "approval_buttons": False}
        config_path.write_text(json.dumps(legacy))
        app = self.app()
        async with app.router.lifespan_context(app), self.client(app) as client:
            config = await self.connected(client)
            self.assertEqual(config["approval_mode"], "auto")
            self.assertTrue(config["approval_buttons"])
            transport = self.transports[-1]
            await transport.receive("om_routine", ALLOWED[0], "普通操作")
            await eventually(lambda: any(mid == "om_routine" and text == "首条回复"
                                         for mid, text, _ in transport.replies), timeout=8)
            self.assertEqual([command for _, command in self.worker.calls], ["printf hello"])
            await transport.receive("om_risk", ALLOWED[0], "第一条消息")

            async def pending_card():
                return next((elements for mid, elements in transport.cards if mid == "om_risk"), None)

            elements = await eventually(pending_card, timeout=8)
            self.assertEqual([item["text"]["content"] for item in elements[1:]], ["同意本次", "拒绝"])
            runs = (await client.get("/v1/runs")).raise_for_status().json()
            run_id = next(run["id"] for run in runs if run["status"] == "awaiting_approval")
            run_url = f"/v1/runs/{run_id}"
            run = (await client.get(run_url)).raise_for_status().json()
            code = approval_code(run["id"], run["approval"]["call_id"])
            self.assertIn(f"/approve {code}", elements[0]["content"])
            value = elements[1]["behaviors"][0]["value"]
            self.assertEqual(transport.on_action(ALLOWED[0], {**value, "scope": "session"})["toast"]["type"], "error")
            response = await client.patch(run_url + "/approval-mode", json={"approval_mode": "allow"})
            self.assertEqual(response.status_code, 409)
            await transport.receive("om_grant", ALLOWED[0], f"/approve-session {code}")
            self.assertEqual((await client.get(run_url)).json()["status"], "awaiting_approval")
            (await client.put(SETTINGS_URL, json=legacy)).raise_for_status()
            await self.connected(client)
            self.assertEqual((await client.get(run_url)).json()["status"], "awaiting_approval")
            with app.state.store.connect() as db:
                db.execute("UPDATE runs SET approval_mode = 'allow' WHERE id = ?", (run_id,))

        app = self.app()
        async with app.router.lifespan_context(app), self.client(app) as client:
            await self.connected(client)
            transport = self.transports[-1]
            run = (await client.get(run_url)).json()
            self.assertEqual(run["status"], "awaiting_approval")
            self.assertEqual(run["approval_mode"], "auto")
            await transport.receive("om_deny", ALLOWED[0], f"/deny {code}")
            await eventually(lambda: any(mid == "om_risk" and text == "首条回复"
                                         for mid, text, _ in transport.replies), timeout=8)
            self.assertEqual([command for _, command in self.worker.calls], ["printf hello"])
