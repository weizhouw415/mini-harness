"""Exercise the real loopback callback. All OpenAI HTTP calls use an in-process mock."""
import asyncio
import base64
import hashlib
import json
import os
import time
from urllib.parse import parse_qs, urlsplit

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from harness.api.server import create_app
from harness.config import Settings
from harness.core.context import build_tools
from harness.core.llm import ContextOverflowError, ModelError, TransientModelError
from harness.core.responses import ChatGPTModel
from harness.siwc import Accounts, DYNAMIC, ISSUER, PLAN_SCOPE, RESOURCE, SCOPES, TOKEN, UsageLimitError, _write
from tests.harness_support import wait_for_run
from tests.test_capability_runs import LOCAL, RecordingModel, RecordingWorker

PROFILE = "siwc-" + "a" * 32
MODEL = {"slug": "test-model", "display_name": "Test model"}
CHOICE = {"id": PROFILE, "model": MODEL["slug"]}
CLIENT = httpx.AsyncClient


def mock_openai(monkeypatch, handler):
    def client(**options):
        return CLIENT(transport=httpx.MockTransport(handler), **options)
    monkeypatch.setattr(httpx, "AsyncClient", client)


def seed(directory):
    accounts = Accounts(directory)
    _write(accounts.path(PROFILE), {
        "label": "test@example.org", "client_id": "issued", "subject": "user", "models": [MODEL],
        "session": {"access_token": "private-access", "refresh_token": "private-refresh",
                    "id_token": "private-id", "scopes": SCOPES.split(), "expires_at": time.time() + 3600},
    })
    return accounts


def sse(*events):
    return httpx.Response(200, headers={"content-type": "text/event-stream"},
                          text="".join("data: " + json.dumps(event) + "\n\n" for event in events))


def complete(*items):
    return {"type": "response.completed", "response": {
        "status": "completed", "output": items, "usage": {"input_tokens": 7, "output_tokens": 3, "total_tokens": 10},
    }}


def reply(text="OK"):
    return sse({"type": "response.output_text.delta", "delta": text},
               complete({"type": "message", "content": [{"type": "output_text", "text": text}]}))


@pytest.mark.parametrize("case", ["plan", "identity", "wrong_nonce", "declined"])
async def test_sign_in_and_reauthorization(tmp_path, monkeypatch, case):
    accounts = Accounts(tmp_path)
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key(), as_dict=True)
    exchanges = []

    async def openai(request):
        if str(request.url) == ISSUER + "/.well-known/jwks.json":
            return httpx.Response(200, json={"keys": [{**jwk, "kid": "k"}]})
        assert str(request.url) == TOKEN
        fields = parse_qs(request.content.decode())
        exchanges.append(fields)
        assert fields["client_id"] == ["issued"] and fields["resource"] == [RESOURCE]
        digest = hashlib.sha256(fields["code_verifier"][0].encode()).digest()
        assert params["code_challenge"] == [base64.urlsafe_b64encode(digest).decode().rstrip("=")]
        token = jwt.encode({"iss": ISSUER, "sub": "subject", "email": "someone@example.org", "aud": "issued",
                            "nonce": "wrong" if case == "wrong_nonce" else params["nonce"][0],
                            "exp": time.time() + 600}, key, algorithm="RS256", headers={"kid": "k"})
        body = {"id_token": token, "access_token": "private-access", "token_type": "Bearer",
                "expires_in": 3600, "scope": "openid email"}
        if case == "plan":
            body.update(scope=SCOPES, refresh_token="private-refresh")
        return httpx.Response(200, json=body)

    mock_openai(monkeypatch, openai)
    try:
        async with CLIENT(trust_env=False) as browser:
            ticket = await accounts.start(None)
            redirect = (await browser.get(ticket["url"])).headers["location"]
            params = parse_qs(urlsplit(redirect).query)
            assert params["client_id"] == [DYNAMIC] and params["code_challenge_method"] == ["S256"]
            assert params["agent_name_hint"] == ["Mini Harness"] and PLAN_SCOPE in params["scope"][0]
            url = params["redirect_uri"][0]
            assert (await browser.get(url, params={"state": "bad", "code": "wrong"})).status_code == 400
            assert accounts.login.status == "waiting" and not exchanges
            callback = {"state": params["state"][0], "code": "sample", "client_id": "issued"}
            if case == "declined":
                callback = {"state": params["state"][0], "error": "access_denied"}
            response = await browser.get(url, params=callback)
            assert "private-" not in response.text
            if case in ("wrong_nonce", "declined"):
                assert accounts.login.status == "error" and accounts.status()["profiles"] == []
                assert len(exchanges) == (case == "wrong_nonce")
                return
            assert accounts.login.status == "complete", accounts.login.error
            assert accounts.login.welcome == accounts.login.granted == (case == "plan")
            profile = accounts.login.profile
            assert "private-" not in json.dumps(accounts.status())
            if os.name == "posix":
                assert accounts.path(profile).stat().st_mode & 0o777 == 0o600
            if case == "identity":
                with pytest.raises(ModelError, match="未授权"):
                    await accounts.access(profile)
            old = params
            second = await accounts.start(profile)
            params = parse_qs(urlsplit((await browser.get(second["url"])).headers["location"]).query)
            assert params["client_id"] == ["issued"] and params["ext_agent_host_id"] == old["ext_agent_host_id"]
            assert bool(params.get("prompt")) == (case == "identity")
            assert "agent_name_hint" not in params and "id_token_hint" in params
            await browser.get(params["redirect_uri"][0], params={"state": params["state"][0], "code": "again"})
            assert accounts.login.status == "complete" and not accounts.login.welcome
            assert len(accounts.status()["profiles"]) == 1
    finally:
        await accounts.stop()


async def test_refresh_serialized_and_revoked(tmp_path, monkeypatch):
    accounts = seed(tmp_path)
    path = accounts.path(PROFILE)
    data = accounts.account(PROFILE)
    data["session"]["expires_at"] = 0
    _write(path, data)
    calls = []

    async def openai(request):
        fields = parse_qs(request.content.decode())
        calls.append(fields)
        assert str(request.url) == TOKEN and "scope" not in fields
        if len(calls) == 1:
            await asyncio.sleep(.04)
            return httpx.Response(200, json={"access_token": "renewed", "refresh_token": "rotated",
                                             "expires_in": 3600, "token_type": "Bearer"})
        return httpx.Response(400, json={"error": "invalid_grant"})

    mock_openai(monkeypatch, openai)
    tokens = await asyncio.gather(accounts.access(PROFILE), Accounts(tmp_path).access(PROFILE))
    assert tokens == ["renewed", "renewed"] and len(calls) == 1
    data = accounts.account(PROFILE)
    assert data["session"]["refresh_token"] == "rotated"
    data["session"]["expires_at"] = 0
    _write(path, data)
    with pytest.raises(ModelError, match="重新连接"):
        await accounts.access(PROFILE)
    assert calls[-1]["refresh_token"] == ["rotated"]
    assert "session" not in accounts.account(PROFILE)


async def test_local_routes_and_isolation(tmp_path, monkeypatch):
    settings = Settings(data_dir=tmp_path, api_token="token", worker_secret="w", model="api-model",
                        llm_api_key="secret-key")
    accounts = seed(tmp_path)
    calls = []

    async def openai(request):
        url = str(request.url)
        calls.append(url)
        if url.endswith("/revoke"):
            assert parse_qs(request.content.decode())["token"] == ["private-refresh"]
            return httpx.Response(200)
        assert request.headers["authorization"] == "Bearer private-access"
        if url == RESOURCE + "/models":
            return httpx.Response(200, json={"models": [{"visibility": "hidden", "slug": "x"},
                                                         {**MODEL, "visibility": "list"}]})
        assert url == RESOURCE + "/responses"
        return reply()

    app = create_app(settings, local_ui=True)
    mock_openai(monkeypatch, openai)
    path = "/ui/chatgpt/accounts/" + PROFILE
    async with CLIENT(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1") as web:
        for headers in ({}, {"Authorization": "Bearer token"}, {**LOCAL, "Host": "remote.example"},
                        {**LOCAL, "X-Forwarded-For": "127.0.0.1"}):
            assert (await web.post(path + "/models", headers=headers)).status_code == 403
        web.headers.update(LOCAL)
        login = (await web.post("/ui/chatgpt/login", json={})).raise_for_status().json()
        assert set(login) == {"url", "id"} and login["url"].startswith("http://127.0.0.1:")
        poll = "/ui/chatgpt/login/" + login["id"]
        assert (await web.get(poll)).json()["status"] == "waiting"
        (await web.delete(poll)).raise_for_status()
        assert (await web.get(poll)).json()["status"] == "cancelled"
        assert (await web.post(path + "/models")).json() == {"models": [MODEL]}
        assert (await web.put(path + "/activate", json={"model": "x"})).status_code == 502
        (await web.post(path + "/test", json={"model": MODEL["slug"]})).raise_for_status()
        assert not accounts.status()["selected"]
        (await web.put(path + "/activate", json={"model": MODEL["slug"]})).raise_for_status()
        providers = await web.get("/ui/providers")
        assert providers.json()["chatgpt"]["selected"] == CHOICE
        assert "private-" not in providers.text and "secret-key" not in providers.text
        assert (await web.post("/v1/runs", json={"task": "stale tab"})).status_code == 409
        assert (await web.delete(path)).json()["revoked"]
        assert "private-" not in accounts.path(PROFILE).read_text()
        assert not (await web.get("/ui/providers")).json()["configured"]
        assert (await web.post("/ui/chatgpt/runs", json={"chatgpt": CHOICE, "task": "no"})).status_code == 502
        (await web.put("/ui/providers/default/activate")).raise_for_status()
        assert accounts.status()["selected"] is None
        assert "private-" not in (tmp_path / "model.json").read_text()
        assert (await web.post("/ui/chatgpt/runs", json={"chatgpt": CHOICE, "task": "stale"})).status_code == 409
        assert len(calls) == 3


async def test_run_replays_complete_tool_call_and_separates_api(tmp_path, monkeypatch):
    accounts = seed(tmp_path)
    accounts.select(PROFILE, MODEL["slug"])
    requests = []

    async def openai(request):
        assert str(request.url) == RESOURCE + "/responses"
        body = json.loads(request.content)
        requests.append(body)
        assert body["model"] == MODEL["slug"] and body["store"] is False and body["stream"] is True
        assert body["input"][0]["role"] == "developer"
        assert "messages" not in body and "previous_response_id" not in body
        assert body["tools"][0]["type"] == "namespace"
        assert body["tools"][0]["tools"][0]["name"] == "bash"
        if len(requests) == 1:
            return sse(complete(
                {"type": "reasoning", "summary": [], "encrypted_content": "private-reasoning"},
                {"type": "function_call", "id": "fc_1", "call_id": "call_1", "name": "bash",
                 "namespace": "mini_harness", "arguments": json.dumps({"command": "printf done"})},
            ))
        return reply("finished")

    model, worker = RecordingModel(), RecordingWorker()
    app = create_app(Settings(data_dir=tmp_path, api_token="token", model="api-model"),
                     worker_manager=worker, local_ui=True, llm=model)
    mock_openai(monkeypatch, openai)
    transport = httpx.ASGITransport(app=app)
    async with CLIENT(transport=transport, base_url="http://127.0.0.1", headers=LOCAL) as ui, CLIENT(
        transport=transport, base_url="http://127.0.0.1", headers={"Authorization": "Bearer token"},
    ) as external:
        payload = {"chatgpt": CHOICE, "task": "Run a command", "approval_mode": "allow"}
        assert (await external.post("/ui/chatgpt/runs", json=payload)).status_code == 403
        run = (await ui.post("/ui/chatgpt/runs", json=payload)).raise_for_status().json()
        result = await wait_for_run(ui, run["id"])
        assert result["status"] == "completed", result.get("error")
        assert result["output"] == "finished" and not model.requests and len(worker.calls) == 1
        assert len(requests) == 2
        reasoning, call, output = requests[1]["input"][-3:]
        assert reasoning["encrypted_content"] == "private-reasoning"
        assert call["call_id"] == output["call_id"] == "call_1"
        assert output["type"] == "function_call_output" and "done" in output["output"]
        events = (await ui.get(f"/v1/runs/{run['id']}/events")).json()
        assert "private-" not in json.dumps(events)
        assert any(e["type"] == "assistant_delta" and e["data"]["content"] == "finished" for e in events)
        assert any(e["type"] == "assistant" and e["data"]["usage"]["prompt_tokens"] == 7 for e in events)
        assert (await external.post(f"/v1/runs/{run['id']}/resume")).status_code == 403
        separate = (await external.post("/v1/runs", json={"task": "api", "approval_mode": "allow"})).json()
        assert (await wait_for_run(external, separate["id"]))["status"] == "completed"
        assert model.requests and len(requests) == 2


@pytest.mark.parametrize("case", ["truncated", "quota", "incomplete", "context", "missing_call_id", "invalid_args"])
async def test_strict_stream_failures_and_multimodal(tmp_path, monkeypatch, case):
    model = ChatGPTModel(seed(tmp_path), PROFILE, MODEL["slug"])

    async def openai(request):
        body = json.loads(request.content)
        assert body["input"][-1]["content"][-1]["type"] == "input_image"
        if case == "truncated":
            return sse({"type": "response.output_text.delta", "delta": "partial"})
        if case == "quota":
            return sse({"type": "response.failed", "response": {
                "error": {"code": "subscription_sharing_usage_limit_exceeded", "message": "private-response"},
            }})
        if case == "context":
            return httpx.Response(400, json={"error": {"code": "context_length_exceeded"}})
        if case == "incomplete":
            return sse({"type": "response.incomplete"})
        call = {"type": "function_call", "name": "bash", "id": "fc_1", "arguments": "{}"}
        if case == "invalid_args":
            call.update(call_id="call_1", arguments="[]")
        return sse(complete(call))

    mock_openai(monkeypatch, openai)
    expected = {"quota": UsageLimitError, "context": ContextOverflowError, "incomplete": ModelError}
    with pytest.raises(ModelError) as error:
        await model.complete([{"role": "user", "content": [
            {"type": "text", "text": "look"}, {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}},
        ]}], build_tools())
    assert type(error.value) is expected.get(case, TransientModelError)
    assert "private-" not in str(error.value)
    if case == "quota":
        assert "chatgpt.com/settings/usage" in str(error.value)
        with pytest.raises(UsageLimitError):
            await model.accounts.access(PROFILE)


async def test_usage_limit_pauses_calls_until_user_retries(tmp_path, monkeypatch):
    accounts = seed(tmp_path)
    accounts.select(PROFILE, MODEL["slug"])
    calls = []

    async def openai(request):
        calls.append(request.url.path)
        return httpx.Response(429, json={"error": {"code": "subscription_sharing_usage_limit_exceeded"}})

    mock_openai(monkeypatch, openai)
    app = create_app(Settings(data_dir=tmp_path, api_token="token", worker_secret="w", model="paid"), local_ui=True)
    async with CLIENT(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1", headers=LOCAL) as ui:
        path = "/ui/chatgpt/accounts/" + PROFILE
        body = {"model": CHOICE["model"]}
        for _ in range(2):
            result = await ui.post(path + "/test", json=body)
            assert result.status_code == 502 and "管理用量" in result.text
        assert calls == ["/v1/responses"]
        status = (await ui.get("/ui/providers")).json()
        assert not status["configured"] and status["chatgpt"]["profiles"][0]["limited"]
        assert (await ui.post("/v1/runs", json={"task": "no switch"})).status_code == 409
        (await ui.post(path + "/retry")).raise_for_status()
        assert (await ui.get("/ui/providers")).json()["configured"]
        assert len(calls) == 1


async def test_nonlocal_server_does_not_register_plan_routes(tmp_path):
    app = create_app(Settings(data_dir=tmp_path, api_token="token", worker_secret="w"), local_ui=False)
    assert not any(route.path.startswith("/ui/chatgpt/") for route in app.routes if hasattr(route, "path"))
    async with CLIENT(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1", headers=LOCAL) as ui:
        assert (await ui.post("/ui/chatgpt/login", json={})).status_code == 404
        assert (await ui.get("/ui/providers")).status_code == 403
