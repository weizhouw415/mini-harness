from __future__ import annotations

import asyncio
import json
import logging
import re
from base64 import b64encode
from collections.abc import Awaitable, Callable
from email.message import Message
from pathlib import Path
from time import monotonic
from urllib.parse import parse_qs, urlsplit

import httpx
from websockets.asyncio.client import connect
from websockets.exceptions import WebSocketException


log = logging.getLogger(__name__)
socket_log = log.getChild("websocket")
socket_log.setLevel(logging.CRITICAL)  # Debug frames and the signed upgrade URL are private.
FEISHU_URL = "https://open.feishu.cn"
MAX_EVENT_BYTES = 1024 * 1024
RESOURCE_KEY = re.compile(r"[A-Za-z0-9_-]{1,256}")
MESSAGE_ID = re.compile(r"om_[a-zA-Z0-9_-]{1,128}")
OPEN_ID = re.compile(r"ou_[a-zA-Z0-9_-]{1,128}")


class FeishuTransportError(RuntimeError):
    """An error with a display-safe message for the settings UI."""

    def __init__(self, message: str, *, code: int | None = None, scopes: tuple[str, ...] = ()):
        super().__init__(message)
        self.code = code
        self.scopes = scopes


class FeishuReplyUnavailable(FeishuTransportError):
    """Feishu rejected the source message as a reply target."""


class FeishuCardUnavailable(FeishuTransportError):
    """The sent card can no longer be updated."""


def _object(value) -> dict:
    return value if isinstance(value, dict) else {}


def _direct_message(payload: bytes, app_id: str) -> tuple[str, str, str, dict] | None:
    data = _object(json.loads(payload))
    header, event = _object(data.get("header")), _object(data.get("event"))
    if header.get("event_type") != "im.message.receive_v1" or header.get("app_id") != app_id:
        return None
    sender, message = _object(event.get("sender")), _object(event.get("message"))
    if sender.get("sender_type") != "user" or message.get("chat_type") != "p2p":
        return None
    message_id, open_id = message.get("message_id"), _object(sender.get("sender_id")).get("open_id")
    if (not isinstance(message_id, str) or not MESSAGE_ID.fullmatch(message_id)
            or not isinstance(open_id, str) or not OPEN_ID.fullmatch(open_id)):
        return None
    kind, raw = message.get("message_type"), message.get("content")
    try:
        content = _object(json.loads(raw)) if isinstance(raw, str) else {}
    except ValueError:
        content = {}
    return message_id, open_id, kind if isinstance(kind, str) else "", content


def _ping_interval(config: object) -> int:
    interval = _object(config).get("PingInterval")
    return interval if type(interval) is int and 1 <= interval <= 600 else 120


class FeishuTransport:
    def __init__(self, app_id: str, app_secret: str):
        self.app_id = app_id
        self._app_secret = app_secret
        self._tenant_token = ""
        self._token_expiry = 0.0
        self._token_lock = asyncio.Lock()

    async def _post(self, http: httpx.AsyncClient, path: str, operation: str, *, method="POST", **kwargs) -> dict:
        try:
            response = await http.request(method, path, **kwargs)
            payload = _object(response.json())
        except (httpx.HTTPError, ValueError):
            raise FeishuTransportError(f"{operation}失败，请检查飞书网络连接。") from None
        code = payload.get("code")
        if not response.is_success or type(code) is not int or code != 0:
            code = code if type(code) is int and code != 0 else response.status_code
            violations = _object(payload.get("error")).get("permission_violations")
            scopes = tuple(item["subject"] for item in violations
                           if isinstance(item, dict) and item.get("type") == "action_scope_required"
                           and isinstance(item.get("subject"), str)
                           and re.fullmatch(r"[a-zA-Z0-9_:.-]{1,100}", item["subject"])) if isinstance(violations, list) else ()
            raise FeishuTransportError(f"{operation}失败（飞书错误码 {code}）。", code=code, scopes=scopes)
        return payload

    async def run(self, receive: Callable[[str, str, str, dict], Awaitable[None]],
                  set_connected: Callable[[bool], None], *, on_action=None) -> None:
        # Reuse the SDK's wire format. Its client owns a blocking event loop and
        # the high-level async channel acknowledges messages before dispatch.
        try:
            from lark_channel.ws.pb.pbbp2_pb2 import Frame
            from lark_channel.ws.pb.google.protobuf.message import DecodeError
        except ImportError:
            raise FeishuTransportError("缺少飞书 SDK。请使用 mini-harness local 重新启动，或重新安装 mini-harness。") from None

        async with httpx.AsyncClient(base_url=FEISHU_URL, timeout=10) as http:
            payload = await self._post(http, "/callback/ws/endpoint", "获取飞书长连接地址",
                                       headers={"locale": "zh"},
                                       json={"AppID": self.app_id, "AppSecret": self._app_secret})
        endpoint = _object(payload.get("data"))
        url = endpoint.get("URL")
        try:
            parsed = urlsplit(url if isinstance(url, str) else "")
            service_id = int(parse_qs(parsed.query)["service_id"][0])
            host = parsed.hostname or ""
            if (parsed.scheme != "wss" or (host != "feishu.cn" and not host.endswith(".feishu.cn"))
                    or parsed.username is not None or parsed.password is not None):
                raise ValueError
        except (ValueError, KeyError):
            raise FeishuTransportError("飞书返回了无效的长连接地址。") from None

        interval = _ping_interval(endpoint.get("ClientConfig"))
        fragments: dict[str, tuple[float, list[bytes | None]]] = {}
        try:
            async with connect(url, open_timeout=10, close_timeout=3, max_size=MAX_EVENT_BYTES,
                               logger=socket_log) as ws:
                set_connected(True)
                next_ping = 0.0
                while True:
                    now = monotonic()
                    if now >= next_ping:
                        ping = Frame(SeqID=0, LogID=0, service=service_id, method=0)
                        ping.headers.add(key="type", value="ping")
                        await ws.send(ping.SerializeToString())
                        next_ping = now + interval
                    try:
                        async with asyncio.timeout(max(0, next_ping - monotonic())):
                            raw = await ws.recv()
                    except TimeoutError:
                        continue
                    if not isinstance(raw, bytes):
                        continue
                    frame = Frame()
                    frame.ParseFromString(raw)
                    headers = {item.key: item.value for item in frame.headers}
                    if frame.method == 0 and headers.get("type") == "pong" and frame.payload:
                        interval = _ping_interval(json.loads(frame.payload))
                        next_ping = min(next_ping, monotonic() + interval)
                    elif frame.method == 1 and headers.get("type") in {"event", "card"}:
                        await self._handle_event(ws, frame, headers, fragments, receive, on_action)
        except (OSError, ValueError, TimeoutError, WebSocketException, DecodeError):
            raise FeishuTransportError("飞书长连接已中断，请检查网络、应用凭证和事件订阅。") from None
        finally:
            set_connected(False)

    async def _handle_event(self, ws, frame, headers, fragments, receive, on_action) -> None:
        started = monotonic()
        response = {"code": 200}
        try:
            payload = self._event_payload(frame.payload, headers, fragments, started)
            if payload is None:
                return
            message = _direct_message(payload, self.app_id)
            if message is not None:
                await receive(*message)
            elif on_action:
                data = _object(json.loads(payload))
                header, event = _object(data.get("header")), _object(data.get("event"))
                if header.get("app_id") == self.app_id and header.get("event_type") == "card.action.trigger":
                    sender = _object(event.get("operator")).get("open_id")
                    value = _object(_object(event.get("action")).get("value"))
                    result = on_action(sender, value)
                    response["data"] = b64encode(json.dumps(result, ensure_ascii=False).encode()).decode()
        except Exception:
            log.warning("Could not accept Feishu event")
            response = {"code": 500}
        frame.headers.add(key="biz_rt", value=str(int((monotonic() - started) * 1000)))
        frame.payload = json.dumps(response).encode()
        await ws.send(frame.SerializeToString())

    @staticmethod
    def _event_payload(payload: bytes, headers, fragments, now: float) -> bytes | None:
        total = int(headers.get("sum", "1"))
        if total == 1:
            return payload
        index, frame_id = int(headers["seq"]), headers["message_id"]
        if not 1 < total <= 64 or not 0 <= index < total:
            raise ValueError("Invalid Feishu frame fragments")
        for old_id, (expires, _) in tuple(fragments.items()):
            if expires <= now:
                del fragments[old_id]
        if len(fragments) >= 16 and frame_id not in fragments:
            raise ValueError("Too many incomplete Feishu frames")
        _, parts = fragments.setdefault(frame_id, (now + 5, [None] * total))
        if len(parts) != total:
            raise ValueError("Mismatched Feishu frame fragments")
        parts[index] = payload
        if sum(len(part) for part in parts if part is not None) > MAX_EVENT_BYTES:
            del fragments[frame_id]
            raise ValueError("Feishu event exceeds size limit")
        if None in parts:
            return None
        del fragments[frame_id]
        return b"".join(part for part in parts if part is not None)

    async def _auth_headers(self, http: httpx.AsyncClient) -> dict[str, str]:
        async with self._token_lock:
            if monotonic() >= self._token_expiry:
                result = await self._post(http, "/open-apis/auth/v3/tenant_access_token/internal",
                                          "获取飞书应用访问令牌",
                                          json={"app_id": self.app_id, "app_secret": self._app_secret})
                token, expire = result.get("tenant_access_token"), result.get("expire")
                if not isinstance(token, str) or not token or type(expire) is not int or expire <= 0:
                    raise FeishuTransportError("飞书返回了无效的应用访问令牌。")
                self._tenant_token = token
                self._token_expiry = monotonic() + max(0, expire - 60)
            return {"Authorization": f"Bearer {self._tenant_token}"}

    async def _authenticated_request(self, path: str, operation: str, *, timeout=10, **kwargs) -> dict:
        async with httpx.AsyncClient(base_url=FEISHU_URL, timeout=timeout) as http:
            return await self._post(http, path, operation, headers=await self._auth_headers(http), **kwargs)

    async def download_resource(self, message_id: str, key: str, kind: str, *, limit: int) -> tuple[bytes, str, str]:
        if not MESSAGE_ID.fullmatch(message_id) or not RESOURCE_KEY.fullmatch(key) or kind not in {"image", "file"}:
            raise FeishuTransportError("飞书附件标识无效。")
        path = f"/open-apis/im/v1/messages/{message_id}/resources/{key}"
        try:
            async with asyncio.timeout(60), httpx.AsyncClient(base_url=FEISHU_URL, timeout=15) as http:
                headers = await self._auth_headers(http)
                async with http.stream("GET", path, params={"type": kind}, headers=headers) as response:
                    mime = response.headers.get("content-type", "").partition(";")[0].strip().lower()
                    content = bytearray()
                    is_error = not response.is_success
                    max_bytes = min(limit, 64 * 1024) if is_error else limit
                    async for chunk in response.aiter_bytes():
                        if len(content) + len(chunk) > max_bytes:
                            if is_error:
                                break
                            raise FeishuTransportError("附件超过单个 20 MiB 或合计 40 MiB 的限制。")
                        content.extend(chunk)
                    if is_error:
                        code = response.status_code
                        try:
                            reported = _object(json.loads(content)).get("code")
                            if type(reported) is int and reported:
                                code = reported
                        except ValueError:
                            pass
                        if response.status_code in {401, 403} or code in {99991672, 99991679}:
                            raise FeishuTransportError("无法读取飞书附件，请为机器人开通并发布消息读取和资源权限（im:message:readonly、im:resource）。",
                                                       code=code)
                        raise FeishuTransportError(f"下载飞书附件失败（飞书错误码 {code}）。", code=code)
                    disposition = Message()
                    disposition["Content-Disposition"] = response.headers.get("content-disposition", "")
                    return bytes(content), disposition.get_filename() or "", mime
        except (httpx.RequestError, TimeoutError):
            raise FeishuTransportError("下载飞书附件超时或连接中断，请重发附件。") from None

    async def _message_request(self, message_id: str, operation: str, *, suffix: str = "", **kwargs) -> dict:
        if not MESSAGE_ID.fullmatch(message_id):
            raise FeishuTransportError("无效的飞书消息 ID。")
        path = f"/open-apis/im/v1/messages/{message_id}"
        if suffix:
            path += f"/{suffix}"
        return await self._authenticated_request(path, operation, **kwargs)

    async def _send_reply(self, message_id: str, uuid: str, kind: str, content: dict) -> dict:
        payload = {"msg_type": kind, "uuid": uuid, "content": json.dumps(content, ensure_ascii=False)}
        try:
            return await self._message_request(message_id, "回复飞书消息", suffix="reply", json=payload)
        except FeishuTransportError as error:
            if error.code in {230011, 230054, 230111}:
                raise FeishuReplyUnavailable(str(error), code=error.code) from None
            raise

    async def reply(self, message_id: str, text: str, uuid: str, *, card: dict | None = None) -> str | None:
        try:
            result = await self._send_reply(message_id, uuid, "interactive" if card is not None else "text",
                                            card if card is not None else {"text": text})
        except FeishuTransportError as error:
            if card is None or error.code != 230099 or not text:
                raise
            return await self.reply(message_id, text, uuid + "-text")
        sent_id = _object(result.get("data")).get("message_id")
        if isinstance(sent_id, str) and MESSAGE_ID.fullmatch(sent_id):
            return sent_id
        return None

    async def _send_user(self, open_id: str, uuid: str, kind: str, content: dict) -> dict:
        if not isinstance(open_id, str) or not OPEN_ID.fullmatch(open_id):
            raise FeishuTransportError("无效的飞书用户 Open ID。")
        payload = {"receive_id": open_id, "msg_type": kind, "uuid": uuid,
                   "content": json.dumps(content, ensure_ascii=False)}
        return await self._authenticated_request("/open-apis/im/v1/messages", "发送飞书消息",
                                                 params={"receive_id_type": "open_id"}, json=payload)

    async def send_user(self, open_id: str, text: str, uuid: str, *, card: dict | None = None) -> str | None:
        try:
            result = await self._send_user(open_id, uuid, "interactive" if card is not None else "text",
                                           card if card is not None else {"text": text})
        except FeishuTransportError as error:
            if card is None or error.code != 230099 or not text:
                raise
            return await self.send_user(open_id, text, uuid + "-text")
        sent_id = _object(result.get("data")).get("message_id")
        return sent_id if isinstance(sent_id, str) and MESSAGE_ID.fullmatch(sent_id) else None

    async def send_user_resource(self, open_id: str, uuid: str, key: str, *, image: bool = False):
        kind = "image" if image else "file"
        await self._send_user(open_id, uuid, kind, {f"{kind}_key": key})

    async def upload_resource(self, path: Path, name: str, mime_type: str, *, image: bool = False) -> str:
        if image:
            endpoint, field, data = "images", "image", {"image_type": "message"}
        else:
            suffix = Path(name).suffix.lower().lstrip(".")
            file_type = {"pptx": "ppt", "docx": "doc", "xlsx": "xls"}.get(suffix, suffix)
            if file_type not in {"ppt", "doc", "xls", "pdf", "mp4", "opus"}:
                file_type = "stream"
            endpoint, field, data = "files", "file", {"file_name": name, "file_type": file_type}
        with path.open("rb") as stream:
            result = await self._authenticated_request(
                f"/open-apis/im/v1/{endpoint}", "上传飞书附件", timeout=30,
                data=data, files={field: (name, stream, mime_type)},
            )
        key = _object(result.get("data")).get(f"{field}_key")
        if not isinstance(key, str) or not key:
            raise FeishuTransportError("飞书未返回附件标识。")
        return key

    async def reply_resource(self, message_id: str, uuid: str, key: str, *, image: bool = False):
        kind = "image" if image else "file"
        await self._send_reply(message_id, uuid, kind, {f"{kind}_key": key})

    async def update_card(self, message_id: str, card: dict) -> None:
        try:
            await self._message_request(message_id, "更新飞书消息卡片", method="PATCH",
                                        json={"content": json.dumps(card, ensure_ascii=False, separators=(",", ":"))})
        except FeishuTransportError as error:
            if error.code in {230011, 230031, 230110, 404}:
                raise FeishuCardUnavailable(str(error), code=error.code) from None
            raise

    async def add_typing(self, message_id: str) -> str:
        result = await self._message_request(message_id, "添加飞书消息表情", suffix="reactions",
                                             json={"reaction_type": {"emoji_type": "Typing"}})
        reaction = _object(result.get("data")).get("reaction_id")
        if not isinstance(reaction, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", reaction):
            raise FeishuTransportError("飞书返回了无效的表情 ID。")
        return reaction

    async def remove_typing(self, message_id: str, reaction_id: str):
        if not re.fullmatch(r"[A-Za-z0-9_-]+", reaction_id):
            raise FeishuTransportError("无效的飞书表情 ID。")
        try:
            await self._message_request(message_id, "移除飞书消息表情",
                                        suffix=f"reactions/{reaction_id}", method="DELETE")
        except FeishuTransportError as error:
            if error.code not in {230110, 231003, 231004, 231005, 231011, 404}:
                raise
