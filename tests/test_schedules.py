import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from harness.api.server import create_app
from harness.config import Settings
from harness.memory.history import HistorySearch
from harness.scheduler.commands import parse_command
from harness.scheduler.triggers import ScheduleError, next_cron
from harness.storage.sqlite import Conflict, NotFound
from tests.harness_support import tool_call, wait_for_run
from tests.test_capability_runs import RecordingWorker


class Clock:
    def __init__(self):
        self.value = datetime(2026, 12, 21, 0, 0, tzinfo=UTC)

    def __call__(self):
        return self.value


class FakeAgent:
    def __init__(self):
        self.started = []

    def schedule(self, run_id):
        self.started.append(run_id)


class CommandModel:
    def __init__(self, command):
        self.command = command

    async def complete(self, messages, tools):
        if messages[-1]["role"] == "tool":
            return {"content": "done"}
        return tool_call("schedule-call", "bash", {"command": self.command})


@pytest.fixture
def service(tmp_path):
    app = create_app(Settings(data_dir=tmp_path, api_token="token"),
                     worker_manager=RecordingWorker(), llm=CommandModel("harness schedule list"))
    service = app.state.schedules
    service.clock = Clock()
    service.agent = FakeAgent()
    return service


def definition(**changes):
    return {"name": "日报", "task": "整理日报", "every": "30m", **changes}


def test_timezone_cron_spring_gap_and_fall_fold():
    assert next_cron("0 9 * * *", "Asia/Shanghai", datetime(2026, 12, 21, tzinfo=UTC)) == datetime(2026, 12, 21, 1, tzinfo=UTC)
    assert next_cron("30 2 * * *", "America/New_York", datetime(2026, 3, 8, 6, tzinfo=UTC)) == datetime(2026, 3, 9, 6, 30, tzinfo=UTC)
    first = next_cron("30 1 * * *", "America/New_York", datetime(2026, 11, 1, 4, tzinfo=UTC))
    assert first == datetime(2026, 11, 1, 5, 30, tzinfo=UTC)
    assert next_cron("30 1 * * *", "America/New_York", first) == datetime(2026, 11, 1, 6, 30, tzinfo=UTC)


def test_cron_preview_and_validation(service):
    preview = service.preview({"cron": "0 9 * * 1-5", "timezone": "Asia/Shanghai"})
    assert preview["times"][0].startswith("2026-12-21T01:00")
    assert len(preview["times"]) == 5
    for invalid in ({"every": "30s"}, {"every": "1h", "cron": "* * * * *"}, {"cron": "* * * * * *"}, {"timezone": "no-such-zone"}):
        with pytest.raises(ScheduleError):
            service.create(definition(**invalid))
    with pytest.raises(ScheduleError):
        service.preview({"local_at": "2026-03-08T02:30", "timezone": "America/New_York"})
    with pytest.raises(ScheduleError):
        parse_command("harness schedule list; touch /tmp/should-not-exist")


def test_repeated_dst_hour_creates_distinct_occurrences(service):
    service.clock.value = datetime(2026, 11, 1, 4, tzinfo=UTC)
    item = service.create({"name": "巡检", "task": "检查", "cron": "30 1 * * *", "timezone": "America/New_York"})
    service.clock.value = datetime(2026, 11, 1, 5, 30, tzinfo=UTC)
    first = service.trigger(item["id"])
    service.store.transition(first["run_id"], {"queued"}, "completed")
    service.clock.value = datetime(2026, 11, 1, 6, 30, tzinfo=UTC)
    second = service.trigger(item["id"])
    assert first["run_id"] != second["run_id"]
    assert len(service.history(item["id"])) == 2


def test_catchup_overlap_and_manual_preserves_schedule(service):
    schedule = service.create(definition(max_runs=2))
    sid, session = schedule["id"], schedule["session_id"]
    service.clock.value += timedelta(hours=2, minutes=5)
    first = service.trigger(sid)
    assert first["trigger_type"] == "catchup"
    assert first["session_id"] == session
    assert service.history(sid)[0]["scheduled_at"].startswith("2026-12-21T02:00")
    assert service.get(sid)["next_run_at"].startswith("2026-12-21T02:30")
    service.clock.value += timedelta(minutes=25)
    assert service.trigger(sid)["status"] == "skipped"
    assert service.get(sid)["run_count"] == 1
    assert len(service.agent.started) == 1
    with pytest.raises(Conflict):
        service.trigger(sid, manual=True)
    run_id = first["run_id"]
    service.store.transition(run_id, {"queued"}, "completed", output="完成")
    next_time = service.get(sid)["next_run_at"]
    manual = service.trigger(sid, manual=True)
    assert service.get(sid)["next_run_at"] == next_time
    assert service.get(sid)["run_count"] == 1
    service.store.transition(manual["run_id"], {"queued"}, "completed", output="手动完成")
    service.clock.value += timedelta(minutes=30)
    final = service.trigger(sid)
    assert final["session_id"] == session
    assert service.get(sid)["status"] == "completed"
    assert service.get(sid)["run_count"] == 2
    assert service.update(sid, {"max_runs": 3})["status"] == "paused"
    assert service.change_status(sid, "resume")["status"] == "active"


def test_once_expiration_pause_and_delete(service):
    item = service.create({"name": "提醒", "task": "检查", "in": "30m"})
    service.change_status(item["id"], "pause")
    service.clock.value += timedelta(hours=25)
    with pytest.raises(Conflict):
        service.change_status(item["id"], "resume")
    service.update(item["id"], {"in": "10m"})
    service.change_status(item["id"], "resume")
    service.clock.value += timedelta(hours=25)
    assert service.trigger(item["id"])["reason"] == "expired"
    assert service.get(item["id"])["status"] == "expired"
    service.change_status(item["id"], "delete")
    with pytest.raises(NotFound):
        service.get(item["id"])
    assert service.history(item["id"])[0]["reason"].startswith("One-time")


def test_concurrent_trigger_is_atomic_and_restart_preserves_run(service):
    schedule = service.create(definition())
    service.clock.value += timedelta(minutes=30)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: service.trigger(schedule["id"]), range(2)))
    fired = [result for result in results if result]
    assert len(fired) == 1
    assert len(service.history(schedule["id"])) == 1
    service.store.recover_interrupted()
    assert service.store.get(fired[0]["run_id"])["status"] == "paused"
    assert service.get(schedule["id"])["status"] == "active"


def test_feishu_owners_remain_isolated_in_scheduled_sessions(service):
    first = service.store.create("设定任务", None, None, channel="feishu")
    second = service.store.create("设定任务", None, None, channel="feishu")
    with service.store.connect() as db:
        db.execute("INSERT INTO feishu_inbox (run_id, app_id, message_id, sender, task) VALUES (?, ?, ?, ?, ?)",
                   (first["id"], "app", "message1", "ou_user1", "设定任务"))
        db.execute("INSERT INTO feishu_inbox (run_id, app_id, message_id, sender, task) VALUES (?, ?, ?, ?, ?)",
                   (second["id"], "app", "message2", "ou_user2", "设定任务"))
    owned = service.create(definition(), first)
    service.create(definition(name="其他用户"), second)
    service.create(definition(name="网页任务"))
    assert [item["id"] for item in service.list(first)] == [owned["id"]]
    with pytest.raises(NotFound):
        service.get(owned["id"], second)
    trigger = service.trigger(owned["id"], manual=True)
    scheduled = service.store.get(trigger["run_id"])
    assert [item["id"] for item in service.list(scheduled)] == [owned["id"]]
    service.store.transition(first["id"], {"queued"}, "completed", output="自己的记录")
    service.store.transition(second["id"], {"queued"}, "completed", output="其他用户的记录")
    web_run = service.store.create("网页记录", None, None)
    service.store.transition(web_run["id"], {"queued"}, "completed", output="网页用户的记录")
    history = HistorySearch(service.store).recent(scheduled["session_id"], include_global=True,
                                                  current_run_id=scheduled["id"])
    assert {item["run_id"] for item in history} == {first["id"]}


@pytest.mark.asyncio
@pytest.mark.parametrize("approval_mode", ["auto", "allow", None])
async def test_agent_create_in_automatic_modes_needs_no_approval(tmp_path, approval_mode):
    command = "harness schedule create --name '日报' --task '整理日报' --cron '0 9 * * *'"
    app = create_app(Settings(data_dir=tmp_path, api_token="token"),
                     worker_manager=RecordingWorker(), llm=CommandModel(command))
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver", headers={"Authorization": "Bearer token"}
    ) as client:
        assert (await client.get("/v1/schedules", headers={"Authorization": ""})).status_code == 401
        run = (await client.post("/v1/runs", json={"task": "每天帮我整理日报", "route_by_tool": True,
                                                  "approval_mode": approval_mode})).raise_for_status().json()
        completed = await wait_for_run(client, run["id"], "completed")
        assert completed["status"] == "completed"
        events = (await client.get(f"/v1/runs/{run['id']}/events")).raise_for_status().json()
        assert not any(event["type"] == "approval_requested" for event in events)
        assert any(event["type"] == "tool_call" and event["data"].get("schedule_command") for event in events)
        schedules = (await client.get("/v1/schedules")).json()
        assert len(schedules) == 1
        assert schedules[0]["session_id"] != run["session_id"]
        assert schedules[0]["timezone"] == "Asia/Shanghai"
        updated = await client.patch(f"/v1/schedules/{schedules[0]['id']}", json={"name": "新日报"})
        assert updated.raise_for_status().json()["name"] == "新日报"
        preview = await client.post("/v1/schedules/preview", json={"every": "1h"})
        assert len(preview.raise_for_status().json()["times"]) == 5


@pytest.mark.asyncio
async def test_background_scheduler_starts_and_completes_real_run(tmp_path):
    app = create_app(Settings(data_dir=tmp_path, api_token="token"),
                     worker_manager=RecordingWorker(), llm=CommandModel("harness schedule list"))
    clock = Clock()
    app.state.schedules.clock = clock
    app.state.schedule_jobs.poll_seconds = 0.02
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver", headers={"Authorization": "Bearer token"}
    ) as client:
        item = (await client.post("/v1/schedules", json=definition())).raise_for_status().json()
        clock.value += timedelta(minutes=30)
        async with asyncio.timeout(5):
            while not (history := (await client.get(f"/v1/schedules/{item['id']}/history")).json()):
                await asyncio.sleep(0.02)
        finished = await wait_for_run(client, history[0]["run_id"], "completed")
        assert finished["status"] == "completed"
        assert finished["session_id"] == item["session_id"]
        assert history[0]["trigger_type"] == "scheduled"


@pytest.mark.asyncio
@pytest.mark.parametrize("approved", [True, False])
async def test_manual_mode_confirms_schedule_create(tmp_path, approved):
    command = "harness schedule create --name '检查' --task '检查状态' --every 1h"
    app = create_app(Settings(data_dir=tmp_path, api_token="token"),
                     worker_manager=RecordingWorker(), llm=CommandModel(command))
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver", headers={"Authorization": "Bearer token"}
    ) as client:
        run = (await client.post("/v1/runs", json={"task": "每小时检查", "route_by_tool": True,
                                                  "approval_mode": "manual"})).raise_for_status().json()
        waiting = await wait_for_run(client, run["id"], "awaiting_approval")
        assert waiting["status"] == "awaiting_approval"
        (await client.post(f"/v1/runs/{run['id']}/approve", json={"call_id": waiting["approval"]["call_id"], "approved": approved})).raise_for_status()
        assert (await wait_for_run(client, run["id"], "completed"))["status"] == "completed"
        assert len((await client.get("/v1/schedules")).json()) == int(approved)


@pytest.mark.asyncio
async def test_feishu_agent_creates_schedule_in_auto_mode(tmp_path):
    command = "harness schedule create --name '检查' --task '检查状态' --every 1h"
    app = create_app(Settings(data_dir=tmp_path, api_token="token"),
                     worker_manager=RecordingWorker(), llm=CommandModel(command))
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver", headers={"Authorization": "Bearer token"}
    ) as client:
        run = app.state.store.create("每小时检查", None, None, "auto", route_by_tool=True, channel="feishu")
        with app.state.store.connect() as db:
            db.execute("INSERT INTO feishu_inbox (run_id, app_id, message_id, sender, task) VALUES (?, ?, ?, ?, ?)",
                       (run["id"], "app", "message", "ou_sender", run["task"]))
        app.state.schedules.agent.schedule(run["id"])
        assert (await wait_for_run(client, run["id"], "completed"))["status"] == "completed"
        schedules = app.state.schedules.list(run)
        assert len(schedules) == 1
        assert schedules[0]["owner_type"] == "feishu"


@pytest.mark.asyncio
async def test_schedule_create_continues_when_approval_mode_changes(tmp_path):
    command = "harness schedule create --name '检查' --task '检查状态' --every 1h"
    app = create_app(Settings(data_dir=tmp_path, api_token="token"),
                     worker_manager=RecordingWorker(), llm=CommandModel(command))
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver", headers={"Authorization": "Bearer token"}
    ) as client:
        run = (await client.post("/v1/runs", json={"task": "每小时检查", "route_by_tool": True,
                                                  "approval_mode": "manual"})).raise_for_status().json()
        assert (await wait_for_run(client, run["id"], "awaiting_approval"))["status"] == "awaiting_approval"
        (await client.patch(f"/v1/runs/{run['id']}/approval-mode", json={"approval_mode": "auto"})).raise_for_status()
        assert (await wait_for_run(client, run["id"], "completed"))["status"] == "completed"
        assert len((await client.get("/v1/schedules")).raise_for_status().json()) == 1


@pytest.mark.asyncio
async def test_restart_releases_previous_automatic_create_approval(tmp_path):
    command = "harness schedule create --name '检查' --task '检查状态' --every 1h"
    app = create_app(Settings(data_dir=tmp_path, api_token="token"),
                     worker_manager=RecordingWorker(), llm=CommandModel(command))
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver", headers={"Authorization": "Bearer token"}
    ) as client:
        auto = (await client.post("/v1/runs", json={"task": "定时检查", "route_by_tool": True,
                                                   "approval_mode": "manual"})).raise_for_status().json()
        manual = (await client.post("/v1/runs", json={"task": "定时检查", "route_by_tool": True,
                                                     "approval_mode": "manual"})).raise_for_status().json()
        other = (await client.post("/v1/runs", json={"task": "定时检查", "route_by_tool": True,
                                                    "approval_mode": "manual"})).raise_for_status().json()
        assert (await wait_for_run(client, auto["id"], "awaiting_approval"))["status"] == "awaiting_approval"
        assert (await wait_for_run(client, manual["id"], "awaiting_approval"))["status"] == "awaiting_approval"
        assert (await wait_for_run(client, other["id"], "awaiting_approval"))["status"] == "awaiting_approval"
        # Simulate an approval persisted under the previous unconditional rule.
        with app.state.store.connect() as db:
            pending = json.loads(db.execute("SELECT approval FROM runs WHERE id=?", (auto["id"],)).fetchone()[0])
            pending["reason"] = "定时任务会在后台执行，请确认本次变更。"
            db.execute("UPDATE runs SET approval_mode='auto', approval=? WHERE id=?", (json.dumps(pending), auto["id"]))
            db.execute("UPDATE runs SET approval_mode='auto' WHERE id=?", (other["id"],))

    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver", headers={"Authorization": "Bearer token"}
    ) as client:
        assert (await wait_for_run(client, auto["id"], "completed"))["status"] == "completed"
        assert (await client.get(f"/v1/runs/{manual['id']}")).json()["status"] == "awaiting_approval"
        assert (await client.get(f"/v1/runs/{other['id']}")).json()["status"] == "awaiting_approval"
        assert len((await client.get("/v1/schedules")).json()) == 1
        events = (await client.get(f"/v1/runs/{auto['id']}/events")).json()
        assert any(event["type"] == "schedule_approval_released" for event in events)


@pytest.mark.asyncio
@pytest.mark.parametrize("approval_mode", ["auto", "allow", None])
@pytest.mark.parametrize("action", ["update", "pause", "resume", "run", "delete"])
async def test_all_schedule_mutations_need_no_approval_in_automatic_modes(tmp_path, approval_mode, action):
    model = CommandModel("")
    app = create_app(Settings(data_dir=tmp_path, api_token="token"), worker_manager=RecordingWorker(), llm=model)
    item = app.state.schedules.create(definition())
    if action == "resume":
        app.state.schedules.change_status(item["id"], "pause")
    command = (f"harness schedule update {item['id']} --name '更新后'"
               if action == "update" else f"harness schedule {action} {item['id']}")
    model.command = command
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver", headers={"Authorization": "Bearer token"}
    ) as client:
        run = (await client.post("/v1/runs", json={"task": f"执行 {action}", "route_by_tool": True,
                                                  "approval_mode": approval_mode})).raise_for_status().json()
        completed = await wait_for_run(client, run["id"], "completed")
        assert completed["status"] == "completed"
        events = (await client.get(f"/v1/runs/{run['id']}/events")).raise_for_status().json()
        assert not any(event["type"] == "approval_requested" for event in events)
        if action == "delete":
            assert (await client.get(f"/v1/schedules/{item['id']}")).status_code == 404
        elif action == "pause":
            assert (await client.get(f"/v1/schedules/{item['id']}")).json()["status"] == "paused"
        elif action == "resume":
            assert (await client.get(f"/v1/schedules/{item['id']}")).json()["status"] == "active"
        elif action == "update":
            assert (await client.get(f"/v1/schedules/{item['id']}")).json()["name"] == "更新后"
        elif action == "run":
            assert len((await client.get(f"/v1/schedules/{item['id']}/history")).json()) == 1


@pytest.mark.asyncio
async def test_restart_releases_previous_automatic_delete_approval(tmp_path):
    model = CommandModel("")
    app = create_app(Settings(data_dir=tmp_path, api_token="token"), worker_manager=RecordingWorker(), llm=model)
    item = app.state.schedules.create(definition())
    model.command = f"harness schedule delete {item['id']}"
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver", headers={"Authorization": "Bearer token"}
    ) as client:
        run = (await client.post("/v1/runs", json={"task": "删除定时任务", "route_by_tool": True,
                                                  "approval_mode": "manual"})).raise_for_status().json()
        assert (await wait_for_run(client, run["id"], "awaiting_approval"))["status"] == "awaiting_approval"
        with app.state.store.connect() as db:
            pending = json.loads(db.execute("SELECT approval FROM runs WHERE id=?", (run["id"],)).fetchone()[0])
            pending["reason"] = "定时任务会在后台执行，请确认本次变更。"
            db.execute("UPDATE runs SET approval_mode='auto', approval=? WHERE id=?", (json.dumps(pending), run["id"]))

    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver", headers={"Authorization": "Bearer token"}
    ) as client:
        assert (await wait_for_run(client, run["id"], "completed"))["status"] == "completed"
        assert (await client.get(f"/v1/schedules/{item['id']}")).status_code == 404
        events = (await client.get(f"/v1/runs/{run['id']}/events")).json()
        assert any(event["type"] == "schedule_approval_released" for event in events)


@pytest.mark.asyncio
async def test_agent_can_list_without_worker_and_cannot_elevate(service):
    source = service.store.create("创建定时任务", None, None, "auto")
    source["channel"] = "web"
    with pytest.raises(ScheduleError):
        service.create(definition(approval_mode="allow"), source)
    item = service.create(definition())
    triggered = service.trigger(item["id"], manual=True)
    scheduled_run = service.store.get(triggered["run_id"])
    with pytest.raises(ScheduleError):
        service.create(definition(), scheduled_run)
    with pytest.raises(ScheduleError):
        service.trigger(item["id"], manual=True, run=scheduled_run)
