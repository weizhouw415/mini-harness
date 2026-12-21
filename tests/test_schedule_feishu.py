import asyncio
import json
from datetime import UTC, datetime

import httpx
import pytest

from harness.api.server import create_app
from harness.channels.feishu import FeishuSettings, approval_code, markdown_parts
from harness.channels.feishu_transport import FeishuTransportError
from harness.config import Settings
from harness.storage.sqlite import RunStore
from tests.harness_support import eventually, tool_call, wait_for_run
from tests.test_feishu import ALLOWED, API_TOKEN, CONFIG, BrowserWorker, FakeFeishuTransport
from tests.test_schedules import FakeAgent


class ScheduleModel:
    def __init__(self):
        self.system_prompts = []

    async def complete(self, messages, tools):
        self.system_prompts.append(messages[0]["content"])
        last = messages[-1]
        if last["role"] == "tool":
            return {"content": "计划已创建"}
        if last["content"] == "请创建巡检计划":
            return tool_call("create", "bash", {"command": "harness schedule create --name '巡检' --task '执行巡检' --every 1h"})
        return {"content": "巡检完成，服务正常。"}


class ApprovalModel:
    async def complete(self, messages, tools):
        if messages[-1]["role"] == "tool":
            return {"content": "已处理审批。"}
        return tool_call("danger", "bash", {"command": "rm -rf -- /"})


def setup_app(tmp_path, model=None):
    transports = []

    def factory(app_id, secret):
        transport = FakeFeishuTransport(app_id, secret)
        transports.append(transport)
        return transport

    app = create_app(Settings(data_dir=tmp_path, api_token=API_TOKEN), worker_manager=BrowserWorker(),
                     llm=model or ScheduleModel(), feishu_transport_factory=factory)
    return app, transports


def client_for(app):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver",
                             headers={"Authorization": f"Bearer {API_TOKEN}"})


async def connect(client, transports):
    (await client.put("/v1/settings/feishu", json=CONFIG)).raise_for_status()
    await eventually(lambda: transports and hasattr(transports[-1], "receive_message"), timeout=8)
    return transports[-1]


@pytest.mark.asyncio
async def test_feishu_created_schedule_sends_final_result_to_creator(tmp_path):
    model = ScheduleModel()
    app, transports = setup_app(tmp_path, model)
    async with app.router.lifespan_context(app), client_for(app) as client:
        transport = await connect(client, transports)
        await transport.receive("om_create_schedule", ALLOWED[0], "请创建巡检计划")

        async def schedule():
            items = (await client.get("/v1/schedules")).raise_for_status().json()
            return items[0] if items else None

        item = await eventually(schedule, timeout=8)
        assert item["delivery_channel"] == "feishu"
        assert item["delivery_recipient"] == ALLOWED[0]
        result = (await client.post(f"/v1/schedules/{item['id']}/run")).raise_for_status().json()
        assert (await wait_for_run(client, result["run_id"], "completed"))["status"] == "completed"
        sent = await eventually(lambda: next((message for message in transport.sent_users if "巡检完成" in message[1]), None), timeout=8)
        assert sent[0] == ALLOWED[0]
        assert sent[3]["body"]["elements"][0]["content"] == sent[1]
        assert any("Do not separately send the same result to Feishu" in prompt for prompt in model.system_prompts)

        async def delivered():
            records = (await client.get(f"/v1/schedules/{item['id']}/history")).raise_for_status().json()
            return records and records[0]["delivery_status"] == "delivered"

        await eventually(delivered, timeout=8)
        assert len([message for message in transport.sent_users if "巡检完成" in message[1]]) == 1


@pytest.mark.asyncio
async def test_web_schedule_selects_allowed_recipient_and_can_change_delivery(tmp_path):
    app, transports = setup_app(tmp_path)
    async with app.router.lifespan_context(app), client_for(app) as client:
        await connect(client, transports)
        body = {"name": "任务", "task": "执行巡检", "every": "1h", "delivery_channel": "feishu"}
        assert (await client.post("/v1/schedules", json=body)).status_code == 422
        assert (await client.post("/v1/schedules", json={**body, "delivery_recipient": "ou_other"})).status_code == 422
        item = (await client.post("/v1/schedules", json={**body, "delivery_recipient": ALLOWED[1]})).raise_for_status().json()
        assert item["delivery_app_id"] == CONFIG["app_id"]
        assert item["delivery_recipient"] == ALLOWED[1]
        item = (await client.patch(f"/v1/schedules/{item['id']}", json={"delivery_channel": "web"})).raise_for_status().json()
        assert item["delivery_channel"] == "web" and item["delivery_recipient"] is None
        one = {**CONFIG, "app_secret": None, "allowed_open_ids": [ALLOWED[0]]}
        (await client.put("/v1/settings/feishu", json=one)).raise_for_status()
        item = (await client.patch(f"/v1/schedules/{item['id']}", json={"delivery_channel": "feishu"})).raise_for_status().json()
        assert item["delivery_recipient"] == ALLOWED[0]


def test_feishu_sender_cannot_redirect_their_schedule_to_another_user(tmp_path):
    app, _ = setup_app(tmp_path)
    app.state.feishu.config = FeishuSettings.model_validate(CONFIG)
    source = app.state.store.create("定时巡检", None, None, "auto", channel="feishu")
    with app.state.store.connect() as db:
        db.execute("INSERT INTO feishu_inbox (run_id,app_id,message_id,sender,task) VALUES (?,?,?,?,?)",
                   (source["id"], CONFIG["app_id"], "om_source", ALLOWED[0], "定时巡检"))
    fields = {"name": "任务", "task": "检查", "every": "1h", "delivery_recipient": ALLOWED[1]}
    with pytest.raises(ValueError, match="own chat"):
        app.state.schedules.create(fields, source)
    item = app.state.schedules.create({key: value for key, value in fields.items() if key != "delivery_recipient"}, source)
    with pytest.raises(ValueError, match="own chat"):
        app.state.schedules.update(item["id"], {"delivery_recipient": ALLOWED[1]}, source)


@pytest.mark.asyncio
async def test_delivery_waits_when_recipient_is_removed_and_resumes_when_restored(tmp_path):
    app, _ = setup_app(tmp_path)
    config = FeishuSettings.model_validate(CONFIG)
    app.state.feishu.config = config
    app.state.schedules.agent = FakeAgent()
    item = app.state.schedules.create({"name": "检查", "task": "执行", "every": "1h", "delivery_channel": "feishu",
                                       "delivery_recipient": ALLOWED[0]})
    run_id = app.state.schedules.trigger(item["id"], manual=True)["run_id"]
    app.state.store.transition(run_id, {"queued"}, "completed", output="完成")
    app.state.feishu.config = config.model_copy(update={"allowed_open_ids": [ALLOWED[1]]})
    outbox = app.state.feishu.schedule_outbox
    outbox.reconcile(CONFIG["app_id"], frozenset([ALLOWED[1]]))
    assert not outbox.pending(CONFIG["app_id"], frozenset([ALLOWED[1]]))
    assert app.state.schedules.history(item["id"])[0]["delivery_status"] == "blocked"
    app.state.feishu.config = config
    outbox.reconcile(CONFIG["app_id"], frozenset(ALLOWED))
    transport = FakeFeishuTransport(CONFIG["app_id"], "secret")
    await app.state.feishu._process_scheduled(outbox.pending(CONFIG["app_id"], frozenset(ALLOWED))[0], transport)
    assert transport.sent_users[0][0] == ALLOWED[0]
    assert app.state.schedules.history(item["id"])[0]["delivery_status"] == "delivered"


@pytest.mark.asyncio
async def test_scheduled_approval_card_accepts_only_the_recipient(tmp_path):
    app, transports = setup_app(tmp_path, ApprovalModel())
    async with app.router.lifespan_context(app), client_for(app) as client:
        transport = await connect(client, transports)
        item = (await client.post("/v1/schedules", json={"name": "危险操作", "task": "执行",
                "every": "1h", "delivery_channel": "feishu", "delivery_recipient": ALLOWED[0]})).raise_for_status().json()
        result = (await client.post(f"/v1/schedules/{item['id']}/run")).raise_for_status().json()
        run = await wait_for_run(client, result["run_id"], "awaiting_approval")
        assert run["status"] == "awaiting_approval"
        notice = await eventually(lambda: next((m for m in transport.sent_users if "等待审批" in m[1]), None), timeout=8)
        buttons = notice[3]["body"]["elements"][1:]
        value = buttons[0]["behaviors"][0]["value"]
        assert transport.on_action(ALLOWED[1], value)["toast"]["type"] == "error"
        assert (await client.get(f"/v1/runs/{run['id']}")).json()["status"] == "awaiting_approval"
        second = (await client.post("/v1/schedules", json={"name": "另一个操作", "task": "执行",
                  "every": "1h", "delivery_channel": "feishu", "delivery_recipient": ALLOWED[0]})).raise_for_status().json()
        second_run_id = (await client.post(f"/v1/schedules/{second['id']}/run")).raise_for_status().json()["run_id"]
        second_run = await wait_for_run(client, second_run_id, "awaiting_approval")
        assert second_run["status"] == "awaiting_approval"
        code = approval_code(second_run["id"], second_run["approval"]["call_id"])
        await transport.receive("om_deny_scheduled_second", ALLOWED[0], "/deny " + code)
        assert (await wait_for_run(client, second_run_id, "completed"))["status"] == "completed"
        assert (await client.get(f"/v1/runs/{run['id']}")).json()["status"] == "awaiting_approval"
        code = approval_code(run["id"], run["approval"]["call_id"])
        await transport.receive("om_deny_scheduled", ALLOWED[0], "/deny " + code)
        assert (await wait_for_run(client, run["id"], "completed"))["status"] == "completed"
        assert await eventually(lambda: next((m for m in transport.sent_users if "已处理审批" in m[1]), None), timeout=8)


@pytest.mark.asyncio
async def test_failed_file_send_retries_after_restart_without_repeating_text_or_upload(tmp_path):
    app, _ = setup_app(tmp_path)
    app.state.feishu.config = FeishuSettings.model_validate(CONFIG)
    app.state.schedules.agent = FakeAgent()
    item = app.state.schedules.create({"name": "结果", "task": "报告", "every": "1h",
                                       "delivery_channel": "feishu", "delivery_recipient": ALLOWED[0]})
    run_id = app.state.schedules.trigger(item["id"], manual=True)["run_id"]
    app.state.store.add_run_file(run_id, "output", "report.txt", b"first version")
    app.state.store.add_run_file(run_id, "output", "report.txt", b"latest version")
    app.state.store.transition(run_id, {"queued"}, "completed", output="结果正文")

    class FailingTransport(FakeFeishuTransport):
        attempts = 0

        async def send_user_resource(self, open_id, uuid, key, *, image=False):
            self.attempts += 1
            if self.attempts == 1:
                raise FeishuTransportError("临时网络故障")
            return await super().send_user_resource(open_id, uuid, key, image=image)

    transport = FailingTransport("cli_test1", "secret")
    pending = app.state.feishu.schedule_outbox.pending(CONFIG["app_id"])[0]
    with pytest.raises(FeishuTransportError):
        await app.state.feishu._process_scheduled(pending, transport)
    history = app.state.schedules.history(item["id"])[0]
    assert history["delivery_status"] == "retrying"
    assert len(transport.sent_users) == len(transport.uploaded) == 1
    with app.state.store.connect() as db:
        db.execute("UPDATE schedule_feishu_deliveries SET next_retry_at=NULL WHERE run_id=?", (run_id,))

    restarted, _ = setup_app(tmp_path)
    restarted.state.feishu.config = FeishuSettings.model_validate(CONFIG)
    pending = restarted.state.feishu.schedule_outbox.pending(CONFIG["app_id"])[0]
    await restarted.state.feishu._process_scheduled(pending, transport)
    assert len(transport.sent_users) == len(transport.uploaded) == len(transport.sent_user_resources) == 1
    assert transport.sent_user_resources[0][2] == ("report.txt", b"latest version")
    assert restarted.state.schedules.history(item["id"])[0]["delivery_status"] == "delivered"


@pytest.mark.asyncio
async def test_long_result_retries_only_unsent_parts(tmp_path):
    app, _ = setup_app(tmp_path)
    app.state.feishu.config = FeishuSettings.model_validate(CONFIG)
    app.state.schedules.agent = FakeAgent()
    item = app.state.schedules.create({"name": "长报告", "task": "报告", "every": "1h",
                                       "delivery_channel": "feishu", "delivery_recipient": ALLOWED[0]})
    run_id = app.state.schedules.trigger(item["id"], manual=True)["run_id"]
    app.state.store.transition(run_id, {"queued"}, "completed", output="甲" * 6000)

    class FailSecondPart(FakeFeishuTransport):
        calls = []

        async def send_user(self, open_id, text, uuid, *, card=None):
            self.calls.append(uuid)
            if len(self.calls) == 2:
                raise FeishuTransportError("暂时无法发送")
            return await super().send_user(open_id, text, uuid, card=card)

    transport = FailSecondPart("cli_test1", "secret")
    outbox = app.state.feishu.schedule_outbox
    with pytest.raises(FeishuTransportError):
        await app.state.feishu._process_scheduled(outbox.pending(CONFIG["app_id"])[0], transport)
    with app.state.store.connect() as db:
        db.execute("UPDATE schedule_feishu_deliveries SET next_retry_at=NULL WHERE run_id=?", (run_id,))
    await app.state.feishu._process_scheduled(outbox.pending(CONFIG["app_id"])[0], transport)
    assert len(transport.sent_users) == len(list(markdown_parts("**定时任务 · 长报告**\n\n" + "甲" * 6000)))
    assert transport.calls[1] == transport.calls[2]
    assert transport.calls[0] != transport.calls[1]
    assert transport.calls.count(transport.calls[0]) == 1
    assert app.state.schedules.history(item["id"])[0]["delivery_status"] == "delivered"


def test_migrates_existing_feishu_schedules_without_changing_web_schedules(tmp_path):
    store = RunStore(tmp_path)
    session = store.create_session("web")
    now = datetime.now(UTC).isoformat()
    with store.connect() as db:
        db.executescript("""CREATE TABLE schedules (
            id TEXT PRIMARY KEY, name TEXT NOT NULL, task TEXT NOT NULL, schedule_type TEXT NOT NULL,
            schedule_value TEXT NOT NULL, timezone TEXT NOT NULL, status TEXT NOT NULL,
            session_id TEXT NOT NULL, source_session_id TEXT, owner_type TEXT NOT NULL, owner_id TEXT NOT NULL,
            worker_id TEXT, approval_mode TEXT NOT NULL, next_run_at TEXT, last_run_at TEXT,
            max_runs INTEGER, run_count INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        );""")
        for sid, owner, owner_id in (("feishu", "feishu", json.dumps(["cli_test1", ALLOWED[0]])),
                                     ("web", "web", "web"), ("invalid", "feishu", "not-json")):
            db.execute("""INSERT INTO schedules (id,name,task,schedule_type,schedule_value,timezone,status,session_id,
                owner_type,owner_id,approval_mode,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (sid, sid, "任务", "interval", "1h", "Asia/Shanghai", "paused", session, owner, owner_id, "auto", now, now))
    app, _ = setup_app(tmp_path)
    feishu = app.state.schedules.get("feishu")
    assert (feishu["delivery_channel"], feishu["delivery_app_id"], feishu["delivery_recipient"]) == ("feishu", "cli_test1", ALLOWED[0])
    assert app.state.schedules.get("web")["delivery_channel"] == "web"
    assert app.state.schedules.get("invalid")["delivery_channel"] == "web"
