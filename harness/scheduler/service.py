"""Schedule management and transactional creation of ordinary runs."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from harness.channels.feishu_transport import OPEN_ID
from harness.scheduler.triggers import ScheduleError, duration, next_after, parse_local_time, parse_time, previous_cron, stamp, timezone, validate_cron
from harness.storage.sqlite import Conflict, NotFound


class ScheduleService:
    def __init__(self, store, agent, *, clock=None):
        self.store, self.agent = store, agent
        self.clock = clock or (lambda: datetime.now(UTC))
        self.feishu_settings = lambda: None
        with store.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS schedules (
                    id TEXT PRIMARY KEY, name TEXT NOT NULL, task TEXT NOT NULL,
                    schedule_type TEXT NOT NULL, schedule_value TEXT NOT NULL, timezone TEXT NOT NULL,
                    status TEXT NOT NULL, session_id TEXT NOT NULL REFERENCES sessions(id),
                    source_session_id TEXT, owner_type TEXT NOT NULL, owner_id TEXT NOT NULL,
                    worker_id TEXT, approval_mode TEXT NOT NULL, next_run_at TEXT,
                    last_run_at TEXT, max_runs INTEGER, run_count INTEGER NOT NULL DEFAULT 0,
                    delivery_channel TEXT NOT NULL DEFAULT 'web', delivery_app_id TEXT, delivery_recipient TEXT,
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS schedules_due ON schedules(status, next_run_at);
                CREATE TABLE IF NOT EXISTS schedule_executions (
                    id TEXT PRIMARY KEY, schedule_id TEXT NOT NULL REFERENCES schedules(id),
                    run_id TEXT REFERENCES runs(id), scheduled_at TEXT, triggered_at TEXT NOT NULL,
                    trigger_type TEXT NOT NULL, status TEXT NOT NULL, reason TEXT
                );
                CREATE UNIQUE INDEX IF NOT EXISTS schedule_occurrence ON schedule_executions(schedule_id, scheduled_at)
                    WHERE trigger_type IN ('scheduled', 'catchup');
                CREATE INDEX IF NOT EXISTS schedule_history ON schedule_executions(schedule_id, triggered_at);
                CREATE TABLE IF NOT EXISTS schedule_feishu_deliveries (
                    run_id TEXT PRIMARY KEY REFERENCES runs(id), schedule_id TEXT NOT NULL REFERENCES schedules(id),
                    app_id TEXT NOT NULL, recipient TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
                    attempts INTEGER NOT NULL DEFAULT 0, next_retry_at TEXT, last_error TEXT,
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL, delivered_at TEXT
                );
                CREATE INDEX IF NOT EXISTS schedule_feishu_pending ON schedule_feishu_deliveries(app_id, status, next_retry_at);
                CREATE TABLE IF NOT EXISTS schedule_feishu_messages (
                    run_id TEXT NOT NULL REFERENCES schedule_feishu_deliveries(run_id), message_key TEXT NOT NULL,
                    resource_key TEXT, sent_at TEXT, PRIMARY KEY(run_id, message_key)
                );
            """)
            db.execute("BEGIN IMMEDIATE")
            columns = {row["name"] for row in db.execute("PRAGMA table_info(schedules)")}
            if "delivery_channel" not in columns:
                db.execute("ALTER TABLE schedules ADD COLUMN delivery_channel TEXT NOT NULL DEFAULT 'web'")
                db.execute("ALTER TABLE schedules ADD COLUMN delivery_app_id TEXT")
                db.execute("ALTER TABLE schedules ADD COLUMN delivery_recipient TEXT")
                # Existing Feishu-created schedules keep their verified app and sender.
                db.execute("""UPDATE schedules SET delivery_channel='feishu',
                    delivery_app_id=json_extract(owner_id, '$[0]'), delivery_recipient=json_extract(owner_id, '$[1]')
                    WHERE owner_type='feishu' AND CASE WHEN json_valid(owner_id) THEN
                      json_type(owner_id)='array' AND json_array_length(owner_id)=2
                      AND json_type(owner_id, '$[0]')='text' AND json_type(owner_id, '$[1]')='text'
                    ELSE 0 END""")

    @staticmethod
    def _owner(run, db):
        if run is None:
            return None
        scheduled = db.execute("""SELECT s.owner_type, s.owner_id FROM schedule_executions e
            JOIN schedules s ON s.id = e.schedule_id WHERE e.run_id = ?""", (run["id"],)).fetchone()
        if scheduled:
            return scheduled["owner_type"], scheduled["owner_id"]
        if run["channel"] == "web":
            return ("web", "web")
        # Identity must come from the verified inbox, never from model arguments.
        row = db.execute("SELECT app_id, sender FROM feishu_inbox WHERE run_id = ?", (run["id"],)).fetchone()
        if row is None:
            raise ScheduleError("Could not verify the Feishu user for this schedule.")
        return ("feishu", json.dumps([row["app_id"], row["sender"]], ensure_ascii=False))

    @staticmethod
    def _fetch(db, schedule_id, owner=None, *, include_deleted=False):
        row = db.execute("SELECT * FROM schedules WHERE id = ?", (schedule_id,)).fetchone()
        if (row is None or (row["status"] == "deleted" and not include_deleted)
                or (owner is not None and (row["owner_type"], row["owner_id"]) != owner)):
            raise NotFound("Schedule not found.")
        return dict(row)

    def _delivery_status(self, execution):
        app_id = execution.pop("delivery_run_app_id", None)
        recipient = execution.pop("delivery_run_recipient", None)
        if not execution.get("delivery_status") or execution["delivery_status"] == "delivered":
            return execution
        config = self.feishu_settings()
        error = None
        if config is None or not config.enabled:
            error = "飞书接入已停用，重新启用后会继续发送。"
        elif config.app_id != app_id:
            error = "当前飞书应用已更换，原应用的投递仍在等待。"
        elif recipient not in config.allowed_open_ids:
            error = "接收人不在当前飞书允许名单中。"
        if error:
            execution["delivery_status"], execution["delivery_error"] = "blocked", error
        return execution

    def _latest(self, db, row):
        last = db.execute("""SELECT e.*, r.status AS run_status, r.output, r.error,
                d.status AS delivery_status, d.last_error AS delivery_error, d.delivered_at,
                d.app_id AS delivery_run_app_id, d.recipient AS delivery_run_recipient
            FROM schedule_executions e LEFT JOIN runs r ON r.id = e.run_id
            LEFT JOIN schedule_feishu_deliveries d ON d.run_id=e.run_id
            WHERE e.schedule_id = ? ORDER BY e.triggered_at DESC, e.rowid DESC LIMIT 1""", (row["id"],)).fetchone()
        row["latest_execution"] = self._delivery_status(dict(last)) if last else None
        return row

    def list(self, run=None):
        with self.store.connect() as db:
            owner = self._owner(run, db)
            if owner is None:
                rows = db.execute("SELECT * FROM schedules WHERE status != 'deleted' ORDER BY created_at DESC").fetchall()
            else:
                rows = db.execute("SELECT * FROM schedules WHERE status != 'deleted' AND owner_type = ? AND owner_id = ? ORDER BY created_at DESC", owner).fetchall()
            return [self._latest(db, dict(row)) for row in rows]

    def get(self, schedule_id, run=None):
        with self.store.connect() as db:
            return self._latest(db, self._fetch(db, schedule_id, self._owner(run, db)))

    def history(self, schedule_id, run=None, *, limit=50):
        if not 1 <= limit <= 200:
            raise ScheduleError("History limit must be between 1 and 200.")
        with self.store.connect() as db:
            self._fetch(db, schedule_id, self._owner(run, db), include_deleted=True)
            rows = db.execute("""SELECT e.*, r.status AS run_status, r.output, r.error,
                    d.status AS delivery_status, d.last_error AS delivery_error, d.delivered_at,
                    d.app_id AS delivery_run_app_id, d.recipient AS delivery_run_recipient
                FROM schedule_executions e LEFT JOIN runs r ON r.id = e.run_id
                LEFT JOIN schedule_feishu_deliveries d ON d.run_id=e.run_id
                WHERE e.schedule_id = ? ORDER BY e.triggered_at DESC, e.rowid DESC LIMIT ?""", (schedule_id, limit))
            return [self._delivery_status(dict(row)) for row in rows]

    def _definition(self, fields, current=None):
        now = self.clock()
        name = fields.get("name", current["name"] if current else None)
        task = fields.get("task", current["task"] if current else None)
        if not isinstance(name, str) or not name.strip() or len(name) > 256:
            raise ScheduleError("Name must contain 1 to 256 characters.")
        if not isinstance(task, str) or not task.strip() or len(task) > 16000:
            raise ScheduleError("Task must contain 1 to 16000 characters.")
        zone = fields.get("timezone", current["timezone"] if current else "Asia/Shanghai")
        timezone(zone)
        mode = fields.get("approval_mode", current["approval_mode"] if current else "auto")
        if mode not in {"manual", "auto", "allow"}:
            raise ScheduleError("Invalid approval mode.")
        maximum = fields.get("max_runs", current["max_runs"] if current else None)
        if maximum is not None and (type(maximum) is not int or not 1 <= maximum <= 1000000):
            raise ScheduleError("max_runs must be an integer between 1 and 1000000.")
        if current and maximum is not None and maximum < current["run_count"]:
            raise ScheduleError("max_runs cannot be less than the number of scheduled runs already started.")
        worker = fields.get("worker_id", current["worker_id"] if current else None)
        if worker is not None and (not isinstance(worker, str) or not worker.strip() or len(worker) > 256):
            raise ScheduleError("Invalid worker ID.")
        specified = [(key, fields[key]) for key in ("cron", "every", "at", "in", "local_at") if fields.get(key) is not None]
        if len(specified) > 1 or (not current and not specified):
            raise ScheduleError("Specify exactly one of cron, every, at or in.")
        if specified:
            key, value = specified[0]
            if not isinstance(value, str):
                raise ScheduleError("The time expression must be a string.")
            if key == "cron":
                kind, value = "cron", validate_cron(value)
                next_time = next_after(kind, value, zone, now)
            elif key == "every":
                duration(value)
                kind, next_time = "interval", now + timedelta(seconds=duration(value))
            else:
                kind = "once"
                next_time = (parse_time(value) if key == "at" else parse_local_time(value, zone) if key == "local_at"
                             else now + timedelta(seconds=duration(value, minimum=1)))
                if next_time <= now:
                    raise ScheduleError("The one-time execution must be in the future.")
                value = stamp(next_time)
        else:
            kind, value = current["schedule_type"], current["schedule_value"]
            next_time = parse_time(current["next_run_at"]) if current["next_run_at"] else None
            if "timezone" in fields and kind == "cron":
                next_time = next_after(kind, value, zone, now)
        return {"name": name.strip(), "task": task.strip(), "timezone": zone, "approval_mode": mode,
                "max_runs": maximum, "worker_id": worker, "schedule_type": kind, "schedule_value": value,
                "next_run_at": stamp(next_time) if next_time else None}

    def _delivery(self, fields, owner, *, current=None, enforce_owner=False):
        changed = any(key in fields for key in ("delivery_channel", "delivery_recipient"))
        if current and not changed:
            return current["delivery_channel"], current["delivery_app_id"], current["delivery_recipient"]
        channel = fields.get("delivery_channel")
        if channel is None:
            channel = "feishu" if fields.get("delivery_recipient") else (
                current["delivery_channel"] if current else "feishu" if owner[0] == "feishu" else "web")
        if channel not in {"web", "feishu"}:
            raise ScheduleError("Delivery channel must be web or feishu.")
        recipient = fields.get("delivery_recipient")
        if channel == "web":
            if recipient:
                raise ScheduleError("A Feishu recipient requires the feishu delivery channel.")
            return "web", None, None
        if owner[0] == "feishu" and (current is None or enforce_owner):
            app_id, source_sender = json.loads(owner[1])
            if recipient and recipient != source_sender:
                raise ScheduleError("A Feishu user can only deliver schedules to their own chat.")
            recipient = source_sender
        else:
            config = self.feishu_settings()
            if config is None or not config.app_id or not config.allowed_open_ids:
                raise ScheduleError("Configure a Feishu app and allowed user before selecting Feishu delivery.")
            app_id = config.app_id
            if recipient is None and current and current["delivery_app_id"] == app_id:
                recipient = current["delivery_recipient"]
            if not recipient and len(config.allowed_open_ids) == 1:
                recipient = config.allowed_open_ids[0]
            if recipient not in config.allowed_open_ids:
                raise ScheduleError("Choose a Feishu recipient from the app's allowed user list.")
        if not isinstance(recipient, str) or not OPEN_ID.fullmatch(recipient):
            raise ScheduleError("Invalid Feishu recipient Open ID.")
        return channel, app_id, recipient

    def create(self, fields, run=None):
        now = stamp(self.clock())
        definition = self._definition(fields)
        if run and definition["approval_mode"] == "allow":
            raise ScheduleError("The agent cannot set schedule approval mode to allow.")
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if run and db.execute("SELECT 1 FROM schedule_executions WHERE run_id = ?", (run["id"],)).fetchone():
                raise ScheduleError("A scheduled run cannot create schedules.")
            owner = self._owner(run, db) or ("web", "web")
            delivery_channel, delivery_app_id, delivery_recipient = self._delivery(fields, owner)
            session_id = fields.get("session_id")
            if session_id:
                session = db.execute("SELECT channel FROM sessions WHERE id = ?", (session_id,)).fetchone()
                if session is None:
                    raise NotFound("Session not found.")
                if session["channel"] != "web":
                    raise ScheduleError("Scheduled runs require a Web session.")
                if run and session_id != run["session_id"]:
                    raise ScheduleError("The agent can only select the current session.")
            else:
                session_id = self.store.create_session("web", db=db)
            schedule_id = uuid4().hex
            db.execute("""INSERT INTO schedules (id, name, task, schedule_type, schedule_value, timezone, status,
                session_id, source_session_id, owner_type, owner_id, worker_id, approval_mode, next_run_at,
                max_runs, delivery_channel, delivery_app_id, delivery_recipient, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (schedule_id, definition["name"], definition["task"], definition["schedule_type"],
                 definition["schedule_value"], definition["timezone"], "paused" if fields.get("paused") else "active",
                 session_id, run["session_id"] if run else fields.get("source_session_id"), *owner,
                 definition["worker_id"], definition["approval_mode"], definition["next_run_at"],
                 definition["max_runs"], delivery_channel, delivery_app_id, delivery_recipient, now, now))
        return self.get(schedule_id, run)

    def update(self, schedule_id, fields, run=None):
        if not fields:
            raise ScheduleError("Specify at least one field to update.")
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            owner = self._owner(run, db)
            row = self._fetch(db, schedule_id, owner)
            definition = self._definition(fields, row)
            delivery_channel, delivery_app_id, delivery_recipient = self._delivery(
                fields, owner or (row["owner_type"], row["owner_id"]), current=row,
                enforce_owner=run is not None and row["owner_type"] == "feishu")
            if run and fields.get("approval_mode") == "allow":
                raise ScheduleError("The agent cannot set schedule approval mode to allow.")
            if row["status"] in {"completed", "expired"} and any(k in fields for k in ("cron", "every", "at", "in", "local_at")):
                status = "paused"
            else:
                status = row["status"]
            if definition["max_runs"] is not None and definition["max_runs"] <= row["run_count"]:
                status, definition["next_run_at"] = "completed", None
            elif row["status"] == "completed" and definition["schedule_type"] != "once" and status == "completed":
                status = "paused"
                definition["next_run_at"] = stamp(next_after(definition["schedule_type"], definition["schedule_value"],
                                                              definition["timezone"], self.clock()))
            db.execute("""UPDATE schedules SET name=:name, task=:task, schedule_type=:schedule_type,
                schedule_value=:schedule_value, timezone=:timezone, worker_id=:worker_id, approval_mode=:approval_mode,
                next_run_at=:next_run_at, max_runs=:max_runs, status=:status, updated_at=:updated_at,
                delivery_channel=:delivery_channel, delivery_app_id=:delivery_app_id,
                delivery_recipient=:delivery_recipient WHERE id=:id""",
                {**definition, "status": status, "updated_at": stamp(self.clock()), "id": schedule_id,
                 "delivery_channel": delivery_channel, "delivery_app_id": delivery_app_id,
                 "delivery_recipient": delivery_recipient})
        return self.get(schedule_id, run)

    def change_status(self, schedule_id, action, run=None):
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = self._fetch(db, schedule_id, self._owner(run, db))
            if action == "delete":
                status, next_time = "deleted", row["next_run_at"]
            elif action == "pause":
                if row["status"] not in {"active", "paused"}:
                    raise Conflict("Only active schedules can be paused.")
                status, next_time = "paused", row["next_run_at"]
            elif action == "resume":
                if row["status"] != "paused":
                    raise Conflict("Only paused schedules can be resumed.")
                now = self.clock()
                if row["schedule_type"] == "once":
                    due = parse_time(row["schedule_value"])
                    if due + timedelta(hours=24) < now:
                        raise Conflict("This one-time schedule has expired. Update its time first.")
                    next_time = stamp(due)
                else:
                    next_time = stamp(next_after(row["schedule_type"], row["schedule_value"], row["timezone"], now))
                status = "active"
            else:
                raise ScheduleError("Unknown schedule action.")
            db.execute("UPDATE schedules SET status=?, next_run_at=?, updated_at=? WHERE id=?",
                       (status, next_time, stamp(self.clock()), schedule_id))
            result = self._fetch(db, schedule_id, include_deleted=True)
        return result

    def is_scheduled_run(self, run_id):
        with self.store.connect() as db:
            return db.execute("SELECT 1 FROM schedule_executions WHERE run_id = ?", (run_id,)).fetchone() is not None

    def delivers_to_feishu(self, run_id):
        with self.store.connect() as db:
            return db.execute("SELECT 1 FROM schedule_feishu_deliveries WHERE run_id=?", (run_id,)).fetchone() is not None

    def release_obsolete_create_approvals(self):
        """Requeue schedule mutations that were blocked by the previous approval rule."""
        from harness.scheduler.commands import MUTATIONS, parse_command

        released = []
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            rows = db.execute("""SELECT id, approval FROM runs
                WHERE status='awaiting_approval' AND approval_mode != 'manual' AND approval IS NOT NULL""").fetchall()
            for row in rows:
                try:
                    request = json.loads(row["approval"])
                    command = request.get("arguments", {}).get("command", "")
                    if (not request.get("schedule_command")
                            or request.get("reason") != "定时任务会在后台执行，请确认本次变更。"
                            or parse_command(command).schedule_action not in MUTATIONS):
                        continue
                except (ValueError, TypeError, AttributeError):
                    continue
                db.execute("UPDATE runs SET status='queued', approval=NULL, error=NULL, updated_at=? WHERE id=?",
                           (stamp(self.clock()), row["id"]))
                self.store._append(db, row["id"], "schedule_approval_released", {
                    "call_id": request.get("call_id"), "reason": "Schedule commands no longer require approval in this mode.",
                })
                self.store._append(db, row["id"], "status", {"status": "queued", "error": None})
                released.append(row["id"])
        return released

    def due(self, *, limit=100):
        with self.store.connect() as db:
            return [r[0] for r in db.execute("SELECT id FROM schedules WHERE status='active' AND next_run_at <= ? ORDER BY next_run_at LIMIT ?", (stamp(self.clock()), limit))]

    def trigger(self, schedule_id, *, manual=False, run=None):
        """Record an occurrence and create its run atomically, then dispatch after commit."""
        now = self.clock()
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = self._fetch(db, schedule_id, self._owner(run, db))
            if run and self.is_scheduled_run(run["id"]):
                raise ScheduleError("A scheduled run cannot trigger schedules.")
            if not manual and (row["status"] != "active" or not row["next_run_at"] or parse_time(row["next_run_at"]) > now):
                return None
            if manual and row["status"] == "deleted":
                raise NotFound("Schedule not found.")
            due = parse_time(row["next_run_at"]) if row["next_run_at"] else None
            if not manual and row["schedule_type"] == "once" and now - due > timedelta(hours=24):
                db.execute("UPDATE schedules SET status='expired', next_run_at=NULL, updated_at=? WHERE id=?", (stamp(now), schedule_id))
                db.execute("INSERT INTO schedule_executions VALUES (?, ?, NULL, ?, ?, 'catchup', 'skipped', ?)",
                           (uuid4().hex, schedule_id, stamp(due), stamp(now), "One-time schedule expired after 24 hours."))
                return {"status": "skipped", "reason": "expired"}
            latest = due
            if not manual and row["schedule_type"] == "cron":
                latest = max(due, previous_cron(row["schedule_value"], row["timezone"], now))
            elif not manual and row["schedule_type"] == "interval":
                interval = duration(row["schedule_value"])
                latest = due + timedelta(seconds=int((now - due).total_seconds() // interval) * interval)
            trigger_type = "manual" if manual else ("catchup" if (now - due).total_seconds() > 5 else "scheduled")
            if not manual:
                following = next_after(row["schedule_type"], row["schedule_value"], row["timezone"], latest)
                db.execute("UPDATE schedules SET next_run_at=?, updated_at=? WHERE id=?",
                           (stamp(following) if following else None, stamp(now), schedule_id))
            active = db.execute("SELECT id FROM runs WHERE session_id = ? AND status IN ('queued', 'running', 'paused', 'awaiting_approval')", (row["session_id"],)).fetchone()
            if active:
                if manual:
                    raise Conflict("The schedule's session already has an unfinished run.")
                db.execute("INSERT INTO schedule_executions VALUES (?, ?, NULL, ?, ?, ?, 'skipped', ?)",
                           (uuid4().hex, schedule_id, stamp(latest), stamp(now), trigger_type, "Previous run is unfinished."))
                if row["schedule_type"] == "once":
                    db.execute("UPDATE schedules SET status='completed' WHERE id=?", (schedule_id,))
                return {"status": "skipped", "reason": "Previous run is unfinished."}
            created = self.store.create(row["task"], row["session_id"], row["worker_id"], row["approval_mode"],
                                        route_by_tool=row["worker_id"] is None, memory_input=row["task"], db=db)
            db.execute("INSERT INTO schedule_executions VALUES (?, ?, ?, ?, ?, ?, 'triggered', NULL)",
                       (uuid4().hex, schedule_id, created["id"], None if manual else stamp(latest), stamp(now), trigger_type))
            if row["delivery_channel"] == "feishu":
                db.execute("""INSERT INTO schedule_feishu_deliveries
                    (run_id, schedule_id, app_id, recipient, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)""",
                    (created["id"], schedule_id, row["delivery_app_id"], row["delivery_recipient"], stamp(now), stamp(now)))
            if not manual:
                count = row["run_count"] + 1
                done = row["schedule_type"] == "once" or (row["max_runs"] is not None and count >= row["max_runs"])
                db.execute("UPDATE schedules SET last_run_at=?, run_count=?, status=?, next_run_at=CASE WHEN ? THEN NULL ELSE next_run_at END WHERE id=?",
                           (stamp(now), count, "completed" if done else "active", done, schedule_id))
            else:
                db.execute("UPDATE schedules SET last_run_at=? WHERE id=?", (stamp(now), schedule_id))
        self.agent.schedule(created["id"])
        return {"status": "triggered", "run_id": created["id"], "session_id": created["session_id"], "trigger_type": trigger_type}

    def preview(self, fields, *, count=5):
        if not 1 <= count <= 20:
            raise ScheduleError("Preview count must be between 1 and 20.")
        definition = self._definition({"name": "preview", "task": "preview", **fields})
        result = []
        current = parse_time(definition["next_run_at"])
        for _ in range(count):
            if current is None:
                break
            result.append(stamp(current))
            current = next_after(definition["schedule_type"], definition["schedule_value"], definition["timezone"], current)
        return {"timezone": definition["timezone"], "times": result}
