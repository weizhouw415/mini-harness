from functools import partial
import json

import httpx
import pytest

from harness.memory import MemoryStore
from harness.memory.recall import recall
from harness.storage.sqlite import RunStore


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.delenv("HARNESS_MEMORY_EMBEDDING_BASE_URL", raising=False)
    monkeypatch.delenv("HARNESS_MEMORY_EMBEDDING_MODEL", raising=False)
    runs = RunStore(tmp_path)
    run = runs.create("请求", None, None)
    return MemoryStore(runs), run["session_id"], run["id"]


def embeddings(monkeypatch, handler):
    monkeypatch.setenv("HARNESS_MEMORY_EMBEDDING_BASE_URL", "http://localhost:8080/v1/")
    monkeypatch.setenv("HARNESS_MEMORY_EMBEDDING_MODEL", "vectors")
    monkeypatch.setenv("HARNESS_MEMORY_EMBEDDING_API_KEY", "example")
    monkeypatch.setattr(httpx, "AsyncClient", partial(httpx.AsyncClient, transport=httpx.MockTransport(handler)))


async def test_local_ranking_balances_categories_and_uses_recent_session_frequency(setup, monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("Embeddings must be explicitly configured")
    monkeypatch.setattr(httpx, "AsyncClient", unexpected)
    store, session, run_id = setup
    used = store.remember(session, "used", "喜欢网页设计", kind="project")
    store.remember(session, "recent", "喜欢网页设计", kind="project")
    episode = store.remember(session, "last", "喜欢网页设计", kind="episode")
    store.remember(session, "unrelated", "喜欢跑步", kind="fact")
    assert [item["memory_key"] for item in await recall(store, session, "网页设计", limit=2)] == ["recent", "last"]
    store.runs.event(run_id, "memory_snapshot", {"ids": [used["id"]]})
    assert [item["id"] for item in await recall(store, session, "网页设计", limit=2)] == [used["id"], episode["id"]]
    with store.runs.connect() as db:
        db.execute("UPDATE memories SET updated_at='2020-01-01T00:00:00+00:00' WHERE id=?", (used["id"],))
    assert (await recall(store, session, "网页设计", limit=1))[0]["memory_key"] == "recent"


async def test_backfill_only_preferences_and_exclude_document_sources(setup):
    store, session, _ = setup
    for i in range(4):
        store.remember(session, f"pref{i}", f"中文 {i}")
    source = store.remember(session, "doc", "网页设计", kind="fact")
    store.remember(session, "other", "上次画图", kind="episode")
    matches = await recall(store, session, "网页设计", exclude_ids={source["id"]})
    assert [m["kind"] for m in matches] == ["preference"] * 3
    assert (await recall(store, session, "网页设计", limit=1))[0]["id"] == source["id"]
    # An English article or a short function word in a key cannot justify a match.
    store.remember(session, "last.history", "旧任务", kind="episode")
    assert [m["kind"] for m in await recall(store, session, "What is a triangle?")] == ["preference"] * 3


async def test_semantic_scope_cache_updates_and_forget(setup, monkeypatch):
    store, session, _ = setup
    related = store.remember(session, "design", "喜欢简洁风格", kind="fact")
    store.remember(session, "other", "准备演讲", kind="episode")
    ignored = store.remember(session, "doc", "文档内已有", kind="project")
    store.remember(session, "private", "个人画像", scope="global")
    other = store.runs.create_session("feishu")
    store.remember(other, "private", "其他人的画像", scope="global")
    store.remember(other, "chat", "其他会话")
    calls = []

    def predict(request):
        payload = json.loads(request.content)
        assert str(request.url) == "http://localhost:8080/v1/embeddings"
        assert request.headers["Authorization"] == "Bearer example"
        assert payload["model"] == "vectors"
        texts = payload["input"]
        calls.append(texts)
        # Return out of order so a positional zip would pick the wrong memory.
        rows = [{"index": index, "embedding": [10, 0] if not index or "design" in text else [0, 7]}
                for index, text in enumerate(texts)]
        return httpx.Response(200, json={"data": rows[::-1]})

    embeddings(monkeypatch, predict)
    query = "别说太多废话"
    result = await recall(store, session, query, exclude_ids={ignored["id"]})
    assert [m["id"] for m in result] == [related["id"]]
    assert set(calls[0]) == {query, "design\n喜欢简洁风格", "other\n准备演讲"}
    await recall(store, session, query, exclude_ids={ignored["id"]})
    assert calls[1] == [query]
    store.remember(session, "design", "直接回答", kind="fact")
    await recall(store, session, query, include_global=True, exclude_ids={ignored["id"]})
    assert set(calls[2]) == {query, "design\n直接回答", "private\n个人画像"}
    store.forget(session, related["id"])
    with store.runs.connect() as db:
        assert db.execute("SELECT count(*) FROM memory_embeddings WHERE memory_id=?", (related["id"],)).fetchone()[0] == 0


@pytest.mark.parametrize("response", [
    httpx.Response(302, headers={"Location": "https://other.invalid/"}),
    httpx.Response(503),
    httpx.Response(200, json={"data": [{"index": 0, "embedding": [0, 0]}]}),
    httpx.Response(200, json={"data": []}),
])
async def test_invalid_embedding_falls_back_and_credentials_never_sent(setup, monkeypatch, response):
    store, session, _ = setup
    result = store.remember(session, "travel", "北京旅游", kind="project")
    calls = []

    def handle(request):
        calls.append(request.url)
        return response
    embeddings(monkeypatch, handle)
    assert await recall(store, session, "北京") == [result]
    await recall(store, session, "密码是12345")
    await recall(store, session, "hello " * 50 + "token=abcdef " + "world " * 50)
    assert len(calls) == 1


def test_embedding_settings_server_only_in_local_and_compose(tmp_path):
    from pathlib import Path

    import yaml

    from harness.local import _load_local_config, _worker_environment

    settings = {"HARNESS_MEMORY_EMBEDDING_BASE_URL": "http://localhost:8080/v1",
                "HARNESS_MEMORY_EMBEDDING_MODEL": "vectors", "HARNESS_MEMORY_EMBEDDING_API_KEY": "example"}
    config = tmp_path / "local.env"
    config.write_text("\n".join(f"{k}={v}" for k, v in settings.items()), encoding="utf-8")
    server = {"HARNESS_API_TOKEN": "server", "HARNESS_WORKER_SECRET": "worker",
              "HARNESS_SKILLS_DIR": str(tmp_path), "HARNESS_MEMORY_EMBEDDING_MODEL": "override"}
    _load_local_config(config, server)
    worker = _worker_environment(server)
    assert server["HARNESS_MEMORY_EMBEDDING_API_KEY"] == "example"
    assert server["HARNESS_MEMORY_EMBEDDING_MODEL"] == "override"
    assert worker["MINI_WORKER_SECRET"] == "worker"
    assert not settings.keys() & worker.keys()

    compose = Path(__file__).resolve().parents[1] / "compose.yaml"
    services = yaml.safe_load(compose.read_text(encoding="utf-8"))["services"]
    for name, service in services.items():
        keys = service["environment"].keys()
        if name == "server":
            assert settings.keys() <= keys
        else:
            assert not settings.keys() & keys
