"""Model defaults, Feishu session overrides and the personal plan authorization boundary."""
import json
from unittest.mock import Mock

import httpx
import pytest

from harness import cli
from harness.api.server import create_app
from harness.config import ModelConfig, Settings
from harness.siwc import Accounts, _write
from tests.harness_support import eventually, wait_for_run
from tests.test_feishu import ALLOWED, CONFIG, SETTINGS_URL, BrowserWorker, FakeFeishuTransport, FeishuModel
from tests.test_siwc import CLIENT, LOCAL, MODEL, PROFILE, mock_openai, reply, seed

AUTH = {"Authorization": "Bearer local-token"}
ROOT = "http://127.0.0.1"
BIND = f"/ui/chatgpt/accounts/{PROFILE}/feishu"
BINDING = {"app_id": CONFIG["app_id"], "open_id": ALLOWED[0], "model": MODEL["slug"]}


def fixture(tmp_path):
    settings = Settings(data_dir=tmp_path, api_token="local-token", worker_secret="w")
    config = ModelConfig(settings)
    config.create("Alpha", "first", "https://first.invalid", "private-key-A", ["first", "same"])
    config.create("Beta", "second", "https://second.invalid", "private-key-B", ["second", "same"])
    accounts = seed(tmp_path)
    data = accounts.account(PROFILE)
    data["models"].append({"slug": "another", "display_name": "Another"})
    _write(accounts.path(PROFILE), data)
    return settings


async def test_global_selection_is_authenticated_atomic_and_survives_restart(tmp_path):
    settings = fixture(tmp_path)
    app = create_app(settings, local_ui=True)
    async with CLIENT(transport=httpx.ASGITransport(app=app), base_url=ROOT) as client:
        for headers, code in [({}, 401), (LOCAL, 401), ({**AUTH, "host": "example.com"}, 403),
                              ({**AUTH, "origin": ROOT}, 403), ({**AUTH, "forwarded": "for=127.0.0.1"}, 403)]:
            assert (await client.put("/cli/model", headers=headers, json={"selector": "2"})).status_code == code
        client.headers.update(AUTH)
        listing = (await client.get("/cli/model")).raise_for_status()
        assert len(listing.json()["models"]) == 6
        assert all(value not in listing.text for value in ("private-", PROFILE, "example.org", "https://"))
        initial = (tmp_path / "model.json").read_bytes()
        for selector in ("same", "99", "missing"):
            assert (await client.put("/cli/model", json={"selector": selector})).status_code == 422
        assert (tmp_path / "model.json").read_bytes() == initial
        change = (await client.put("/cli/model", json={"selector": "Beta/same"})).raise_for_status().json()
        assert change["current"] == "Beta / same"
        assert change["models"][3]["active"]
        assert ModelConfig(settings).values["api_key"] == "private-key-B"
        assert ModelConfig(settings).values["models"] == ["second", "same"]
        assert (await client.get("/ui/providers", headers=LOCAL)).json()["providers"][1]["model"] == "same"
        before_plan = (tmp_path / "model.json").read_bytes()
        plan = (await client.put("/cli/model", json={"selector": "6"})).raise_for_status().json()
        assert plan["source"] == "chatgpt" and plan["api_default"] == "Beta / same"
        assert (tmp_path / "model.json").read_bytes() == before_plan
        assert Accounts(tmp_path).status()["selected"] == {"id": PROFILE, "model": "another"}
    restored = create_app(settings, local_ui=True)
    async with CLIENT(transport=httpx.ASGITransport(app=restored), base_url=ROOT, headers=AUTH) as client:
        assert (await client.get("/cli/model")).json()["models"][5]["active"]
        assert (await client.put("/cli/model", json={"selector": "default"})).json()["current"] == "Beta / same"
        assert not Accounts(tmp_path).status()["selected"]
        for selector in ("chatgpt", "ChatGPT/another", "Alpha/first"):
            (await client.put("/cli/model", json={"selector": selector})).raise_for_status()
        assert not Accounts(tmp_path).status()["selected"]
        assert ModelConfig(settings).values["model"] == "first"


async def test_web_picker_switches_provider_and_model_together(tmp_path):
    settings = fixture(tmp_path)
    accounts = Accounts(tmp_path)
    accounts.select(PROFILE, MODEL["slug"])
    beta = ModelConfig(settings).providers[1]
    path = f"/ui/providers/{beta['id']}/activate"
    app = create_app(settings, local_ui=True)
    async with CLIENT(transport=httpx.ASGITransport(app=app), base_url=ROOT, headers=LOCAL) as ui:
        # A stale picker must not replace the personal plan or change the API default.
        invalid = await ui.put(path, json={"model": "first"})
        assert invalid.status_code == 422
        assert accounts.status()["selected"] == {"id": PROFILE, "model": MODEL["slug"]}
        assert ModelConfig(settings).values["model"] == "first"

        updated = (await ui.put(path, json={"model": "same"})).raise_for_status().json()
        assert updated["active_provider_id"] == beta["id"]
        assert updated["chatgpt"]["selected"] is None
        assert ModelConfig(settings).values == {**beta, "model": "same"}


async def test_personal_cli_and_public_runs_are_separate(tmp_path, monkeypatch):
    settings = fixture(tmp_path)
    api_model = FeishuModel()
    app = create_app(settings, local_ui=True, llm=api_model, worker_manager=BrowserWorker())
    requests = []

    def upstream(request):
        requests.append(json.loads(request.content)["model"])
        return reply("personal")

    mock_openai(monkeypatch, upstream)
    async with CLIENT(transport=httpx.ASGITransport(app=app), base_url=ROOT, headers=AUTH) as client:
        (await client.put("/cli/model", json={"selector": "chatgpt/another"})).raise_for_status()
        assert (await client.post("/cli/runs", headers={"X-Forwarded-For": "other"}, json={"task": "deny"})).status_code == 403
        for path, output in (("/cli/runs", "personal"), ("/v1/runs", "收到 check")):
            run = (await client.post(path, json={"task": "check", "route_by_tool": True})).raise_for_status().json()
            assert (await wait_for_run(client, run["id"]))["output"] == output
        assert requests == ["another"]
        accounts = Accounts(tmp_path)
        accounts.path(PROFILE).unlink()
        assert (await client.post("/cli/runs", json={"task": "never bill API"})).status_code == 502
        assert "never bill API" not in api_model.prompts


async def test_feishu_binding_limits_the_plan_to_one_sender_and_one_session(tmp_path, monkeypatch):
    settings = fixture(tmp_path)
    original = (tmp_path / "model.json").read_bytes()
    transport = FakeFeishuTransport("test", "test")
    app = create_app(settings, local_ui=True, llm=FeishuModel(), worker_manager=BrowserWorker(),
                     feishu_transport_factory=lambda *_: transport)
    requests = []

    async def upstream(request):
        requests.append(json.loads(request.content)["model"])
        return reply("personal")

    mock_openai(monkeypatch, upstream)
    async with app.router.lifespan_context(app), CLIENT(
            transport=httpx.ASGITransport(app=app), base_url=ROOT, headers=AUTH) as client:
        (await client.put(SETTINGS_URL, json=CONFIG)).raise_for_status()
        await eventually(lambda: hasattr(transport, "receive_message"))
        alice, bob = ALLOWED

        async def send(text, sender=alice):
            mid = "om_" + str(len(transport.replies))
            await transport.receive(mid, sender, text)
            return await eventually(lambda: next((s for m, s, _ in transport.replies if m == mid and s), None),
                                    timeout=8)

        assert "绑定" in await send("/model chatgpt")
        assert (await client.put(BIND, json=BINDING)).status_code == 403
        for invalid in ({"app_id": "cli_wrong"}, {"open_id": "ou_wrong"}):
            assert (await client.put(BIND, headers=LOCAL, json={**BINDING, **invalid})).status_code == 409
        (await client.put(BIND, headers=LOCAL, json=BINDING)).raise_for_status()
        models = await send("/model list")
        assert "5. ChatGPT 套餐 / test-model" in models and "6. ChatGPT 套餐 / another" in models
        assert not any(x in models for x in ("private-", PROFILE, "example.org", alice))
        assert "ChatGPT" not in await send("/model list", bob)
        assert "绑定" in await send("/model chatgpt", bob)
        assert "test-model" in await send("/model chatgpt")
        assert "another" in await send("/model 6")
        assert "another" in await send("/status")
        assert (tmp_path / "model.json").read_bytes() == original
        assert not Accounts(tmp_path).status()["selected"]
        (await client.put("/cli/model", json={"selector": "Beta/second"})).raise_for_status()
        assert "another" in await send("/model")
        assert "second" in await send("/model", bob)
        assert await send("personal task") == "personal"
        assert await send("ordinary task", bob) == "收到 ordinary task"
        assert requests == ["another"]
        session = app.state.feishu.inbox.session_for(CONFIG["app_id"], alice)
        assert app.state.store.session_provider(session) == PROFILE
        with pytest.raises(RuntimeError, match="授权"):
            app.state.feishu.check_plan_run({"id": "no-inbox", "channel": "feishu",
                                              "model_provider_id": PROFILE, "model_id": "another"})
        (await client.delete(BIND, headers=LOCAL)).raise_for_status()
        assert "不可用" in await send("/model")
        assert "绑定" in await send("must fail closed")
        assert requests == ["another"]
        assert "second" in await send("/model default")
        (await client.put(BIND, headers=LOCAL, json=BINDING)).raise_for_status()
        assert "another" in await send("/model ChatGPT/another")
        await send("/new")
        assert "second" in await send("/model")
        (await client.put(SETTINGS_URL, json={**CONFIG, "allowed_open_ids": [bob]})).raise_for_status()
        assert Accounts(tmp_path).feishu_binding() is None


@pytest.mark.parametrize(("arguments", "method", "selector"), [
    ([], "GET", None), (["list"], "GET", None), (["set", "2"], "PUT", "2"),
    (["use", "Beta/second"], "PUT", "Beta/second"), (["chatgpt"], "PUT", "chatgpt"),
    (["default"], "PUT", "default"),
])
def test_model_cli(monkeypatch, capsys, arguments, method, selector):
    monkeypatch.setenv("HARNESS_API_TOKEN", "token")
    monkeypatch.delenv("HARNESS_URL", raising=False)
    monkeypatch.setattr("sys.argv", ["mini-harness", "model", *arguments, "--json"])
    response = Mock(is_error=False)
    response.json.return_value = {"ok": True}
    client = Mock()
    client.request.return_value = response
    manager = Mock(__enter__=Mock(return_value=client), __exit__=Mock(return_value=False))
    monkeypatch.setattr(cli.httpx, "Client", Mock(return_value=manager))
    cli.main()
    kwargs = {"json": {"selector": selector}} if selector is not None else {}
    client.request.assert_called_once_with(method, "/cli/model", **kwargs)
    assert json.loads(capsys.readouterr().out) == {"ok": True}


async def test_binding_survives_restart_and_revokes_on_logout(tmp_path, monkeypatch):
    settings = fixture(tmp_path)
    app = create_app(settings, local_ui=True, feishu_transport_factory=FakeFeishuTransport)
    async with app.router.lifespan_context(app), CLIENT(
            transport=httpx.ASGITransport(app=app), base_url=ROOT, headers=AUTH) as client:
        (await client.put(SETTINGS_URL, json=CONFIG)).raise_for_status()
        (await client.put(BIND, headers=LOCAL, json=BINDING)).raise_for_status()
    restored = create_app(settings, local_ui=True, feishu_transport_factory=FakeFeishuTransport)
    service = restored.state.feishu
    with service.store.connect() as db:
        assert "套餐" in service._slash_reply(db, CONFIG["app_id"], ALLOWED[0], "model", "chatgpt")
        assert "套餐" not in service._slash_reply(db, "cli_other", ALLOWED[0], "model", "list")
    mock_openai(monkeypatch, lambda _: httpx.Response(200))
    async with CLIENT(transport=httpx.ASGITransport(app=restored), base_url=ROOT, headers=LOCAL) as ui:
        (await ui.delete(f"/ui/chatgpt/accounts/{PROFILE}")).raise_for_status()
        assert Accounts(tmp_path).feishu_binding() is None
        assert (await ui.get("/ui/providers")).json()["chatgpt"]["feishu"]["binding"] is None


def test_model_token_stays_on_default_loopback(monkeypatch, tmp_path):
    (tmp_path / "local.env").write_text("HARNESS_API_TOKEN=fixture-token\n")
    monkeypatch.setenv("HARNESS_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("HARNESS_API_TOKEN", raising=False)
    monkeypatch.delenv("HARNESS_URL", raising=False)
    mocked = Mock()
    monkeypatch.setattr(cli.httpx, "Client", mocked)
    for address in ("https://remote.invalid", "http://127.0.0.1:9000"):
        monkeypatch.setattr("sys.argv", ["mini-harness", "--url", address, "model", "list"])
        with pytest.raises(SystemExit):
            cli.main()
    assert not mocked.called
    response = Mock(is_error=False)
    response.json.return_value = {"source": "api", "current": "api", "models": []}
    client = Mock()
    client.request.return_value = response
    mocked.return_value = Mock(__enter__=Mock(return_value=client), __exit__=Mock(return_value=False))
    monkeypatch.setattr("sys.argv", ["mini-harness", "model", "list"])
    cli.main()
    assert mocked.call_args.kwargs["headers"] == {"Authorization": "Bearer fixture-token"}
    assert not mocked.call_args.kwargs["trust_env"]
