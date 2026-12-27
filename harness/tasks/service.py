"""Durable tracking and lifecycle management for background shell tasks."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from uuid import uuid4

from harness.storage.sqlite import Conflict, NotFound
from workers.common.shell import kill_process_group, pid_alive, read_log_tail

logger = logging.getLogger(__name__)


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="microseconds")


class BackgroundTaskService:
    def __init__(self, store, workers, agent):
        self.store = store
        self.workers = workers
        self.agent = agent
        with store.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS background_tasks (
                    id TEXT PRIMARY KEY,
                    session_id TEXT NOT NULL,
                    run_id TEXT NOT NULL,
                    worker_id TEXT,
                    command TEXT NOT NULL,
                    pid INTEGER,
                    log_path TEXT,
                    is_daemon INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL,
                    exit_code INTEGER,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    ended_at TEXT,
                    notified INTEGER NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS background_tasks_status ON background_tasks(status, created_at);
                CREATE INDEX IF NOT EXISTS background_tasks_session ON background_tasks(session_id, created_at);
            """)

    def record(self, *, task_id: str, session_id: str, run_id: str, worker_id: str | None,
               command: str, pid: int | None, log_path: str | None, is_daemon: bool,
               status: str = "running", exit_code: int | None = None) -> dict:
        ts = _now()
        ended = ts if status != "running" else None
        with self.store.connect() as db:
            db.execute(
                """INSERT INTO background_tasks
                   (id, session_id, run_id, worker_id, command, pid, log_path, is_daemon,
                    status, exit_code, created_at, updated_at, ended_at, notified)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)""",
                (task_id, session_id, run_id, worker_id, command, pid, log_path,
                 int(bool(is_daemon)), status, exit_code, ts, ts, ended),
            )
        return self.get(task_id)

    def new_task_id(self) -> str:
        return f"bg-{uuid4().hex[:12]}"

    def list(self, *, session_id: str | None = None, status: str | None = None, limit: int = 100) -> list[dict]:
        clauses, params = [], []
        if session_id:
            clauses.append("session_id = ?")
            params.append(session_id)
        if status:
            clauses.append("status = ?")
            params.append(status)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, min(limit, 500)))
        with self.store.connect() as db:
            rows = db.execute(
                f"SELECT * FROM background_tasks {where} ORDER BY created_at DESC LIMIT ?",
                params,
            ).fetchall()
        return [self._serialize(dict(row)) for row in rows]

    def get(self, task_id: str) -> dict:
        with self.store.connect() as db:
            row = db.execute("SELECT * FROM background_tasks WHERE id = ?", (task_id,)).fetchone()
        if row is None:
            raise NotFound("Background task not found.")
        return self._serialize(dict(row))

    @staticmethod
    def _serialize(row: dict) -> dict:
        row["is_daemon"] = bool(row["is_daemon"])
        row["notified"] = bool(row["notified"])
        return row

    async def logs(self, task_id: str, *, tail: int = 200) -> dict:
        task = self.get(task_id)
        rpc = getattr(self.workers, "task_rpc", None)
        if callable(rpc):
            result = await rpc(task.get("worker_id"), "task.logs", {
                "task_id": task_id, "log_path": task.get("log_path"), "tail_lines": tail,
            })
            if isinstance(result, dict):
                return {"task": task, "output": result.get("output", "")}
        return {"task": task, "output": read_log_tail(task.get("log_path"), max_lines=tail)}

    async def kill(self, task_id: str) -> dict:
        task = self.get(task_id)
        if task["status"] != "running":
            return task
        rpc = getattr(self.workers, "task_rpc", None)
        killed = False
        if callable(rpc):
            result = await rpc(task.get("worker_id"), "task.kill", {
                "task_id": task_id, "pid": task.get("pid"),
            })
            killed = isinstance(result, dict)
        if not killed and task.get("pid"):
            await kill_process_group(task["pid"])
        ts = _now()
        with self.store.connect() as db:
            db.execute(
                "UPDATE background_tasks SET status='killed', updated_at=?, ended_at=?, notified=1 WHERE id=?",
                (ts, ts, task_id),
            )
        return self.get(task_id)

    async def reconcile_on_startup(self) -> None:
        """Check persisted running tasks after server restart; keep live daemons running."""
        for task in self.list(status="running", limit=500):
            if task.get("pid") and pid_alive(task["pid"]):
                logger.info("Retaining live background task %s (pid=%s, daemon=%s)",
                            task["id"], task["pid"], task["is_daemon"])
                continue
            ts = _now()
            with self.store.connect() as db:
                db.execute(
                    "UPDATE background_tasks SET status='completed', updated_at=?, ended_at=? WHERE id=? AND status='running'",
                    (ts, ts, task["id"]),
                )

    async def poll_once(self) -> int:
        """Refresh running task statuses and auto-wake Agent when non-daemon tasks finish."""
        finished_count = 0
        rpc = getattr(self.workers, "task_rpc", None)
        for task in self.list(status="running", limit=200):
            live_status = "running"
            exit_code = None
            output = ""
            if callable(rpc):
                res = await rpc(task.get("worker_id"), "task.status", {
                    "task_id": task["id"], "pid": task.get("pid"),
                    "log_path": task.get("log_path"), "tail_lines": 80,
                })
                if isinstance(res, dict):
                    live_status = res.get("status", "running")
                    exit_code = res.get("exit_code")
                    output = res.get("output", "")
                elif task.get("pid") and not pid_alive(task["pid"]):
                    live_status = "exited"
            elif task.get("pid") and not pid_alive(task["pid"]):
                live_status = "exited"

            if live_status == "running":
                continue

            final_status = "failed" if (exit_code not in (None, 0)) else "completed"
            ts = _now()
            with self.store.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                updated = db.execute(
                    """UPDATE background_tasks
                       SET status=?, exit_code=?, updated_at=?, ended_at=?
                       WHERE id=? AND status='running'""",
                    (final_status, exit_code, ts, ts, task["id"]),
                )
                if not updated.rowcount:
                    continue
            finished_count += 1
            if not task["is_daemon"] and not task["notified"]:
                if not output and task.get("log_path"):
                    output = read_log_tail(task["log_path"], max_lines=80)
                await self._wake_agent(task, final_status, exit_code, output)
        # Retry pending wakeups for non-daemon tasks whose session was previously busy.
        with self.store.connect() as db:
            pending = db.execute(
                """SELECT * FROM background_tasks
                   WHERE is_daemon=0 AND notified=0 AND status IN ('completed', 'failed')
                   ORDER BY ended_at LIMIT 50"""
            ).fetchall()
        for row in pending:
            task = self._serialize(dict(row))
            output = read_log_tail(task.get("log_path"), max_lines=80)
            await self._wake_agent(task, task["status"], task.get("exit_code"), output)
        return finished_count

    async def _wake_agent(self, task: dict, status: str, exit_code: int | None, output: str) -> None:
        try:
            parent = self.store.get(task["run_id"])
            # A detached job must not wake a personal plan or silently switch to the API key.
            if parent["status"] == "cancelled" or (parent.get("model_provider_id") or "").startswith("siwc-"):
                with self.store.connect() as db:
                    db.execute("UPDATE background_tasks SET notified=1 WHERE id=?", (task["id"],))
                return
            snippet = output.strip()[-2000:] if output else "(no output)"
            summary = (
                f"后台任务已完成（系统自动通知）。\n"
                f"- task_id: `{task['id']}`\n"
                f"- 命令: `{task['command'][:300]}`\n"
                f"- 状态: `{status}` (exit_code={exit_code})\n\n"
                f"最近日志：\n```\n{snippet}\n```\n"
                "请向用户简明汇报结果；如果失败请简要分析原因。"
            )
            try:
                created = self.store.create(
                    summary, task["session_id"], None, parent["approval_mode"],
                    route_by_tool=bool(parent.get("route_by_tool")),
                    channel=parent.get("channel", "web"),
                )
            except Conflict:
                # Defer wakeup until the active run in this session finishes.
                return
            with self.store.connect() as db:
                db.execute("UPDATE background_tasks SET notified=1 WHERE id=?", (task["id"],))
            if self.agent is not None:
                self.agent.schedule(created["id"])
        except Exception:
            logger.exception("Failed to wake agent for background task %s", task["id"])
