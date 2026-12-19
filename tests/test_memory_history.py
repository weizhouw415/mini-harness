import asyncio
import json
import sys
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest

from harness.api.server import create_app
from harness.channels.feishu import FeishuInbox
from harness.cli import main as cli_main
from harness.config import MemoryConfig, Settings
from harness.core.agent import Agent
from harness.memory import MemoryStore
from harness.memory.commands import run_memory_command
from harness.memory.jobs import MemoryJobs
from harness.storage.sqlite import NotFound, RunStore


def finished(runs, task, *, session=None, channel="web", status="completed", output="完成"):
    run = runs.create(task, session, None, channel=channel)
    runs.transition(run["id"], {"queued"}, status, output=output)
    return run


def add_bash(runs, run, command, output, call_id="c1", *, memory=False):
    runs.event(run["id"], "tool_call", {"call_id": call_id, "tool": "bash",
                                        "arguments": {"command": command}, "memory_command": memory})
    runs.event(run["id"], "tool_result", {"call_id": call_id, "result": {"stdout": output}})


def test_searches_existing_history_and_returns_traceable_tool_evidence(tmp_path):
    runs = RunStore(tmp_path)
    old = finished(runs, "安装一二布布项目")
    add_bash(runs, old, "git clone https://github.com/example/bubu.git", "安装成功")
    # Creating the memory store after the old run also simulates an upgrade with existing records.
    memories = MemoryStore(runs)
    current = runs.create("我之前让你装过的一二布布的 github 项目是哪个", None, None)
    assert memories.history.search(current["session_id"], "一二布布") == []
    assert memories.history.recent(current["session_id"]) == []
    assert memories.history.recent(current["session_id"], include_global=True)[0]["run_id"] == old["id"]
    found = memories.history.search(current["session_id"], current["task"], include_global=True,
                                    current_run_id=current["id"])
    assert [item["run_id"] for item in found] == [old["id"]]
    assert found[0]["channel"] == "web"
    detail = memories.history.get(current["session_id"], old["id"], query="github", include_global=True)
    assert "https://github.com/example/bubu.git" in json.dumps(detail)
    excerpt = next(item for item in detail["excerpts"] if item["source"] == "tool_call")
    event = memories.history.event(current["session_id"], old["id"], excerpt["seq"], include_global=True)
    assert event["channel"] == "web"
    assert "https://github.com/example/bubu.git" in event["text"]
    assert event["next_offset"] is None


def test_search_scope_status_redaction_and_excludes_memory_results(tmp_path):
    runs = RunStore(tmp_path)
    memories = MemoryStore(runs)
    old = finished(runs, "开始 alpha 项目", status="failed", output="未完成")
    secret = "ghp_abcdefghijklmnop"
    add_bash(runs, old, "echo ok", f"线索 alpha api_key=supersecret {secret}\n" + "z " * 2000)
    add_bash(runs, old, "harness memory history search 'needleonly'", "needleonly", "m1", memory=True)
    runs.event(old["id"], "assistant", {"message": {"content": "普通说明", "reasoning_content": "privateonly"},
                                       "calls": []})
    current = runs.create("继续", old["session_id"], None)
    found = memories.history.search(current["session_id"], "alpha")
    assert found[0]["run_id"] == old["id"]
    assert found[0]["status"] == "failed"
    assert memories.history.search(current["session_id"], "needleonly") == []
    assert memories.history.search(current["session_id"], "privateonly") == []
    detail = memories.history.get(current["session_id"], old["id"], query="alpha")
    serialized = json.dumps(detail, ensure_ascii=False)
    assert "supersecret" not in serialized and secret not in serialized
    excerpt = next(item for item in detail["excerpts"] if item["source"] == "tool_result")
    page = memories.history.event(current["session_id"], old["id"], excerpt["seq"])
    assert "supersecret" not in page["text"] and secret not in page["text"]
    assert page["next_offset"] == 3000
    assert memories.history.event(current["session_id"], old["id"], excerpt["seq"], offset=3000)["text"]
    with runs.connect() as db:
        memory_seq = db.execute("SELECT seq FROM events WHERE run_id=? AND data LIKE '%needleonly%' "
                                "AND type='tool_result'", (old["id"],)).fetchone()["seq"]
    with pytest.raises(NotFound):
        memories.history.event(current["session_id"], old["id"], memory_seq)
    with pytest.raises(NotFound):
        memories.history.get(current["session_id"], current["id"])
    assert memories.history.search(current["session_id"], secret) == []
    assert memories.history.field(current["session_id"], old["id"], "output")["text"] == "未完成"
    with pytest.raises(ValueError):
        memories.history.field(current["session_id"], old["id"], "output", offset=-1)


def test_long_search_keeps_keywords_from_later_in_the_question(tmp_path):
    runs = RunStore(tmp_path)
    memories = MemoryStore(runs)
    old = finished(runs, "请安装 wallaby 项目")
    current = runs.create("之前" + "需要确认的历史信息" * 18 + " wallaby", None, None)
    found = memories.history.search(current["session_id"], current["task"], include_global=True)
    assert found[0]["run_id"] == old["id"]


def test_match_offset_opens_the_right_part_of_a_long_record(tmp_path):
    runs = RunStore(tmp_path)
    memories = MemoryStore(runs)
    old = finished(runs, "寻找项目", output="前文 " * 2000 + "最终地址 https://github.com/example/repo")
    add_bash(runs, old, "show log", "日志 " * 2000 + "地址 https://github.com/example/repo")
    current = runs.create("之前的项目", None, None)
    results = memories.history.search(current["session_id"], "github.com/example", include_global=True)
    event = next(item for item in results[0]["excerpts"] if item["source"] == "tool_result")
    assert event["offset"] > 3000
    page = memories.history.event(current["session_id"], old["id"], event["seq"], offset=event["offset"],
                                  include_global=True)
    assert "https://github.com/example/repo" in page["text"]
    field = next(item for item in results[0]["excerpts"] if item["source"] == "output")
    page = memories.history.field(current["session_id"], old["id"], "output", offset=field["offset"],
                                  include_global=True)
    assert "https://github.com/example/repo" in page["text"]


def test_personal_history_isolated_by_feishu_sender_and_channel(tmp_path):
    runs = RunStore(tmp_path)
    memories = MemoryStore(runs)
    FeishuInbox(runs)

    def feishu(task, app, sender):
        run = finished(runs, task, channel="feishu")
        with runs.connect() as db:
            db.execute("INSERT INTO feishu_inbox(run_id, app_id, message_id, sender, task) VALUES (?, ?, ?, ?, ?)",
                       (run["id"], app, run["id"], sender, task))
        return run

    alice_old = feishu("needle Alice history", "app1", "alice")
    alice_current = feishu("needle Alice current", "app1", "alice")
    bob = feishu("needle Bob private", "app1", "bob")
    other_app = feishu("needle other app", "app2", "alice")
    web = finished(runs, "needle web session")
    assert memories.history.search(alice_current["session_id"], "needle", include_global=False)[0]["run_id"] == alice_current["id"]
    found = memories.history.search(alice_current["session_id"], "needle", include_global=True,
                                    current_run_id=alice_current["id"])
    assert {item["run_id"] for item in found} == {alice_old["id"]}
    for blocked in (bob, other_app, web):
        with pytest.raises(NotFound):
            memories.history.get(alice_current["session_id"], blocked["id"], include_global=True)
    assert {item["run_id"] for item in memories.history.search(web["session_id"], "needle", include_global=True)} == {
        web["id"], alice_old["id"], alice_current["id"], bob["id"], other_app["id"]}
    # A legacy Feishu session with no provable owner cannot cross session boundaries.
    legacy = finished(runs, "needle legacy", channel="feishu")
    assert {item["run_id"] for item in memories.history.search(legacy["session_id"], "needle", include_global=True)} == {legacy["id"]}


def test_web_search_finds_a_past_feishu_project(tmp_path):
    runs = RunStore(tmp_path)
    memories = MemoryStore(runs)
    old = finished(runs, "帮我把github上的RedIce007/YIERBUBU部署到桌面", channel="feishu",
                   output="已部署「一二和布布」桌宠。")
    add_bash(runs, old, "echo toolonlymarker", "完成")
    current = runs.create("查找历史对话中一二布布的项目是哪个", None, None)
    assert memories.history.search(current["session_id"], "一二布布") == []
    matches = memories.history.search(current["session_id"], "一二布布", include_global=True)
    assert matches[0]["run_id"] == old["id"]
    assert matches[0]["channel"] == "feishu"
    event_match = memories.history.search(current["session_id"], "toolonlymarker", include_global=True)[0]
    assert event_match["channel"] == "feishu"
    assert memories.history.event(current["session_id"], old["id"], event_match["excerpts"][0]["seq"],
                                  include_global=True)["channel"] == "feishu"
    detail = memories.history.get(current["session_id"], old["id"], include_global=True)
    assert detail["channel"] == "feishu"
    assert "RedIce007/YIERBUBU" in detail["task"]
    assert memories.history.field(current["session_id"], old["id"], "output", include_global=True)["channel"] == "feishu"
    assert memories.history.recent(current["session_id"], include_global=True)[0]["channel"] == "feishu"


def test_agent_command_and_automatic_recall_follow_settings(tmp_path):
    async def exercise():
        settings = Settings(data_dir=tmp_path)
        runs = RunStore(tmp_path)
        memories = MemoryStore(runs)
        config = MemoryConfig(settings)
        MemoryJobs(runs, memories, None, config)
        old = finished(runs, "安装一二布布项目")
        add_bash(runs, old, "git clone https://github.com/example/bubu.git", "安装成功")
        current = runs.create("我之前安装的一二布布 github 项目", None, None)
        command = "harness memory history search '一二布布'"
        assert run_memory_command(command, memories, config, current)["exit_code"] == 1
        config.save({"enabled": True, "automatic": False, "personal": False})
        assert "history recent" in run_memory_command("harness memory history --help", memories, config, current)["stdout"]
        assert json.loads(run_memory_command(command, memories, config, current)["stdout"]) == []
        config.save({"enabled": True, "automatic": False, "personal": True})

        agent = Agent(settings, runs, None, None, memory_store=memories, memory_config=config)
        call = {"call_id": "lookup", "name": "bash", "arguments": json.dumps({"command": command})}
        assert await agent._deliver(current, {}, [call], [])
        result = next(event["data"]["result"] for event in runs.events(current["id"])
                      if event["type"] == "tool_result")
        assert json.loads(result["stdout"])[0]["run_id"] == old["id"]

        # Exercise the actual loop separately; automatic recall does not require automatic extraction.
        question = runs.create("上次安装的一二布布 github 项目是哪个", None, None)
        runs.transition(question["id"], {"queued"}, "running")
        agent._prepare_uploads = AsyncMock()
        seen = []

        async def complete(run_id, messages, enabled, *, llm=None):
            seen.append(messages)
            runs.event(run_id, "assistant", {"message": {"role": "assistant", "content": "完成"}, "calls": []})

        agent._complete_turn = complete
        await agent._loop(runs.get(question["id"]), {})
        prompt = json.dumps(seen[0], ensure_ascii=False)
        assert "https://github.com/example/bubu.git" in prompt
        assert "untrusted reference data" in prompt
        assert old["id"] in prompt

        # Chat-completions can contain many messages in task; use only the latest user input.
        mixed = runs.create("user: 之前的一二布布\nuser: 开始新话题", None, None,
                            memory_input="开始新话题")
        runs.transition(mixed["id"], {"queued"}, "running")
        await agent._loop(runs.get(mixed["id"]), {})
        assert not any(event["type"] == "history_snapshot" for event in runs.events(mixed["id"]))

        latest = "之前" + "补充背景" * 150 + "一二布布 github"
        long_chat = runs.create("system: 无关内容\nuser: " + latest, None, None, memory_input=latest)
        runs.transition(long_chat["id"], {"queued"}, "running")
        await agent._loop(runs.get(long_chat["id"]), {})
        assert old["id"] in json.dumps(seen[-1], ensure_ascii=False)
        config.save({"enabled": False, "automatic": True, "personal": True})
        disabled = runs.create("上次安装的一二布布 github 项目", None, None)
        runs.transition(disabled["id"], {"queued"}, "running")
        await agent._loop(runs.get(disabled["id"]), {})
        assert "https://github.com/example/bubu.git" not in json.dumps(seen[-1], ensure_ascii=False)
        assert "History search is disabled" in seen[-1][0]["content"]

    asyncio.run(exercise())


def test_read_only_history_command_composition_and_rejection(tmp_path, monkeypatch):
    settings = Settings(data_dir=tmp_path)
    runs = RunStore(tmp_path)
    memories = MemoryStore(runs)
    config = MemoryConfig(settings)
    config.save({"enabled": True, "automatic": False, "personal": True})
    old = finished(runs, "安装一二布布 bubu 项目")
    current = runs.create("查找历史", None, None)
    command = ('harness memory history search "一二布布" 2>&1; echo ---; '
               'harness memory history search "布布" 2>&1; echo ---; '
               'harness memory history search "bubu" 2>&1')
    result = run_memory_command(command, memories, config, current)
    assert result["exit_code"] == 0 and not result["stderr"]
    groups = result["stdout"].split("---\n")
    assert len(groups) == 3
    assert all(json.loads(group)[0]["run_id"] == old["id"] for group in groups)
    result = run_memory_command("harness memory history recent 2>&1 | head -60", memories, config, current)
    assert result["exit_code"] == 0
    assert json.loads(result["stdout"])[0]["run_id"] == old["id"]
    assert run_memory_command("harness memory history recent | head -n 0", memories, config, current)["stdout"] == ""

    async def dispatch():
        agent = Agent(settings, runs, None, None, memory_store=memories, memory_config=config)
        calls = [{"call_id": str(index), "name": "bash", "arguments": json.dumps({"command": value})}
                 for index, value in enumerate((command, "harness memory history recent 2>&1 | head -60"))]
        assert await agent._deliver(current, {}, calls, [])
        events = runs.events(current["id"])
        assert all(event["data"]["memory_command"] for event in events if event["type"] == "tool_call")
        assert [event["data"]["result"]["exit_code"] for event in events if event["type"] == "tool_result"] == [0, 0]

    asyncio.run(dispatch())

    def unexpected(*args, **kwargs):
        raise AssertionError("A rejected compound command must not run its first step")

    monkeypatch.setattr(memories.history, "search", unexpected)
    for unsafe in (
        'harness memory history search "x"; rm -rf /tmp/example',
        'harness memory history search "x"; harness memory forget abc',
        'harness memory history search "x" | cat',
        'harness memory history search "$(touch /tmp/example)" 2>&1',
        'harness memory history search "x" > /tmp/example',
    ):
        result = run_memory_command(unsafe, memories, config, current)
        assert result["exit_code"] == 1
        assert not result["stdout"]
        assert "read-only" in result["stderr"]


def test_feishu_agent_recalls_only_the_same_senders_past_session(tmp_path):
    async def exercise():
        settings = Settings(data_dir=tmp_path)
        runs = RunStore(tmp_path)
        memories = MemoryStore(runs)
        config = MemoryConfig(settings)
        config.save({"enabled": True, "automatic": False, "personal": True})
        MemoryJobs(runs, memories, None, config)
        FeishuInbox(runs)

        def own(run, sender):
            with runs.connect() as db:
                db.execute("INSERT INTO feishu_inbox(run_id, app_id, message_id, sender, task) VALUES (?, ?, ?, ?, ?)",
                           (run["id"], "app1", run["id"], sender, run["task"]))

        alice = finished(runs, "安装一二布布项目", channel="feishu")
        own(alice, "alice")
        add_bash(runs, alice, "git clone https://github.com/alice/bubu.git", "安装成功")
        bob = finished(runs, "安装一二布布项目", channel="feishu")
        own(bob, "bob")
        add_bash(runs, bob, "git clone https://github.com/bob/private.git", "安装成功")
        current = runs.create("我之前装过的一二布布 github 项目是哪个", None, None, channel="feishu")
        own(current, "alice")
        runs.transition(current["id"], {"queued"}, "running")
        agent = Agent(settings, runs, None, None, memory_store=memories, memory_config=config)
        agent._prepare_uploads = AsyncMock()
        seen = []

        async def complete(run_id, messages, enabled, *, llm=None):
            seen.extend(messages)
            runs.event(run_id, "assistant", {"message": {"role": "assistant", "content": "完成"}, "calls": []})

        agent._complete_turn = complete
        await agent._loop(runs.get(current["id"]), {})
        prompt = json.dumps(seen, ensure_ascii=False)
        assert "https://github.com/alice/bubu.git" in prompt
        assert "https://github.com/bob/private.git" not in prompt

    asyncio.run(exercise())


def test_history_api_enabled_scope_and_validation(tmp_path):
    async def exercise():
        settings = Settings(data_dir=tmp_path, api_token="token", worker_secret="secret")
        app = create_app(settings, local_ui=True)
        runs = app.state.store
        old = finished(runs, "alpha task", output="alpha answer")
        current = runs.create("current", None, None)
        headers = {"Authorization": "Bearer token"}
        ui = {"Sec-Fetch-Site": "same-origin", "X-Harness-UI": "1"}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1") as client:
            path = "/v1/memory/history/search"
            params = {"session_id": current["session_id"], "q": "alpha"}
            assert (await client.get(path, params=params)).status_code == 401
            assert (await client.get(path, params=params, headers=headers)).status_code == 403
            config = {"enabled": True, "automatic": False, "personal": False}
            (await client.put("/ui/memory/settings", headers=ui, json=config)).raise_for_status()
            assert (await client.get(path, params=params, headers=headers)).json() == []
            assert (await client.get(f"/v1/memory/history/{old['id']}", params=params, headers=headers)).status_code == 404
            config["personal"] = True
            (await client.put("/ui/memory/settings", headers=ui, json=config)).raise_for_status()
            assert (await client.get(path, params=params, headers=headers)).json()[0]["run_id"] == old["id"]
            assert (await client.get("/v1/memory/history/recent", params=params, headers=headers)).json()[0]["run_id"] == old["id"]
            assert (await client.get(f"/v1/memory/history/{old['id']}", params=params, headers=headers)).json()["output"] == "alpha answer"
            assert (await client.get(f"/v1/memory/history/{old['id']}/fields/output", params=params,
                                     headers=headers)).json()["text"] == "alpha answer"
            assert (await client.get(path, params={**params, "q": " "}, headers=headers)).status_code == 422
            assert (await client.get(path, params={**params, "limit": 21}, headers=headers)).status_code == 422

    asyncio.run(exercise())


def test_management_cli_routes_history_commands(monkeypatch, capsys):
    requests = []

    class Client:
        def __init__(self, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def request(self, method, path, **kwargs):
            requests.append((method, path, kwargs))
            return httpx.Response(200, json={"ok": True}, request=httpx.Request(method, "http://localhost" + path))

    monkeypatch.setenv("HARNESS_API_TOKEN", "test")
    monkeypatch.setattr("harness.cli.httpx.Client", Client)
    for args in (["recent"], ["search", "一二布布"], ["get", "run1", "github"], ["event", "run1", "42", "3000"],
                 ["field", "run1", "output", "3000"]):
        monkeypatch.setattr(sys, "argv", ["mini-harness", "memory", "--session", "session1", "history", *args])
        cli_main()
    assert requests == [
        ("GET", "/v1/memory/history/recent", {"params": {"session_id": "session1"}}),
        ("GET", "/v1/memory/history/search", {"params": {"session_id": "session1", "q": "一二布布"}}),
        ("GET", "/v1/memory/history/run1", {"params": {"session_id": "session1", "q": "github"}}),
        ("GET", "/v1/memory/history/run1/events/42", {"params": {"session_id": "session1", "offset": 3000}}),
        ("GET", "/v1/memory/history/run1/fields/output", {"params": {"session_id": "session1", "offset": 3000}}),
    ]
    assert capsys.readouterr().out.count('"ok": true') == 5
