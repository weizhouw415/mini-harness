import json
from unittest.mock import AsyncMock

import httpx
import pytest

from harness.api.server import create_app
from harness.channels.feishu import FeishuInbox
from harness.config import MemoryConfig, Settings
from harness.core.agent import Agent
from harness.memory.curation import refresh_all
from harness.memory.jobs import MemoryJobs
from harness.memory.owners import WEB_OWNER
from harness.memory.store import MemoryStore
from harness.memory.workspace import load_workspace
from harness.scheduler.service import ScheduleService
from harness.storage.sqlite import NotFound, RunStore


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    monkeypatch.delenv("HARNESS_MEMORY_EMBEDDING_BASE_URL", raising=False)
    runs = RunStore(tmp_path)
    store = MemoryStore(runs)
    settings = Settings(data_dir=tmp_path, api_token="token", worker_secret="secret")
    config = MemoryConfig(settings)
    config.save({"enabled": True, "automatic": True, "personal": True})
    return runs, store, settings, config


def feishu(runs, sender, app="demo"):
    run = runs.create("test", None, None, channel="feishu")
    with runs.connect() as db:
        db.execute("INSERT INTO feishu_inbox(run_id,app_id,message_id,sender,task) VALUES (?,?,?,?,?)",
                   (run["id"], app, run["id"], sender, run["task"]))
    return run


def test_owner_boundaries_cover_web_feishu_and_scheduled_sessions(workspace):
    runs, store, _, _ = workspace
    FeishuInbox(runs)
    service = ScheduleService(runs, None)
    alice = feishu(runs, "ou_alice")
    item = store.remember(alice["session_id"], "name", "Alice", scope="global")
    docs = store.documents
    docs.save(WEB_OWNER, "USER.md", "Private web profile", 1)
    docs.save(WEB_OWNER, "SOUL.md", "Shared personality", 1)
    docs.save(item["scope_id"], "USER.md", "Private Alice profile", 1)
    schedule = service.create({"name": "test", "task": "hello", "every": "1h"}, alice)
    for session in [schedule["session_id"], feishu(runs, "ou_alice")["session_id"]]:
        assert store.get(session, item["id"], include_global=True)["content"] == "Alice"
        context, _ = load_workspace(store, session, "test", personal=True, budget=5000)
        assert context["USER.md"] == "Private Alice profile"
        assert context["SOUL.md"] == "Shared personality"
    for run in [feishu(runs, "ou_bob"), feishu(runs, "ou_alice", "other"),
                runs.create("test", None, None, channel="feishu"), runs.create("test", None, None)]:
        session = run["session_id"]
        assert not store.search(session, "Alice", include_global=True)
        for operation in (store.get, store.forget, store.source):
            with pytest.raises(NotFound):
                operation(session, item["id"], include_global=True)
        context, _ = load_workspace(store, session, "test", personal=True, budget=5000)
        assert "Alice" not in str(context)
        assert ("Private web profile" in str(context)) == (run["channel"] == "web")


def test_upgrade_moves_only_single_owner_evidence(workspace):
    runs, store, _, _ = workspace
    FeishuInbox(runs)
    alice, bob = feishu(runs, "ou_alice"), feishu(runs, "ou_bob")
    web = runs.create("new", None, None)
    for key in ("personal", "mixed"):
        item = store.remember(web["session_id"], key, key, scope="global")
        with runs.connect() as db:
            for source in ([alice] if key == "personal" else [alice, bob]):
                db.execute("INSERT INTO memory_evidence VALUES(?,?,?)", (item["id"], source["id"], item["created_at"]))
    with runs.connect() as db:
        db.execute("DELETE FROM memory_migrations")
    for _ in range(2):
        migrated = MemoryStore(runs)
        for run, expected in [(alice, ["personal"]), (bob, []), (web, ["mixed"])]:
            assert [m["content"] for m in migrated.search(run["session_id"], include_global=True)] == expected


async def test_agent_context_scope_budgets_and_dedup(workspace):
    runs, store, settings, config = workspace
    docs = store.documents
    docs.save(WEB_OWNER, "SOUL.md", "语气平和" * 500, 1)
    docs.save(WEB_OWNER, "USER.md", "常用语言是中文", 1)
    docs.save(WEB_OWNER, "TOOLS.md", "专用工具", 1)
    docs.save(WEB_OWNER, "memory/2025-03-21.md", "日记摘录", 0)
    MemoryJobs(runs, store, None, config)
    agent = Agent(settings, runs, None, None, memory_store=store, memory_config=config)
    agent._prepare_uploads = AsyncMock()
    agent._collect_skill_candidates = AsyncMock(return_value=None)
    seen = []

    async def capture(run_id, messages, enabled, *, llm):
        seen.append(messages)
        runs.event(run_id, "assistant", {"message": {"role": "assistant", "content": "OK"}, "calls": []})

    agent._complete_turn = capture

    async def request(task):
        run = runs.create(task, None, None)
        store.remember(run["session_id"], "language", "常用语言是中文")
        runs.transition(run["id"], {"queued"}, "running")
        await agent._loop(runs.get(run["id"]), {})
        assert seen[-1][-1]["content"] == task
        assert "语气平和" not in seen[-1][0]["content"]
        return str(seen[-1])

    basic = await request("你好")
    assert basic.count("常用语言是中文") == 1
    assert "日记摘录" not in basic and "专用工具" not in basic
    assert 1 <= basic.count("语气平和") <= 125
    assert all(name in basic for name in ("SOUL.md", "IDENTITY.md", "AGENTS.md", "USER.md", "MEMORY.md"))
    specific = await request("继续昨天的部署")
    assert "日记摘录" in specific and "专用工具" in specific
    config.save({"enabled": True, "automatic": True, "personal": False})
    limited = await request("继续昨天的部署")
    assert "语气平和" in limited and "日记摘录" not in limited and "专用工具" not in limited
    config.save({"enabled": False, "automatic": True, "personal": True})
    disabled = await request("继续昨天的部署")
    assert "语气平和" not in disabled and "常用语言是中文" not in disabled


async def test_extraction_projects_evidence_and_respects_edits_and_forget(workspace):
    runs, store, _, config = workspace
    candidates = [{"key": "style", "kind": "preference", "content": "喜欢蓝色"},
                  {"key": "tool.editor", "kind": "fact", "content": "使用本地编辑器"},
                  {"key": "project", "kind": "project", "content": "完成测试计划"},
                  {"key": "trip", "kind": "short_term", "content": "下周去东京", "expires_in_days": 2}]
    model = AsyncMock()
    model.complete.return_value = {"content": json.dumps({"memories": candidates})}
    jobs = MemoryJobs(runs, store, model, config)
    run = runs.create("task", None, None, memory_input="task")
    runs.transition(run["id"], {"queued"}, "completed", output="answer", memory_extract=True)
    await jobs._process(jobs._claim(True))
    docs = store.documents
    name = docs.list(WEB_OWNER)[-1]
    assert name.startswith("memory/")
    assert "完成测试计划" in docs.read(WEB_OWNER, "MEMORY.md")["content"]
    assert "使用本地编辑器" in docs.read(WEB_OWNER, "TOOLS.md")["content"]
    diary = docs.read(WEB_OWNER, name)
    assert "喜欢蓝色" in diary["content"] and "东京" not in diary["content"]
    user = docs.read(WEB_OWNER, "USER.md")
    identifier = next(iter(user["generated"]))
    assert store.source(run["session_id"], identifier, include_global=True)[0]["run_id"] == run["id"]
    docs.save(WEB_OWNER, "USER.md", "手动选择红色", user["version"])
    refresh_all(runs, docs)
    data, excluded = load_workspace(store, run["session_id"], "昨天", personal=True, budget=5000)
    assert data["USER.md"] == "手动选择红色" and "喜欢蓝色" not in str(data) and identifier in excluded
    store.forget(run["session_id"], identifier, include_global=True)
    assert docs.read(WEB_OWNER, "USER.md")["content"] == "手动选择红色"
    assert "喜欢蓝色" not in docs.read(WEB_OWNER, name, version=diary["version"])["content"]


async def test_dream_conflict_and_tool_selection_are_version_scoped(workspace):
    runs, store, _, config = workspace
    run = runs.create("task", None, None)
    session = run["session_id"]
    a, b, tool = [store.remember(session, key, value, kind="fact", scope="global", source_run_id=run["id"])
                  for key, value in [("first", "现居甲地"), ("second", "现居乙地"), ("system", "本机使用 Linux")]]
    model = AsyncMock()
    model.complete.return_value = {"content": json.dumps({
        "merges": [{"keep_id": a["id"], "remove_id": b["id"]}],
        "conflicts": [[a["id"], b["id"]], [tool["id"], "outside"]],
        "tool_ids": [tool["id"], "outside"]})}
    jobs = MemoryJobs(runs, store, model, config)
    jobs._enqueue_dream()
    await jobs._process(jobs._claim(True))
    data, excluded = load_workspace(store, session, "部署", personal=True, budget=5000)
    assert "现居" not in str(data) and {a["id"], b["id"]} <= excluded
    assert "本机使用 Linux" in data["TOOLS.md"]
    assert len(store.search(session, include_global=True)) == 3
    store.remember(session, "first", "曾经居住甲地", kind="fact", scope="global")
    refresh_all(runs, store.documents)
    data, _ = load_workspace(store, session, "部署", personal=True, budget=5000)
    assert "曾经居住甲地" in data["USER.md"] and "现居乙地" in data["USER.md"]


async def test_document_api_loopback_concurrency_and_history(workspace):
    _, _, settings, _ = workspace
    app = create_app(settings, local_ui=True)
    path = "/ui/memory/documents"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
        assert (await client.get(path, headers={"Authorization": "Bearer token"})).status_code == 403
        client.headers.update({"x-harness-ui": "1", "sec-fetch-site": "same-origin"})
        assert "USER.md" in (await client.get(path)).json()
        url = path + "/USER.md"
        assert (await client.get(url, headers={"X-Forwarded-For": "127.0.0.1"})).status_code == 403
        body = {"content": "新画像", "expected_version": 1}
        saved = (await client.put(url, json=body)).raise_for_status()
        assert saved.headers["cache-control"] == "no-store"
        assert saved.json()["versions"][0]["version"] == 2
        assert (await client.put(url, json=body)).status_code == 409
        assert (await client.put(url, json={**body, "reset": True})).status_code == 422
        assert (await client.put(url, json={"expected_version": 2, "reset": True})).json()["version"] == 3
        assert (await client.get(url + "?version=2")).json()["content"] == "新画像"
        restored = await client.put(url, json={"expected_version": 3, "restore_version": 2})
        assert restored.json()["content"] == "新画像"
        assert (await client.get(path + "/owners/abc/USER.md")).status_code == 422


def test_explicit_save_syncs_when_automatic_enabled_only(workspace):
    runs, _, _, config = workspace
    store = MemoryStore(runs, config)
    session = runs.create_session("web")
    item = store.remember(session, "color", "最喜欢蓝色", scope="global")
    docs = store.documents
    assert item["id"] in docs.read(WEB_OWNER, "USER.md")["generated"]
    config.save({"enabled": True, "automatic": False, "personal": True})
    store.remember(session, "color", "最喜欢红色", scope="global")
    # Even when refreshing the file is disabled, stale facts cannot be injected.
    data, excluded = load_workspace(store, session, "你好", personal=True, budget=5000)
    assert "蓝色" not in str(data)
    assert item["id"] not in excluded
    store.forget(session, item["id"], include_global=True)
    assert "蓝色" not in docs.read(WEB_OWNER, "USER.md")["content"]
