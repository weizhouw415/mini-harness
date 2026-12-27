from __future__ import annotations

import asyncio
import json
import logging
import re
import tempfile
from collections.abc import Callable
from hashlib import sha256
from mimetypes import guess_extension
from pathlib import Path
from sqlite3 import Connection
from time import time
from typing import Annotated
from uuid import NAMESPACE_URL, uuid4, uuid5

from pydantic import BaseModel, ConfigDict, Field, SecretStr, StrictBool, StringConstraints, model_validator

from harness.artifacts.files import MAX_FILE_BYTES, MAX_UPLOAD_BYTES, MAX_UPLOADS, file_name
from harness.channels.feishu_progress import progress_card
from harness.channels.feishu_schedules import ScheduledFeishuOutbox
from harness.channels.feishu_transport import (
    RESOURCE_KEY, FeishuCardUnavailable, FeishuReplyUnavailable, FeishuTransportError,
)
from harness.config import ModelConfig
from harness.core.llm import ModelError
from harness.model_selection import ModelOption, api_options, plan_options, resolve_model
from harness.siwc import Accounts, LIMIT, USAGE_URL
from harness.storage.sqlite import Conflict, NotFound, RunStore


logger = logging.getLogger(__name__)

# 撞上未结束任务时最多等多久（前一条跑完会自动接上）
CONFLICT_WAIT_SECONDS = 90
AppID = Annotated[str, StringConstraints(strip_whitespace=True, max_length=128, pattern=r"^(cli_[A-Za-z0-9_]+)?$")]
OpenID = Annotated[str, StringConstraints(strip_whitespace=True, max_length=128, pattern=r"^ou_[A-Za-z0-9_]+$")]
MAX_TASK_LENGTH = 16_000
REPLY_CHARS = 5_000
PROGRESS_INTERVAL = 3
APPROVAL_COMMAND = re.compile(r"/(approve|deny)\s+([a-f0-9]{12})", re.IGNORECASE)
SLASH_COMMAND = re.compile(r"/([a-z][a-z0-9_-]*)(?:\s+(.*))?", re.IGNORECASE | re.DOTALL)
COMMAND_HELP = (
    "/new — 开启新会话，之前的对话仍可在网页查看\n"
    "/model — 查看当前模型\n"
    "/model list — 列出已配置模型\n"
    "/model <编号或名称> — 切换当前会话的模型\n"
    "/model chatgpt — 使用本机绑定给本人的 ChatGPT 套餐\n"
    "/model default — 跟随全局 API 默认模型\n"
    "/status — 查看任务状态和当前模型\n"
    "/stop — 取消当前任务\n"
    "/help — 查看指令列表\n"
    "/approve <审批码> 或 /deny <审批码> — 处理一次待审批操作"
)
TASK_STATES = {
    "queued": "等待执行", "running": "执行中", "awaiting_approval": "等待审批", "paused": "已暂停",
    "completed": "已完成", "failed": "任务失败", "cancelled": "已取消",
}


def markdown_card(text: str, buttons: list[dict] | None = None, *, reply_body: bool = False) -> dict:
    markdown = {"tag": "markdown", "content": text}
    card = {"schema": "2.0", "body": {"elements": [markdown, *(buttons or [])]}}
    if reply_body:
        markdown["text_size"] = "reply_body"
        card["config"] = {"style": {"text_size": {
            "reply_body": {"default": "heading", "pc": "normal", "mobile": "heading"},
        }}}
    return card


def approval_code(run_id: str, call_id: str) -> str:
    return sha256(f"{run_id}:{call_id}".encode()).hexdigest()[:12]


def approval_cards(run: dict) -> list[dict]:
    approval = run["approval"]
    arguments = json.dumps(approval["arguments"], ensure_ascii=False, indent=2)
    call_id = approval["call_id"]
    code = approval_code(run["id"], call_id)
    reason = approval.get("reason")
    reason_text = f"{reason}\n\n" if reason else ""
    text = (f"**等待审批 · {approval['tool']}**\n\n{reason_text}```json\n{arguments}\n```\n\n"
            f"- `/approve {code}` 同意本次\n"
            f"- `/deny {code}` 拒绝本次")
    buttons = [
        {"tag": "button", "type": style, "text": {"tag": "plain_text", "content": label}, "behaviors": [
            {"type": "callback", "value": {"run_id": run["id"], "call_id": call_id,
                                           "approved": approved}}
        ]}
        for approved, label, style in [(True, "同意本次", "primary"), (False, "拒绝", "danger")]
    ]
    parts = list(markdown_parts(text))
    return [markdown_card(part, buttons if index == len(parts) - 1 else None)
            for index, part in enumerate(parts)]


def markdown_parts(text: str):
    fence = ""
    opening = ""
    part = ""
    for line in text.splitlines(keepends=True):
        marker = re.match(r"^ {0,3}(`{3,}|~{3,})([^\r\n]*)", line) if len(line) < 128 else None
        original_line = line
        while line:
            if len(part) + len(line) <= REPLY_CHARS:
                part += line
                break
            if part and part != opening:
                yield part + ("\n" + fence if fence else "")
                part = opening
            else:
                room = REPLY_CHARS - len(part)
                yield part + line[:room] + ("\n" + fence if fence else "")
                part, line = opening, line[room:]
        if marker:
            delimiter, suffix = marker.groups()
            if not fence:
                fence, opening = delimiter, original_line.rstrip("\r\n") + "\n"
            elif delimiter.startswith(fence) and not suffix.strip():
                fence = opening = ""
    if part:
        yield part


class FeishuSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: StrictBool
    app_id: AppID
    app_secret: SecretStr | None = Field(default=None, max_length=512)
    allowed_open_ids: list[OpenID] = Field(max_length=100)

    @model_validator(mode="before")
    @classmethod
    def ignore_legacy_approval_settings(cls, data):
        if isinstance(data, dict):
            return {key: value for key, value in data.items() if key not in {"approval_mode", "approval_buttons"}}
        return data


def _attachment(kind: str, content: dict) -> dict:
    key = content.get("image_key" if kind == "image" else "file_key")
    if not isinstance(key, str) or not RESOURCE_KEY.fullmatch(key):
        raise ValueError("飞书附件缺少有效的资源标识，请重新发送。")
    name = content.get("file_name")
    return {"kind": kind, "key": key, "name": name if isinstance(name, str) else ""}


def _message_task(kind: str, content: dict) -> tuple[str, list[dict]]:
    if kind == "text":
        text = content.get("text")
        if isinstance(text, str) and text.strip():
            return text.strip(), []
    elif kind in {"image", "file", "audio", "media"}:
        return "", [_attachment(kind, content)]
    elif kind == "post":
        if "content" not in content:
            # Received posts are usually already localized. Also handle a locale wrapper.
            content = next((item for item in content.values()
                            if isinstance(item, dict) and isinstance(item.get("content"), list)), {})
        title = content.get("title")
        lines = [title] if isinstance(title, str) and title.strip() else []
        resources = {}
        rows = content.get("content")
        for row in rows if isinstance(rows, list) else []:
            parts = []
            for element in row if isinstance(row, list) else []:
                if not isinstance(element, dict):
                    continue
                tag = element.get("tag")
                if tag in ("img", "media", "file", "audio"):
                    resource = _attachment("image" if tag == "img" else tag, element)
                    resources.setdefault((resource["kind"], resource["key"]), resource)
                else:
                    text = element.get("text", element.get("href") if tag == "a" else None)
                    if isinstance(text, str):
                        parts.append(text)
                    href = element.get("href")
                    if tag == "a" and isinstance(href, str) and isinstance(text, str) and text != href:
                        parts.append(f" ({href})")
            lines.append("".join(parts))
        if len(resources) > MAX_UPLOADS:
            raise ValueError("每条消息最多可附带 8 个文件，请拆分后重发。")
        task = "\n".join(lines).strip()
        if task or resources:
            return task, list(resources.values())
    if kind == "sticker":
        raise ValueError("收到表情包。飞书暂未提供表情包下载，请以图片形式发送。")
    raise ValueError("收到消息，但无法读取这种消息的内容。请以文字、图片或文件形式重新发送。")


def _attachment_name(resource: dict, reported_name: str, mime: str) -> str:
    kind = resource["kind"]
    for name in (resource["name"], reported_name):
        try:
            if not name.lower().startswith(".upload-"):
                name = file_name(name)
                if kind == "file" or Path(name).suffix:
                    return name
        except ValueError:
            continue
    extension = {"image/jpeg": ".jpg", "audio/opus": ".opus"}.get(mime)
    if not extension and mime != "application/octet-stream":
        extension = guess_extension(mime)
    default = {"image": ".png", "audio": ".opus", "media": ".mp4", "file": ".bin"}
    return kind + (extension or default[kind])


class FeishuInbox:
    def __init__(self, store: RunStore):
        self.store = store
        with store.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS feishu_inbox (
                    run_id TEXT PRIMARY KEY,
                    app_id TEXT NOT NULL,
                    message_id TEXT NOT NULL,
                    sender TEXT NOT NULL,
                    task TEXT NOT NULL,
                    reply_key TEXT,
                    reply_parts INTEGER NOT NULL DEFAULT 0,
                    finished INTEGER NOT NULL DEFAULT 0,
                    UNIQUE(app_id, message_id)
                );
                CREATE INDEX IF NOT EXISTS feishu_inbox_sender ON feishu_inbox(app_id, sender);
                CREATE INDEX IF NOT EXISTS feishu_inbox_pending ON feishu_inbox(app_id, sender) WHERE finished = 0;
                CREATE TABLE IF NOT EXISTS feishu_active_sessions (
                    app_id TEXT NOT NULL,
                    sender TEXT NOT NULL,
                    session_id TEXT NOT NULL REFERENCES sessions(id),
                    PRIMARY KEY (app_id, sender)
                );
                CREATE TABLE IF NOT EXISTS feishu_resources (
                    id TEXT PRIMARY KEY REFERENCES run_files(id),
                    resource_key TEXT,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    delivered INTEGER NOT NULL DEFAULT 0
                );
            """)
            columns = {row["name"] for row in db.execute("PRAGMA table_info(feishu_inbox)")}
            for name, definition in (("reaction_id", "TEXT"), ("progress_message_id", "TEXT"),
                                     ("command_reply", "TEXT"), ("cancel_run_id", "TEXT"),
                                     ("attachments", "TEXT"),
                                     ("timeline_seq", "INTEGER NOT NULL DEFAULT 0"),
                                     ("progress_start", "INTEGER NOT NULL DEFAULT 0"),
                                     ("progress_seq", "INTEGER NOT NULL DEFAULT 0"),
                                     ("progress_at", "REAL NOT NULL DEFAULT 0")):
                if name not in columns:
                    db.execute(f"ALTER TABLE feishu_inbox ADD COLUMN {name} {definition}")

    def enqueue(self, app_id: str, message_id: str, sender: str, task: str, attachments: list[dict] | None = None):
        with self.store.connect() as db:
            db.execute("""
                INSERT INTO feishu_inbox(run_id, app_id, message_id, sender, task, attachments) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(app_id, message_id) DO NOTHING
            """, (uuid4().hex, app_id, message_id, sender, task, json.dumps(attachments) if attachments else None))

    def enqueue_command(self, app_id: str, message_id: str, sender: str,
                        respond: Callable[[Connection], str], *, stop: bool = False):
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM feishu_inbox WHERE app_id = ? AND message_id = ?",
                          (app_id, message_id)).fetchone():
                return
            target = self.unfinished_task(db, app_id, sender) if stop else None
            cancel_run_id = target["run_id"] if target and target["started"] else None
            if target and not target["started"]:
                db.execute("UPDATE feishu_inbox SET finished = 1, task = '', attachments = NULL WHERE run_id = ?", (target["run_id"],))
            reply = ("已取消等待执行的任务。" if target else "当前没有可取消的任务。") if stop else respond(db)
            db.execute("""
                INSERT INTO feishu_inbox(run_id, app_id, message_id, sender, task, reaction_id, command_reply,
                                        cancel_run_id)
                VALUES (?, ?, ?, ?, '', '', ?, ?)
            """, (uuid4().hex, app_id, message_id, sender, reply, cancel_run_id))

    def cancel_acknowledged(self, run_id: str, reply: str):
        with self.store.connect() as db:
            db.execute("UPDATE feishu_inbox SET cancel_run_id = NULL, command_reply = ? WHERE run_id = ?",
                       (reply, run_id))

    def is_pending(self, run_id: str) -> bool:
        with self.store.connect() as db:
            return db.execute("SELECT 1 FROM feishu_inbox WHERE run_id = ? AND finished = 0",
                              (run_id,)).fetchone() is not None

    def pending(self, app_id: str) -> list[dict]:
        with self.store.connect() as db:
            return [dict(row) for row in db.execute("""
                SELECT * FROM feishu_inbox WHERE rowid IN (
                    SELECT min(rowid) FROM feishu_inbox WHERE app_id = ? AND finished = 0
                    GROUP BY sender, command_reply IS NOT NULL
                ) ORDER BY rowid
            """, (app_id,))]

    def reaction_updates(self, app_id: str, allowed: frozenset[str]) -> list[dict]:
        placeholders = ",".join("?" for _ in allowed)
        with self.store.connect() as db:
            return [dict(row) for row in db.execute(f"""
                SELECT run_id, sender, message_id, reaction_id, finished FROM feishu_inbox
                WHERE app_id = ? AND ((finished = 0 AND reaction_id IS NULL AND sender IN ({placeholders}))
                    OR (finished = 1 AND reaction_id <> ''))
                ORDER BY finished, rowid
                LIMIT 100
            """, (app_id, *allowed))]

    def reaction_saved(self, run_id: str, reaction_id: str):
        with self.store.connect() as db:
            db.execute("UPDATE feishu_inbox SET reaction_id = ? WHERE run_id = ?", (reaction_id, run_id))

    def progress_events(self, run_id: str, start: int, after: int) -> list[dict]:
        with self.store.connect() as db:
            rows = db.execute("""
                SELECT seq, type,
                    CASE type
                        WHEN 'tool_result' THEN json_object(
                            'call_id', json_extract(data, '$.call_id'),
                            'result', json_object('error', json_extract(data, '$.result.error'),
                                                  'exit_code', json_extract(data, '$.result.exit_code'),
                                                  'outcome_unknown', json_extract(data, '$.result.outcome_unknown'),
                                                  'content', json_extract(data, '$.result.content')))
                        WHEN 'status' THEN json_object('status', json_extract(data, '$.status'))
                        WHEN 'assistant' THEN json_object('content', json_extract(data, '$.message.content'))
                        ELSE data
                    END AS data
                FROM events
                WHERE run_id = ?1 AND seq > ?2 AND
                      (type IN ('tool_call', 'tool_result', 'status') OR
                       (type = 'assistant' AND json_array_length(data, '$.calls') > 0
                        AND length(trim(json_extract(data, '$.message.content'))) > 0))
                    AND EXISTS (SELECT 1 FROM events WHERE run_id = ?1 AND seq > ?3
                                AND type IN ('tool_call', 'tool_result', 'status', 'assistant'))
                ORDER BY seq
            """, (run_id, start, after)).fetchall()
        return [{**row, "data": json.loads(row["data"])} for row in rows]

    def progress_saved(self, item: dict, seq: int, message_id: str):
        timestamp = time()
        with self.store.connect() as db:
            db.execute("""
                UPDATE feishu_inbox SET progress_seq = ?, progress_at = ?, progress_message_id = ? WHERE run_id = ?
            """, (seq, timestamp, message_id, item["run_id"]))
        item.update(progress_seq=seq, progress_at=timestamp, progress_message_id=message_id)

    def timeline_saved(self, item: dict, seq: int, *, split: bool = False):
        with self.store.connect() as db:
            if split:
                db.execute("""
                    UPDATE feishu_inbox SET progress_start = ?, progress_seq = ?, progress_at = 0,
                        progress_message_id = NULL, timeline_seq = ? WHERE run_id = ?
                """, (seq, seq, seq, item["run_id"]))
                item.update(progress_start=seq, progress_seq=seq, progress_at=0, progress_message_id=None)
            else:
                db.execute("UPDATE feishu_inbox SET timeline_seq = ? WHERE run_id = ?", (seq, item["run_id"]))
        item["timeline_seq"] = seq

    def resource_state(self, file_id: str):
        with self.store.connect() as db:
            return db.execute("SELECT * FROM feishu_resources WHERE id = ?", (file_id,)).fetchone()

    def resource_saved(self, file_id: str, key: str | None, attempts: int, *, delivered: bool = False):
        with self.store.connect() as db:
            db.execute("""
                INSERT INTO feishu_resources(id, resource_key, attempts, delivered) VALUES (?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET resource_key = excluded.resource_key,
                    attempts = excluded.attempts, delivered = excluded.delivered
            """, (file_id, key, attempts, delivered))

    def owns_run(self, app_id: str, sender: str, run_id: str) -> bool:
        with self.store.connect() as db:
            return db.execute("""SELECT 1 FROM feishu_inbox
                              WHERE app_id = ? AND sender = ? AND run_id = ? AND command_reply IS NULL""",
                              (app_id, sender, run_id)).fetchone() is not None

    def waiting_approvals(self, app_id: str, sender: str):
        with self.store.connect() as db:
            return db.execute("""
                SELECT runs.id, runs.approval FROM feishu_inbox JOIN runs ON runs.id = feishu_inbox.run_id
                WHERE app_id = ? AND sender = ? AND runs.status = 'awaiting_approval' AND finished = 0
            """, (app_id, sender)).fetchall()

    def session_for(self, app_id: str, sender: str, *, db: Connection | None = None) -> str | None:
        if db is None:
            with self.store.connect() as connection:
                return self.session_for(app_id, sender, db=connection)
        active = db.execute("""
            SELECT session_id FROM feishu_active_sessions WHERE app_id = ? AND sender = ?
        """, (app_id, sender)).fetchone()
        if active:
            return active["session_id"]
        row = db.execute("""
            SELECT runs.session_id FROM feishu_inbox JOIN runs ON runs.id = feishu_inbox.run_id
            WHERE app_id = ? AND sender = ? ORDER BY feishu_inbox.rowid DESC LIMIT 1
        """, (app_id, sender)).fetchone()
        return row["session_id"] if row else None

    def use_session(self, db: Connection, app_id: str, sender: str, session_id: str):
        db.execute("""
            INSERT INTO feishu_active_sessions(app_id, sender, session_id) VALUES (?, ?, ?)
            ON CONFLICT(app_id, sender) DO UPDATE SET session_id = excluded.session_id
        """, (app_id, sender, session_id))

    def unfinished_task(self, db: Connection, app_id: str, sender: str):
        return db.execute("""
            SELECT i.run_id, r.id IS NOT NULL AS started, COALESCE(r.status, 'queued') AS status
            FROM feishu_inbox i LEFT JOIN runs r ON r.id = i.run_id
            WHERE i.app_id = ? AND i.sender = ? AND i.finished = 0 AND i.command_reply IS NULL
                AND (r.status IS NULL OR r.status IN ('queued', 'running', 'awaiting_approval', 'paused'))
            ORDER BY i.rowid LIMIT 1
        """, (app_id, sender)).fetchone()

    def unfinished_tasks(self, db: Connection, app_id: str, sender: str) -> list[dict]:
        """这个人的所有未结束收件记录（可能不止一条）。"""
        rows = db.execute("""
            SELECT i.run_id, r.id IS NOT NULL AS started, COALESCE(r.status, 'queued') AS status,
                   COALESCE(r.error, '') AS error, i.message_id, i.task
            FROM feishu_inbox i LEFT JOIN runs r ON r.id = i.run_id
            WHERE i.app_id = ? AND i.sender = ? AND i.finished = 0 AND i.command_reply IS NULL
                AND (r.status IS NULL OR r.status IN ('queued', 'running', 'awaiting_approval', 'paused'))
            ORDER BY i.rowid
        """, (app_id, sender)).fetchall()
        return [dict(row) for row in rows]

    def unfinished_status(self, db: Connection, app_id: str, sender: str) -> str | None:
        tasks = self.unfinished_tasks(db, app_id, sender)
        return tasks[0]["status"] if tasks else None

    @staticmethod
    def last_run_status(db: Connection, session_id: str | None) -> str | None:
        row = db.execute("""
            SELECT status FROM runs WHERE session_id = ? ORDER BY created_at DESC, rowid DESC LIMIT 1
        """, (session_id,)).fetchone()
        return row["status"] if row else None

    def delivered(self, run_id: str, key: str, parts: int, *, finished: bool):
        with self.store.connect() as db:
            db.execute("""
                UPDATE feishu_inbox
                SET reply_key = ?, reply_parts = ?, finished = ?,
                    task = CASE WHEN ? THEN '' ELSE task END,
                    attachments = CASE WHEN ? THEN NULL ELSE attachments END
                WHERE run_id = ?
            """, (key, parts, finished, finished, finished, run_id))


class FeishuService:
    def __init__(self, store: RunStore, start_run, transport_factory, decide, *, model_config: ModelConfig,
                 cancel_task, accounts: Accounts | None = None):
        self.accounts = accounts
        self.store = store
        self.start_run = start_run
        self.transport_factory = transport_factory
        self.decide = decide
        self.cancel_task = cancel_task
        self.model_config = model_config
        self.inbox = FeishuInbox(store)
        self.schedule_outbox = ScheduledFeishuOutbox(store)
        self.path = store.directory / "feishu.json"
        try:
            self.config = FeishuSettings.model_validate_json(self.path.read_bytes())
        except FileNotFoundError:
            self.config = FeishuSettings(enabled=False, app_id="", allowed_open_ids=[])
        self._task: asyncio.Task | None = None
        self._lock = asyncio.Lock()
        self._connected = False
        self._connection_error: str | None = None
        self._delivery_error: str | None = None
        self._recovered = False
        self._conflict_since: dict[str, float] = {}

    def status(self) -> dict:
        config = self.config
        error = self._connection_error or self._delivery_error
        status = "disabled"
        if config.enabled:
            status = "error" if error else "connected" if self._connected else "connecting"
        return {"enabled": config.enabled, "app_id": config.app_id,
                "has_app_secret": bool(config.app_secret), "allowed_open_ids": config.allowed_open_ids,
                "approval_mode": "auto", "approval_buttons": True,
                "status": status, "error": error}

    async def save(self, config: FeishuSettings, *, expected: FeishuSettings | None = None):
        async with self._lock:
            if expected is not None and self.config is not expected:
                raise Conflict("飞书配置已更改，请重新生成二维码。")
            secret = config.app_secret
            if secret is None and config.app_id == self.config.app_id:
                secret = self.config.app_secret
            if secret is not None and not secret.get_secret_value().strip():
                secret = None
            config = config.model_copy(update={"app_secret": secret,
                                               "allowed_open_ids": sorted(set(config.allowed_open_ids))})
            if config.enabled and not (config.app_id and secret and config.allowed_open_ids):
                raise ValueError("启用飞书需要 App ID、App Secret 和至少一个允许的用户 Open ID。")
            data = config.model_dump(exclude={"app_secret"})
            data["app_secret"] = secret.get_secret_value().strip() if secret else None
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.path.parent,
                                             prefix=".feishu-", delete=False) as file:
                path = Path(file.name)
                try:
                    json.dump(data, file, ensure_ascii=False)
                    file.close()
                    path.replace(self.path)
                finally:
                    path.unlink(missing_ok=True)
            await self.stop()
            self.config = FeishuSettings.model_validate(data)
            if self.accounts and (binding := self.accounts.feishu_binding()):
                if not self._binding_enabled(binding):
                    self.accounts.unbind_feishu(binding["id"])
            self.start()

    async def refresh_connection(self, *, expected: FeishuSettings):
        async with self._lock:
            if self.config is not expected:
                raise Conflict("飞书配置已更改，请重新生成二维码。")
            await self.stop()
            self.start()

    def start(self):
        if self.config.enabled and self._task is None:
            self._task = asyncio.create_task(self._run(self.config), name="feishu")

    async def stop(self):
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None
        self._connected = False
        self._connection_error = None
        self._delivery_error = None

    def _binding_enabled(self, binding: dict) -> bool:
        return (self.config.enabled and binding["app_id"] == self.config.app_id
                and binding["open_id"] in self.config.allowed_open_ids)

    def _plan_options(self, app_id: str, sender: str) -> list[ModelOption]:
        if not self.accounts:
            return []
        try:
            binding = self.accounts.feishu_binding()
            if not binding or not self._binding_enabled(binding) or (
                    app_id != binding["app_id"] or sender != binding["open_id"]):
                return []
            profile = next((p for p in self.accounts.status()["profiles"] if p["id"] == binding["id"]), None)
            return plan_options(profile, binding["model"]) if profile else []
        except ModelError:
            # A broken personal registration must not disable API model commands.
            return []

    def check_plan_run(self, run: dict):
        # Check the original direct message again on resume and before each model call.
        # A schedule or a background wakeup cannot inherit plan access from a session.
        binding = self.accounts.feishu_binding() if self.accounts else None
        if (not binding or not self._binding_enabled(binding) or run["channel"] != "feishu"
                or run["model_provider_id"] != binding["id"]
                or not self.inbox.owns_run(binding["app_id"], binding["open_id"], run["id"])):
            raise ModelError("此任务没有可用的飞书个人套餐授权。")
        self.accounts.check_model(binding["id"], run["model_id"])

    @staticmethod
    def _model_label(provider: dict) -> str:
        return ModelOption(provider.get("id", ""), provider.get("name", ""), provider.get("model", "")).label

    def _current_model(self, provider_id: str | None, model_id: str | None,
                       plans: list[ModelOption]) -> str:
        if (provider_id or "").startswith("siwc-"):
            chosen = next((p for p in plans if p.provider_id == provider_id and p.model == model_id), None)
            return f"{chosen.label}（本会话）" if chosen else "个人套餐不可用，请在本机检查绑定或发送 /model default。"
        provider = self.model_config.provider(provider_id)
        if provider:
            chosen = {**provider, "model": model_id} if model_id in provider.get("models", []) else provider
            return f"{self._model_label(chosen)}（本会话）"
        return f"{self._model_label(self.model_config.values)}（默认）"

    def _slash_reply(self, db: Connection, app_id: str, sender: str, name: str, argument: str) -> str:
        if name in {"approve", "deny"}:
            return f"用法：/{name} <审批卡片中的审批码>"
        if name in {"help", "commands"}:
            return COMMAND_HELP if not argument else f"用法：/{name}"
        if name == "stop":
            return "用法：/stop"
        if name not in {"new", "model", "status"}:
            return "未知指令。发送 /help 查看可用指令。"
        if name in {"new", "status"} and argument:
            return f"用法：/{name}"

        session_id = self.inbox.session_for(app_id, sender, db=db)
        provider_id = self.store.session_provider(session_id, db=db) if session_id else None
        model_id = self.store.session_model(session_id, db=db) if session_id else None
        plans = self._plan_options(app_id, sender) if name in {"model", "status"} else []
        current = self._current_model(provider_id, model_id, plans)
        if name == "status":
            state = (self.inbox.unfinished_status(db, app_id, sender)
                     or self.inbox.last_run_status(db, session_id))
            status = TASK_STATES.get(state, "暂无任务")
            hint = ("\n这个任务已经暂停了，可以发 /stop 取消，或发 /new 直接开新会话。"
                    if state == "paused" else "")
            return f"任务状态：{status}{hint}\n当前模型：{current}"
        if name == "new":
            # 新会话天然有独立的 run 命名空间，所以任何情况下都允许开新会话。
            # 旧会话里已经没有活着的任务（paused / 孤儿记录）就先清理掉，再切换。
            leftovers = self.inbox.unfinished_tasks(db, app_id, sender)
            active = [task["status"] for task in leftovers if task["started"]
                      and task["status"] in ("queued", "running", "awaiting_approval")]
            self._discard_stale_runs(db, leftovers)
            session_id = self.store.create_session("feishu", db=db)
            self.inbox.use_session(db, app_id, sender, session_id)
            if active:
                return "已开启新会话。上一个任务还在跑，发 /stop 可以取消。"
            return "已开启新会话。之前的对话可在网页查看。"
        if not argument:
            return (f"当前模型：{current}\n"
                    "发送 /model list 查看可用模型，或 /model default 恢复默认模型。")

        choices = api_options(self.model_config) + plans
        selector = argument.casefold()
        if selector == "list":
            if not choices:
                return "尚未配置可用模型，请先在网页添加模型。"
            lines = [f"{index}. {option.label}" for index, option in enumerate(choices, start=1)]
            if plans:
                lines.append("发送 /model chatgpt 使用本人的 ChatGPT 套餐。")
            return "\n".join([f"当前模型：{current}", *lines, "发送 /model <编号> 切换当前会话的模型。"])
        if self.inbox.unfinished_status(db, app_id, sender):
            return "还有任务未结束。处理完后再切换模型。"
        if selector == "default":
            if session_id:
                self.store.set_session_provider(session_id, None, db=db)
            return f"当前会话已恢复使用默认模型：{self._model_label(self.model_config.values)}"

        try:
            selected = resolve_model(choices, argument)
        except ValueError as error:
            if selector == "chatgpt" and not plans:
                return "请先在本机「设置 → 模型供应商 → ChatGPT 套餐」登录并绑定本人飞书。"
            return f"{error}发送 /model list 查看选项。"
        if selected.limited:
            return LIMIT
        if selected.plan:
            try:
                self.accounts.check_model(selected.provider_id, selected.model)
            except ModelError:
                return "该套餐模型不可用，请在本机刷新模型后重新选择。"
        if session_id is None:
            session_id = self.store.create_session("feishu", db=db)
            self.inbox.use_session(db, app_id, sender, session_id)
        self.store.set_session_provider(session_id, selected.provider_id, model_id=selected.model, db=db)
        usage = f"\n将使用本人的 ChatGPT 套餐额度或积分。管理用量 {USAGE_URL}" if selected.plan else ""
        return f"当前会话模型已切换为：{selected.label}{usage}"

    async def _run(self, config: FeishuSettings):
        allowed = frozenset(config.allowed_open_ids)
        retry_delay = 1
        reaction_wake = asyncio.Event()

        def on_action(sender, value):
            run_id, call_id, approved = (value.get(key) for key in ("run_id", "call_id", "approved"))
            if (
                self.config is not config or not isinstance(sender, str) or sender not in allowed
                or not isinstance(run_id, str) or not isinstance(call_id, str) or type(approved) is not bool
                or value.get("scope", "once") != "once"
                or not (self.inbox.owns_run(config.app_id, sender, run_id)
                        or self.schedule_outbox.owns_run(config.app_id, sender, run_id))
            ):
                return {"toast": {"type": "error", "content": "你无权审批此任务。"}}
            try:
                self.decide(run_id, call_id, approved)
            except (NotFound, Conflict):
                return {"toast": {"type": "info", "content": "此审批已处理或已失效。"}}
            message = "已同意执行" if approved else "已拒绝执行"
            return {"toast": {"type": "success", "content": message},
                    "card": {"type": "raw", "data": markdown_card(message)}}

        def acknowledge(message_id: str, outcome: dict):
            reply = asyncio.create_task(self._ack_approval(transport, message_id, outcome))
            approval_replies.add(reply)
            reply.add_done_callback(approval_replies.discard)

        async def receive(message_id: str, sender: str, kind: str, content: dict):
            if self.config is not config or sender not in allowed:
                return
            try:
                task, attachments = _message_task(kind, content)
            except ValueError as error:
                reply = str(error)
                self.inbox.enqueue_command(config.app_id, message_id, sender, lambda _: reply)
                return
            if kind == "text":
                if re.fullmatch(r"/(?:approval\s+manual|approve-session(?:\s+.*)?)", task, flags=re.IGNORECASE):
                    acknowledge(message_id, {"toast": {"content": "飞书使用自动审批，高风险操作需要逐次确认。"}})
                    return
                if command := APPROVAL_COMMAND.fullmatch(task):
                    value = {}
                    pending_items = (self.inbox.waiting_approvals(config.app_id, sender)
                                     + self.schedule_outbox.waiting_approvals(config.app_id, sender))
                    for pending in pending_items:
                        call_id = json.loads(pending["approval"])["call_id"]
                        if approval_code(pending["id"], call_id) == command[2].lower():
                            value = {"run_id": pending["id"], "call_id": call_id,
                                     "approved": command[1].lower() == "approve"}
                            break
                    outcome = on_action(sender, value) if value else {
                        "toast": {"content": "此审批已处理或已失效。"}}
                    acknowledge(message_id, outcome)
                    return
                if command := SLASH_COMMAND.fullmatch(task):
                    name, argument = command[1].lower(), (command[2] or "").strip()
                    self._clear_paused_blocker(config.app_id, sender)
                    self.inbox.enqueue_command(config.app_id, message_id, sender,
                                               lambda db: self._slash_reply(db, config.app_id, sender, name, argument),
                                               stop=name == "stop" and not argument)
                    return
            # 新消息进来时就地清掉「被重启打断、还占着会话」的旧任务
            self._clear_paused_blocker(config.app_id, sender)
            self.inbox.enqueue(config.app_id, message_id, sender, task[:MAX_TASK_LENGTH + 1], attachments)
            reaction_wake.set()

        def set_connected(connected: bool):
            nonlocal retry_delay
            if self.config is config:
                self._connected = connected
                if connected:
                    retry_delay = 1
                    self._connection_error = None

        while True:
            tasks = []
            approval_replies = set()
            try:
                assert config.app_secret is not None
                transport = self.transport_factory(config.app_id, config.app_secret.get_secret_value())
                tasks = [asyncio.create_task(transport.run(receive, set_connected, on_action=on_action)),
                         asyncio.create_task(self._deliver(config.app_id, allowed, transport)),
                         asyncio.create_task(self._reactions(config.app_id, allowed, transport, reaction_wake))]
                done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    task.result()
                self._connection_error = "飞书长连接已断开，正在重连。"
            except Exception as error:
                logger.warning("Feishu connection failed (%s)", type(error).__name__)
                self._connection_error = (str(error) if isinstance(error, FeishuTransportError)
                                          else "飞书连接失败。请检查应用凭证、长连接设置及网络。")
            finally:
                self._connected = False
                tasks.extend(approval_replies)
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
            await asyncio.sleep(retry_delay)
            retry_delay = min(retry_delay * 2, 30)

    async def _ack_approval(self, transport, message_id: str, outcome: dict):
        try:
            await transport.reply(message_id, outcome["toast"]["content"],
                                  uuid5(NAMESPACE_URL, f"mini-harness/feishu/{message_id}/approval").hex)
        except FeishuTransportError:
            logger.warning("Could not send Feishu approval acknowledgement")

    async def _reactions(self, app_id: str, allowed: frozenset[str], transport, wake: asyncio.Event):
        while True:
            wake.clear()
            if self._connected:
                for item in self.inbox.reaction_updates(app_id, allowed):
                    if item["finished"]:
                        try:
                            await transport.remove_typing(item["message_id"], item["reaction_id"])
                        except FeishuTransportError:
                            continue
                        self.inbox.reaction_saved(item["run_id"], "")
                    else:
                        try:
                            reaction_id = await transport.add_typing(item["message_id"])
                        except FeishuTransportError as error:
                            logger.warning("Could not add Feishu typing reaction (%s)", error.code)
                            reaction_id = ""
                        self.inbox.reaction_saved(item["run_id"], reaction_id)
            try:
                await asyncio.wait_for(wake.wait(), timeout=1)
            except TimeoutError:
                pass

    async def _deliver(self, app_id: str, allowed: frozenset[str], transport):
        inflight: dict[str, asyncio.Task] = {}
        try:
            while True:
                error = None
                for run_id, task in list(inflight.items()):
                    if task.done():
                        del inflight[run_id]
                        if not task.cancelled():
                            error = task.exception() or error
                self._delivery_error = (str(error) if isinstance(error, FeishuTransportError)
                                        else "飞书任务处理失败，正在重试。" if error else None)
                if error:
                    logger.warning("Feishu message processing failed (%s)", type(error).__name__)
                    await asyncio.sleep(4)
                if self._connected:
                    if not self._recovered:
                        self._recovered = True
                        await self._recover_once(transport)
                    for item in self.inbox.pending(app_id):
                        run_id = item["run_id"]
                        if item["sender"] in allowed and run_id not in inflight:
                            inflight[run_id] = asyncio.create_task(self._process(item, transport))
                    self.schedule_outbox.reconcile(app_id, allowed)
                    for item in self.schedule_outbox.pending(app_id, allowed):
                        run_id = item["run_id"]
                        if run_id not in inflight:
                            inflight[run_id] = asyncio.create_task(self._process_scheduled(item, transport))
                # A file upload can be slow. Keep the command lane (including /stop) responsive.
                await asyncio.sleep(1)
        finally:
            for task in inflight.values():
                task.cancel()
            await asyncio.gather(*inflight.values(), return_exceptions=True)

    async def _scheduled_message(self, item, transport, key, text, *, card=None):
        state = self.schedule_outbox.message(item["run_id"], key)
        if state and state["sent_at"]:
            return
        message_uuid = uuid5(NAMESPACE_URL, f"mini-harness/feishu/schedule/{item['run_id']}/{key}").hex
        await transport.send_user(item["recipient"], text, message_uuid, card=card)
        self.schedule_outbox.sent(item["run_id"], key)

    async def _scheduled_file(self, item, transport, file):
        key = "file:" + file["id"]
        state = self.schedule_outbox.message(item["run_id"], key)
        if state and state["sent_at"]:
            return
        try:
            metadata, path = self.store.run_file(item["run_id"], file["id"])
        except NotFound:
            await self._scheduled_message(item, transport, key, f"附件「{file['name']}」不可用，请在网页查看。")
            return
        if metadata["source"] != "output":
            return
        if metadata["size"] == 0:
            await self._scheduled_message(item, transport, key, f"附件「{metadata['name']}」为空，请在网页下载。")
            return
        resource_key = state["resource_key"] if state else None
        if not resource_key:
            resource_key = await transport.upload_resource(path, metadata["name"], metadata["mime_type"])
            self.schedule_outbox.resource_saved(item["run_id"], key, resource_key)
        message_uuid = uuid5(NAMESPACE_URL, f"mini-harness/feishu/schedule/{item['run_id']}/{key}").hex
        await transport.send_user_resource(item["recipient"], message_uuid, resource_key)
        self.schedule_outbox.sent(item["run_id"], key)

    async def _process_scheduled(self, item, transport):
        status, run_id = item["run_status"], item["run_id"]
        try:
            if status == "awaiting_approval":
                run = self.store.get(run_id)
                if run["status"] != "awaiting_approval" or not run["approval"]:
                    return
                for index, card in enumerate(approval_cards(run)):
                    text = f"**定时任务 · {item['name']}**\n\n" + card["body"]["elements"][0]["content"]
                    card["body"]["elements"][0]["content"] = text
                    await self._scheduled_message(item, transport, f"approval:{run['approval']['call_id']}:{index}", text, card=card)
                self.schedule_outbox.sent(run_id, "approval_done:" + run["approval"]["call_id"])
                self.schedule_outbox.succeeded(run_id)
            elif status == "paused":
                run = self.store.get(run_id)
                if run["status"] != "paused" or run["updated_at"] != item["run_updated_at"]:
                    return
                await self._scheduled_message(item, transport, "paused:" + item["run_updated_at"],
                                              f"定时任务「{item['name']}」已暂停，请在 Mini Harness 网页恢复或取消。")
                self.schedule_outbox.succeeded(run_id)
            elif status in {"completed", "failed", "cancelled"}:
                result = {"completed": item["output"] or "任务已完成。", "failed": "任务失败，请在网页查看运行轨迹。",
                          "cancelled": "任务已取消。"}[status]
                text = f"**定时任务 · {item['name']}**\n\n{result}"
                for index, part in enumerate(markdown_parts(text)):
                    await self._scheduled_message(item, transport, f"result:{index}", part, card=markdown_card(part, reply_body=True))
                outputs = {}
                for file in self.store.files(run_id):
                    if file["source"] == "output" and (file["path"] not in outputs or
                            file["version"] > outputs[file["path"]]["version"]):
                        outputs[file["path"]] = file
                for file in outputs.values():
                    await self._scheduled_file(item, transport, file)
                self.schedule_outbox.succeeded(run_id, finished=True)
        except Exception as error:
            message = str(error) if isinstance(error, FeishuTransportError) else "飞书定时任务投递失败，请检查服务日志。"
            if not isinstance(error, FeishuTransportError):
                logger.exception("Could not deliver scheduled run %s", run_id)
            self.schedule_outbox.failed(run_id, message)
            raise FeishuTransportError(message, code=getattr(error, "code", None)) from error

    async def _process(self, item: dict, transport):
        run_id = item["run_id"]
        if item["command_reply"] is not None:
            reply = item["command_reply"]
            if target := item["cancel_run_id"]:
                try:
                    await self.cancel_task(target)
                    reply = "已取消当前任务。"
                except (Conflict, NotFound):
                    try:
                        cancelled = self.store.get(target)["status"] == "cancelled"
                    except NotFound:
                        cancelled = False
                    reply = "已取消当前任务。" if cancelled else "任务已经结束。"
                self.inbox.cancel_acknowledged(run_id, reply)
            await self._reply(item, transport, "command", reply, finished=True)
            return
        if len(item["task"]) > MAX_TASK_LENGTH:
            if item["reaction_id"] is None:
                return
            await self._reply(item, transport, "too-long", "消息超过 16,000 个字符，请拆分后重发。", finished=True)
            return
        try:
            run = self.store.get(run_id)
        except NotFound:
            if not self.inbox.is_pending(run_id):
                return
            await self._start_message(item, transport)
            return

        status = run["status"]
        terminal = status in {"completed", "failed", "cancelled"}
        if terminal or status in {"running", "awaiting_approval", "paused"}:
            await self._timeline(item, transport, status, flush=terminal)
        if status == "awaiting_approval":
            await self._reply(item, transport, f"approval-once:{run['approval']['call_id']}",
                              "任务正在等待审批。", cards=approval_cards(run))
        elif status == "paused":
            await self._reply(item, transport, f"paused:{run['updated_at']}",
                              "任务已暂停。可以在网页打开会话恢复，或发 /stop 取消；"
                              "想直接开新的就发 /new。")
        elif terminal:
            if item["reaction_id"] is None:
                return
            text = {"completed": run["output"] or "任务已完成。", "failed": "任务失败，详情可在 Mini Harness 网页查看。",
                    "cancelled": "任务已取消。"}[status]
            if status == "failed" and (run.get("model_provider_id") or "").startswith("siwc-"):
                text = (LIMIT if LIMIT in (run["error"] or "") else
                        "ChatGPT 任务失败。请在本机检查授权、模型和飞书绑定，或用 /model default 切回全局 API。")
            await self._reply(item, transport, status, text, finished=True, markdown=status == "completed")

    async def _start_message(self, item: dict, transport):
        run_id = item["run_id"]
        files = []
        remaining = MAX_UPLOAD_BYTES
        try:
            for resource in json.loads(item["attachments"] or "[]"):
                kind = "image" if resource["kind"] == "image" else "file"
                content, reported_name, mime = await transport.download_resource(
                    item["message_id"], resource["key"], kind, limit=min(MAX_FILE_BYTES, remaining),
                )
                files.append((_attachment_name(resource, reported_name, mime), content))
                remaining -= len(content)
                if not self.inbox.is_pending(run_id):
                    return
        except FeishuTransportError as error:
            if self.inbox.is_pending(run_id):
                await self._reply(item, transport, "attachment-error", str(error), finished=True)
            return

        upload_ids = []
        try:
            session_id = self.inbox.session_for(item["app_id"], item["sender"])
            for name, content in files:
                upload_ids.append(self.store.add_upload(name, content)["id"])
            # Reuse the inbox ID so a restart recovers a submitted run.
            self.start_run(item["task"], session_id, run_id, upload_ids=upload_ids)
            self._conflict_since.pop(run_id, None)
        except Conflict:
            # 会话被「重启打断的 paused 任务」占着时，收到新消息就地清掉再重试一次，
            # 完全由消息事件触发，不需要后台轮询。
            if self._clear_paused_blocker(item["app_id"], item["sender"]):
                try:
                    self.start_run(item["task"], session_id, run_id, upload_ids=upload_ids)
                    self._conflict_since.pop(run_id, None)
                    return
                except Conflict:
                    pass
            # 会话里已有未结束的 run：前一条跑完会自动接上，所以先重试；
            # 但久等不下（典型是被重启打断的 paused 任务占着）就必须回话并收尾，
            # 否则这条收件记录会永远挂着，最后把 /new 也一起堵死。
            since = self._conflict_since.setdefault(run_id, time())
            if time() - since >= CONFLICT_WAIT_SECONDS and self.inbox.is_pending(run_id):
                self._conflict_since.pop(run_id, None)
                await self._reply(item, transport, "conflict",
                                  "上一条任务一直没结束（可能被重启打断了）。发 /status 看状态，"
                                  "或发 /stop 取消；想直接开新的就发 /new。",
                                  finished=True)
        finally:
            if upload_ids:
                self.store.discard_unattached_uploads(upload_ids)

    async def _timeline(self, item: dict, transport, status: str, *, flush: bool):
        events = self.inbox.progress_events(item["run_id"], item["progress_start"],
                                            min(item["progress_seq"], item["timeline_seq"]))
        segment = []
        segment_status = "running"
        for event in events:
            seq, kind, data = event["seq"], event["type"], event["data"]
            if kind == "assistant":
                if seq > item["timeline_seq"]:
                    await self._progress(item, transport, [*segment, event], "segment_complete", flush=True)
                    await self._reply(item, transport, f"update:{seq}", data["content"].strip(), markdown=True)
                    self.inbox.timeline_saved(item, seq, split=True)
                segment = []
                continue
            segment.append(event)
            if kind == "status":
                segment_status = data["status"]
            if kind == "tool_result" and seq > item["timeline_seq"]:
                files = [block["artifact_id"] for block in data["result"].get("content") or []
                         if block.get("type") in {"image", "artifact"} and block.get("artifact_id")]
                if files:
                    await self._progress(item, transport, segment, segment_status, flush=True)
                    for file_id in files:
                        await self._resource(item, transport, file_id)
                    self.inbox.timeline_saved(item, seq)
        await self._progress(item, transport, segment, segment_status if events else status, flush=flush)
        if events and events[-1]["seq"] > item["timeline_seq"]:
            self.inbox.timeline_saved(item, events[-1]["seq"])

    async def _resource(self, item: dict, transport, file_id: str):
        state = self.inbox.resource_state(file_id)
        if state and state["delivered"]:
            return
        run_id = item["run_id"]
        try:
            file, path = self.store.run_file(run_id, file_id)
        except NotFound:
            # Only attachments the run actually registered can be sent.
            return
        if file["source"] not in {"preview", "output"}:
            return
        attempts = state["attempts"] if state else 0
        key = state["resource_key"] if state else None
        image = (file["source"] == "preview" and 0 < file["size"] <= 10_000_000
                 and file["mime_type"] in {"image/png", "image/jpeg", "image/webp", "image/gif"})
        failure = "飞书无法上传空文件。" if not file["size"] else "请在 Mini Harness 网页下载。"
        if file["size"] and attempts < 3:
            stage = "上传附件" if key is None else "发送附件消息"
            try:
                if key is None:
                    key = await transport.upload_resource(path, file["name"], file["mime_type"], image=image)
                    self.inbox.resource_saved(file_id, key, attempts)
                stage = "发送附件消息"
                await transport.reply_resource(
                    item["message_id"], uuid5(NAMESPACE_URL, f"mini-harness/feishu/{run_id}/file/{file_id}").hex,
                    key, image=image,
                )
            except FeishuReplyUnavailable:
                self.inbox.resource_saved(file_id, key, attempts, delivered=True)
                return
            except (OSError, FeishuTransportError) as error:
                permission_error = getattr(error, "code", None) in {403, 230027, 99991672, 99991679}
                attempts = 3 if permission_error else attempts + 1
                self.inbox.resource_saved(file_id, key, attempts)
                if attempts < 3:
                    raise
                code = getattr(error, "code", None)
                if permission_error:
                    scopes = getattr(error, "scopes", ())
                    required = f"飞书要求以下应用身份权限之一：{'、'.join(scopes)}。" if scopes else "请检查机器人应用身份权限。"
                    failure = (f"{stage}被飞书拒绝（错误码 {code}）。{required}"
                               "请确认当前机器人应用的权限已获批准并发布生效。当前附件可在 Mini Harness 网页下载。")
                elif code is not None:
                    failure = f"{stage}失败（飞书错误码 {code}），请在 Mini Harness 网页下载。"
            else:
                self.inbox.resource_saved(file_id, key, attempts, delivered=True)
                return
        await self._reply(item, transport, f"file-unavailable:{file_id}",
                          f"附件「{file['name']}」未能发送。{failure}")
        self.inbox.resource_saved(file_id, key, attempts, delivered=True)

    async def _progress(self, item: dict, transport, events: list[dict], status: str, *, flush: bool):
        message_id = item["progress_message_id"]
        if message_id == "" or (not flush and time() - item["progress_at"] < PROGRESS_INTERVAL):
            return
        if not events or events[-1]["seq"] <= item["progress_seq"]:
            return
        card = progress_card(events, status)
        if card is None:
            return
        seq = events[-1]["seq"]
        if message_id is None:
            # A lost reply response leaves the card ID unknown. Reserve the single
            # send before calling Feishu so a restart cannot create another card.
            self.inbox.progress_saved(item, seq, "")
            try:
                message_id = await transport.reply(
                    item["message_id"], "", uuid5(
                        NAMESPACE_URL, f"mini-harness/feishu/{item['run_id']}/progress-card/{item['progress_start']}"
                    ).hex,
                    card=card,
                )
            except FeishuTransportError as error:
                logger.warning("Could not send Feishu tool progress (%s)", error.code)
                return
            if message_id:
                self.inbox.progress_saved(item, seq, message_id)
            return

        try:
            await transport.update_card(message_id, card)
        except FeishuCardUnavailable:
            message_id = ""
        except FeishuTransportError as error:
            logger.warning("Could not update Feishu tool progress (%s)", error.code)
            if not flush:
                seq = item["progress_seq"]
        self.inbox.progress_saved(item, seq, message_id)

    def _discard_stale_runs(self, db: Connection, tasks: list[dict]):
        """把已经没救的收件记录（paused / 没有对应 run）收尾，释放会话。"""
        for task in tasks:
            # 还没开始跑的排队消息保持原样（会在新会话里继续跑）；
            # 只清理永远不会再动的暂停任务。
            if task["started"] and task["status"] == "paused":
                db.execute("UPDATE runs SET status='cancelled', error=?, updated_at=datetime('now') "
                           "WHERE id=? AND status='paused'",
                           ("旧任务未结束，开启新会话时自动取消。", task["run_id"]))
                db.execute("UPDATE feishu_inbox SET finished=1, task='' "
                           "WHERE run_id=? AND finished=0", (task["run_id"],))

    @staticmethod
    def _stub_item(row: dict) -> dict:
        return {"run_id": row["run_id"], "message_id": row["message_id"],
                "reply_key": None, "reply_parts": 0}

    def _clear_paused_blocker(self, app_id: str, sender: str) -> bool:
        """把占着会话的「被重启打断」的 paused 任务就地取消，返回是否清过。"""
        with self.store.connect() as db:
            tasks = self.inbox.unfinished_tasks(db, app_id, sender)
        cleared = False
        for task in tasks:
            if not task["started"] or task["status"] != "paused":
                continue
            if "Server restarted" not in task["error"]:
                continue
            try:
                self.store.transition(task["run_id"], {"paused"}, "cancelled",
                                      error="服务重启打断了任务，收到新消息时自动取消。")
            except Conflict:
                continue
            with self.store.connect() as db:
                db.execute("UPDATE feishu_inbox SET finished=1, task='' "
                           "WHERE run_id=? AND finished=0", (task["run_id"],))
            cleared = True
        return cleared

    async def _recover_once(self, transport):
        """服务启动后跑一次：收拾上次被打断的任务和孤儿收件记录。不做周期轮询。"""
        try:
            with self.store.connect() as db:
                interrupted = [dict(row) for row in db.execute("""
                    SELECT i.run_id, i.message_id FROM feishu_inbox i JOIN runs r ON r.id = i.run_id
                    WHERE i.finished = 0 AND i.command_reply IS NULL
                      AND r.status = 'paused' AND COALESCE(r.error, '') LIKE '%Server restarted%'
                """)]
                orphans = [dict(row) for row in db.execute("""
                    SELECT i.run_id, i.message_id FROM feishu_inbox i
                    LEFT JOIN runs r ON r.id = i.run_id
                    WHERE i.finished = 0 AND i.command_reply IS NULL AND r.id IS NULL
                """)]
            for row in interrupted:
                try:
                    self.store.transition(row["run_id"], {"paused"}, "cancelled",
                                          error="服务重启打断了任务，已自动取消。")
                except Conflict:
                    continue
                await self._reply(self._stub_item(row), transport, "recovered",
                                  "上次任务被重启打断了，已经自动取消。直接继续发消息就好。",
                                  finished=True)
            for row in orphans:
                with self.store.connect() as db:
                    db.execute("UPDATE feishu_inbox SET finished=1, task='' "
                               "WHERE run_id=? AND finished=0", (row["run_id"],))
                await self._reply(self._stub_item(row), transport, "orphan",
                                  "这条消息当时没能启动任务（会话被占着），已自动清理，再发一次就好。",
                                  finished=True)
        except Exception:  # 自愈失败不能影响正常收消息
            logger.exception("Feishu inbox recovery failed")

    async def _reply(self, item: dict, transport, key: str, text: str, *, finished: bool = False,
                     markdown: bool = False, cards: list[dict] | None = None):
        run_id = item["run_id"]
        parts = list(markdown_parts(text)) if markdown else [
            text[index:index + REPLY_CHARS] for index in range(0, len(text), REPLY_CHARS)
        ]
        if cards is not None:
            parts = [card["body"]["elements"][0]["content"] for card in cards]
        sent = item["reply_parts"] if item["reply_key"] == key else 0
        for index in range(sent, len(parts)):
            reply_id = uuid5(NAMESPACE_URL, f"mini-harness/feishu/{run_id}/{key}/{index}").hex
            try:
                content = cards[index] if cards is not None else (
                    markdown_card(parts[index], reply_body=True) if markdown else None
                )
                await transport.reply(item["message_id"], parts[index], reply_id, card=content)
            except FeishuReplyUnavailable:
                # A recalled or deleted source message cannot receive more replies.
                self.inbox.delivered(run_id, key, len(parts), finished=finished)
                return
            self.inbox.delivered(run_id, key, index + 1, finished=finished and index + 1 == len(parts))
            item.update(reply_key=key, reply_parts=index + 1)
