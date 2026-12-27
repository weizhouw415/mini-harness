"""Local Sign in with ChatGPT registrations. No credentials enter model.json or the web UI."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import re
import secrets
import tempfile
import time
import uuid
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
import jwt
from filelock import AsyncFileLock, Timeout

from harness.core.llm import ModelError

ISSUER = "https://auth.openai.com"
RESOURCE = "https://api.openai.com/v1"
AUTHORIZE = ISSUER + "/api/accounts/authorize"
TOKEN = ISSUER + "/api/accounts/oauth/token"
DYNAMIC = "dynamic_agent_client"
PLAN_SCOPE = "chatgpt.tokens.use.direct"
SCOPES = f"openid profile email offline_access resource.invoke {PLAN_SCOPE}"
USAGE_URL = "https://chatgpt.com/settings/usage"
RECONNECT = "请在模型设置中重新连接 ChatGPT 账号。"
DENIED = "未授权使用 ChatGPT 套餐，请重新授权或选择 API 供应商。"
UNAVAILABLE = "暂时无法连接 OpenAI，请检查网络后重试。"
LIMIT_CODE = "subscription_sharing_usage_limit_exceeded"
LIMIT = "ChatGPT 套餐或应用已达用量上限，请管理用量 " + USAGE_URL


class UsageLimitError(ModelError):
    """Stop further requests, including optional compaction, until a user retries."""


TERMINAL = {"invalid_grant", "invalid_refresh_token", "token_expired", "refresh_token_expired",
            "refresh_token_invalidated", "refresh_token_reused"}


def _read(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError
        return data
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        raise ModelError("无法读取本机 ChatGPT 配置，请检查文件权限及内容。") from None


def _write(path: Path, data: dict):
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as f:
        temp = Path(f.name)
        try:
            json.dump(data, f)
            f.close()
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)


def _text(body: dict, key: str) -> str:
    value = body.get(key)
    if not isinstance(value, str) or not value:
        raise ModelError(f"OpenAI 登录响应缺少有效的 {key}。")
    return value


def _json(response: httpx.Response) -> dict:
    try:
        body = response.json()
    except ValueError:
        body = None
    if not isinstance(body, dict):
        raise ModelError(f"OpenAI 返回的数据格式异常 (HTTP {response.status_code})。")
    return body


def _session(body: dict, previous: dict | None = None) -> dict:
    previous = previous or {}
    ttl = body.get("expires_in")
    if not isinstance(ttl, int) or ttl <= 0 or str(body.get("token_type", "")).lower() != "bearer":
        raise ModelError("OpenAI 返回的授权类型或有效期异常。")
    scopes = body["scope"].split() if isinstance(body.get("scope"), str) else previous.get("scopes", [])
    return {
        "access_token": _text(body, "access_token"),
        "refresh_token": _text(body, "refresh_token") if "offline_access" in scopes else body.get("refresh_token"),
        "id_token": body.get("id_token") or previous.get("id_token"),
        "scopes": scopes,
        "expires_at": time.time() + ttl,
        "earliest_refresh_at": body.get("earliest_refresh_at"),
    }


async def _verify(client: httpx.AsyncClient, token: str, client_id: str, nonce: str) -> dict:
    response = await client.get(ISSUER + "/.well-known/jwks.json")
    response.raise_for_status()
    try:
        header = jwt.get_unverified_header(token)
        keys = jwt.PyJWKSet.from_dict(_json(response))
        key = keys[header["kid"]]
        if key.key_type != "RSA" or key.public_key_use not in (None, "sig"):
            raise ValueError
        claims = jwt.decode(token, key.key, algorithms=["RS256"], issuer=ISSUER, audience=client_id,
                            options={"require": ["exp", "iss", "sub", "aud", "nonce"]})
        if (claims["nonce"] != nonce or not isinstance(claims["sub"], str) or not claims["sub"]
                or claims.get("azp", client_id) != client_id):
            raise ValueError
        return claims
    except (jwt.PyJWTError, KeyError, ValueError, TypeError):
        raise ModelError("ChatGPT 身份校验未通过，请重新登录。") from None


class Accounts:
    def __init__(self, directory: Path):
        self.root = directory / "siwc"
        self.selection = self.root / "selected.json"
        self.feishu_path = self.root / "feishu.json"
        self.login: Login | None = None
        self.lock = asyncio.Lock()
        self.limited: set[str] = set()

    def path(self, profile: str) -> Path:
        if not re.fullmatch(r"siwc-[0-9a-f]{32}", profile):
            raise ModelError("无效的 ChatGPT 账号。")
        return self.root / f"{profile}.json"

    def account(self, profile: str) -> dict:
        data = _read(self.path(profile))
        if not data:
            raise ModelError(RECONNECT)
        return data

    def status(self) -> dict:
        profiles = []
        for path in sorted(self.root.glob("siwc-*.json")):
            data = self.account(path.stem)
            session = data.get("session", {})
            profiles.append({"id": path.stem, "label": data["label"], "limited": path.stem in self.limited,
                             "connected": bool(session), "granted": PLAN_SCOPE in session.get("scopes", []),
                             "models": data.get("models", [])})
        saved = _read(self.selection)
        selected = {"id": saved.get("id"), "model": saved.get("model")} if saved else None
        active = next((p for p in profiles if selected and p["id"] == selected["id"]), None)
        ready = bool(active and active["granted"] and not active["limited"] and any(
            m["slug"] == selected["model"] for m in active["models"]))
        return {"profiles": profiles, "selected": selected or None, "ready": ready}

    def check_model(self, profile: str, model: str):
        if profile in self.limited:
            raise UsageLimitError(LIMIT)
        data = self.account(profile)
        if PLAN_SCOPE not in data.get("session", {}).get("scopes", []):
            raise ModelError(DENIED)
        if not any(m["slug"] == model for m in data.get("models", [])):
            raise ModelError("请选择此账号可用的模型。")

    def select(self, profile: str, model: str):
        self.check_model(profile, model)
        _write(self.selection, {"id": profile, "model": model})

    def use_api(self):
        self.selection.unlink(missing_ok=True)

    def feishu_binding(self) -> dict | None:
        binding = _read(self.feishu_path)
        keys = ("app_id", "open_id", "id", "model")
        if not all(isinstance(binding.get(k), str) and binding[k] for k in keys):
            return None
        return {k: binding[k] for k in keys}

    def bind_feishu(self, app_id: str, open_id: str, profile: str, model: str):
        self.check_model(profile, model)
        _write(self.feishu_path, {"app_id": app_id, "open_id": open_id, "id": profile, "model": model})

    def unbind_feishu(self, profile: str):
        if (self.feishu_binding() or {}).get("id") == profile:
            self.feishu_path.unlink(missing_ok=True)

    def _host_id(self) -> str:
        path = self.root / "host.json"
        host = _read(path)
        if not host:
            host = {"id": uuid.uuid4().urn}
            _write(path, host)
        return host["id"]

    async def start(self, profile: str | None) -> dict:
        async with self.lock:
            if self.login and self.login.status == "waiting":
                raise ModelError("已有 ChatGPT 登录正在进行，请先完成或取消。")
            account = self.account(profile) if profile else {}
            attempt = Login(self, profile, account, self._host_id())
            result = await attempt.listen()
            self.login = attempt
            return result

    async def stop(self):
        if self.login:
            await self.login.stop()

    async def exchange(self, login: Login, client_id: str, code: str):
        async with httpx.AsyncClient(timeout=18, follow_redirects=False) as client:
            response = await client.post(TOKEN, data={
                "grant_type": "authorization_code", "client_id": client_id,
                "code": code, "code_verifier": login.verifier,
                "redirect_uri": login.redirect, "resource": RESOURCE,
            })
            if not response.is_success:
                raise ModelError(f"ChatGPT 授权码交换失败 (HTTP {response.status_code})，请重试。")
            body = _json(response)
            claims = await _verify(client, _text(body, "id_token"), client_id, login.nonce)
        profile = login.profile or "siwc-" + uuid.uuid4().hex
        path = self.path(profile)
        async with AsyncFileLock(str(path) + ".lock", timeout=30):
            old = self.account(profile) if login.profile else {}
            if old and (old["subject"] != claims["sub"] or old["client_id"] != client_id):
                raise ModelError("账号与原连接不一致，请选择原账号或添加新账号。")
            email = claims.get("email") or "ChatGPT"
            session = _session(body)
            granted = PLAN_SCOPE in session["scopes"]
            _write(path, {"subject": claims["sub"], "client_id": client_id,
                          "label": f"{email} · {profile[-6:]}", "session": session,
                          "models": old.get("models", []) if granted else []})
            login.profile = profile
            login.granted = granted
            if granted and not (self.root / "welcome.json").exists():
                login.welcome = True
                _write(self.root / "welcome.json", {"seen": True})

    async def access(self, profile: str) -> str:
        if profile in self.limited:
            raise UsageLimitError(LIMIT)
        path = self.path(profile)
        try:
            async with AsyncFileLock(str(path) + ".lock", timeout=35):
                account = self.account(profile)
                session = account.get("session")
                if not session:
                    raise ModelError(RECONNECT)
                if PLAN_SCOPE not in session["scopes"]:
                    raise ModelError(DENIED)
                now = time.time()
                earliest = session.get("earliest_refresh_at")
                if session["expires_at"] > now + 60 or (
                        isinstance(earliest, (int, float)) and now < earliest and session["expires_at"] > now):
                    return session["access_token"]
                if not session.get("refresh_token"):
                    raise ModelError(RECONNECT)
                async with httpx.AsyncClient(timeout=18, follow_redirects=False) as client:
                    response = await client.post(TOKEN, data={
                        "grant_type": "refresh_token", "client_id": account["client_id"],
                        "refresh_token": session["refresh_token"], "resource": RESOURCE,
                    })
                body = _json(response)
                if not response.is_success:
                    error = body.get("error")
                    if isinstance(error, dict):
                        error = error.get("code")
                    if isinstance(error, str) and error in TERMINAL:
                        account.pop("session", None)
                        _write(path, account)
                        raise ModelError(RECONNECT)
                    raise ModelError(f"ChatGPT 刷新失败 (HTTP {response.status_code})，请稍后再试。")
                renewed = _session(body, session)
                _write(path, {**account, "session": renewed})
                if PLAN_SCOPE not in renewed["scopes"]:
                    raise ModelError(DENIED)
                return renewed["access_token"]
        except (httpx.HTTPError, Timeout):
            raise ModelError(UNAVAILABLE) from None

    async def catalog(self, profile: str) -> list:
        token = await self.access(profile)
        try:
            async with httpx.AsyncClient(timeout=20, follow_redirects=False) as client:
                response = await client.get(RESOURCE + "/models", headers={"Authorization": f"Bearer {token}"})
        except httpx.HTTPError:
            raise ModelError(UNAVAILABLE) from None
        if not response.is_success:
            raise api_error(response.status_code, _json(response), response.headers.get("x-request-id"))
        items = _json(response).get("models")
        models = {}
        for item in items if isinstance(items, list) else []:
            if not isinstance(item, dict) or item.get("visibility") != "list":
                continue
            slug = item.get("slug")
            if isinstance(slug, str) and 0 < len(slug) <= 256:
                models[slug] = {"slug": slug, "display_name": item.get("display_name") or slug}
        path = self.path(profile)
        async with AsyncFileLock(str(path) + ".lock", timeout=35):
            account = self.account(profile)
            if not account.get("session"):
                raise ModelError(RECONNECT)
            _write(path, {**account, "models": list(models.values())})
        if not models:
            raise ModelError("该账号尚未返回可用的套餐模型。")
        return list(models.values())

    async def logout(self, profile: str) -> bool:
        path = self.path(profile)
        if self.login and self.login.profile == profile:
            await self.login.stop()
        async with AsyncFileLock(str(path) + ".lock", timeout=35):
            data = self.account(profile)
            self.unbind_feishu(profile)
            session = data.pop("session", None)
            if not session:
                return True
            _write(path, data)
        self.limited.discard(profile)
        if not session.get("refresh_token"):
            return True
        # Keep the registration for reauthorization, even when remote revocation fails.
        async with httpx.AsyncClient(timeout=5, follow_redirects=False) as client:
            for attempt in range(2):
                try:
                    response = await client.post(ISSUER + "/api/accounts/oauth/revoke", data={
                        "token": session["refresh_token"], "token_type_hint": "refresh_token",
                        "client_id": data["client_id"],
                    })
                    if response.status_code < 500:
                        return response.status_code == 200
                except httpx.HTTPError:
                    pass
                if not attempt:
                    await asyncio.sleep(.5)
        return False


def api_error(status: int, body: dict, request_id: str | None = None) -> ModelError:
    error = body.get("error") or body
    code = error.get("code") if isinstance(error, dict) else None
    detail = {
        LIMIT_CODE: LIMIT,
        "subscription_sharing_route_not_supported": "当前连接不支持此请求路径。",
        "subscription_sharing_invalid_user": "无法验证订阅身份，请检查账号和套餐授权。",
        "chatpass_v2_scope_not_authorized": DENIED,
        "chatpass_v2_invalid_authorization_context": DENIED,
        "subscription_sharing_user_not_eligible": "当前账号或工作空间不支持共享 ChatGPT 套餐。",
        "subscription_sharing_unsupported_capability": "该套餐不支持请求中的模型或功能。",
        "subscription_sharing_usage_unavailable": "暂时无法检查套餐用量，请稍后再试。",
    }.get(str(code)) or {401: RECONNECT, 403: "请检查 ChatGPT 套餐授权、工作空间与服务地区。",
                       429: "请求受限，请稍后重试或检查用量 " + USAGE_URL}.get(status, "ChatGPT 请求失败。")
    fields = [f"HTTP {status}", code, error.get("param") if isinstance(error, dict) else None, request_id]
    error_type = UsageLimitError if code == LIMIT_CODE else ModelError
    return error_type(detail + " (" + ", ".join(str(x)[:120] for x in fields if x) + ")")


class Login:
    """A short-lived loopback listener keeps authorization codes out of uvicorn access logs."""

    def __init__(self, accounts: Accounts, profile: str | None, account: dict, host: str):
        self.accounts, self.profile = accounts, profile
        self.id = uuid.uuid4().hex
        self.client_id = account.get("client_id", DYNAMIC)
        self.host = host
        self.state = secrets.token_urlsafe(32)
        self.nonce = secrets.token_urlsafe(32)
        self.verifier = secrets.token_urlsafe(64)
        self.hint = account.get("session", {}).get("id_token")
        self.consent = bool(self.hint and PLAN_SCOPE not in account["session"]["scopes"])
        self.status = "waiting"
        self.granted = self.welcome = self.claimed = False
        self.error = ""
        self.exchange_task = None

    async def listen(self) -> dict:
        self.server = await asyncio.start_server(self._request, "127.0.0.1", 0, limit=16384)
        self.address = "127.0.0.1:" + str(self.server.sockets[0].getsockname()[1])
        self.redirect = "http://" + self.address + "/auth/callback"
        self.timer = asyncio.get_running_loop().call_later(300, self._expire)
        return {"id": self.id, "url": "http://" + self.address + "/start/" + self.id}

    def authorize_url(self):
        digest = hashlib.sha256(self.verifier.encode("ascii")).digest()
        params = {
            "client_id": self.client_id, "response_type": "code", "redirect_uri": self.redirect,
            "scope": SCOPES, "resource": RESOURCE, "state": self.state, "nonce": self.nonce,
            "ext_agent_host_id": self.host, "code_challenge_method": "S256",
            "code_challenge": base64.urlsafe_b64encode(digest).decode().rstrip("="),
        }
        if self.client_id == DYNAMIC:
            params["agent_name_hint"] = "Mini Harness"
        if self.hint:
            params["id_token_hint"] = self.hint
        if self.consent:
            params["prompt"] = "consent"
        return AUTHORIZE + "?" + urlencode(params)

    def _finish(self, status, error=""):
        self.status, self.error = status, error
        self.hint = self.verifier = self.nonce = self.state = None
        self.timer.cancel()
        self.server.close()

    def _expire(self):
        if self.status == "waiting":
            self._finish("error", "ChatGPT 登录已超时，请重试。")
            if self.exchange_task:
                self.exchange_task.cancel()

    async def stop(self):
        if self.status == "waiting":
            self._finish("cancelled", "登录已取消。")
            if self.exchange_task:
                self.exchange_task.cancel()
                await asyncio.gather(self.exchange_task, return_exceptions=True)
        await self.server.wait_closed()

    async def _callback(self, query: str):
        params = parse_qs(query, max_num_fields=24, keep_blank_values=True)
        if (self.claimed or self.status != "waiting" or len(params.get("state", [])) != 1
                or not secrets.compare_digest(params["state"][0].encode(), self.state.encode())):
            return False
        self.claimed = True
        self.exchange_task = asyncio.current_task()
        try:
            if params.get("iss", [ISSUER]) != [ISSUER]:
                raise ModelError("登录响应的签发方不匹配。")
            if "error" in params:
                raise ModelError("ChatGPT 授权已取消，原模型配置未变。")
            ids = params.get("client_id", [self.client_id])
            if (len(ids) != 1 or not ids[0] or ids[0] == DYNAMIC or len(ids[0]) > 512
                    or (self.client_id != DYNAMIC and ids[0] != self.client_id)
                    or len(params.get("code", [])) != 1 or not params["code"][0]):
                raise ModelError("ChatGPT 返回的授权信息不完整或账号不匹配。")
            await self.accounts.exchange(self, ids[0], params["code"][0])
            self._finish("complete")
        except ModelError as error:
            self._finish("error", str(error))
        except (httpx.HTTPError, Timeout, OSError, ValueError):
            self._finish("error", UNAVAILABLE)
        finally:
            self.exchange_task = None
        return True

    async def _request(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        # Only accept a bounded, bodyless GET. No access logging, cookies or external assets.
        try:
            raw = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=5)
            first, *headers = raw.decode("ascii").split("\r\n")
            method, target, _ = first.split(" ")
            hosts = [h.partition(":")[2].strip() for h in headers if h.lower().startswith("host:")]
            if method != "GET" or hosts != [self.address] or self.status != "waiting":
                return
            url = urlsplit(target)
            status, location, message = "400 Bad Request", "", "登录请求无效，请返回 Mini Harness。"
            if url.path == "/start/" + self.id and not self.claimed:
                status, location, message = "302 Found", "Location: " + self.authorize_url() + "\r\n", ""
            elif url.path == "/auth/callback" and await self._callback(url.query):
                status = "200 OK"
                message = ("登录完成，请返回 Mini Harness 选择模型。" if self.granted else
                           "授权未完成，请返回 Mini Harness 查看详情。")
            body = ("<!doctype html><html lang=zh-CN><meta charset=utf-8><title>Mini Harness</title>"
                    "<main><h1>Mini Harness</h1><p>" + message + "</p></main></html>").encode()
            writer.write((f"HTTP/1.1 {status}\r\n{location}Cache-Control: no-store\r\n"
                          "Content-Type: text/html; charset=utf-8\r\nReferrer-Policy: no-referrer\r\n"
                          "Content-Security-Policy: default-src 'none'; frame-ancestors 'none'\r\n"
                          f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n").encode() + body)
            await writer.drain()
        except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, TimeoutError, ValueError, OSError):
            pass
        finally:
            writer.close()
