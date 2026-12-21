"""Durable delivery state for scheduled runs sent to Feishu."""

from datetime import UTC, datetime, timedelta

from harness.scheduler.triggers import stamp


class ScheduledFeishuOutbox:
    def __init__(self, store):
        self.store = store

    def reconcile(self, app_id, allowed):
        placeholders = ",".join("?" for _ in allowed)
        timestamp = stamp(datetime.now(UTC))
        with self.store.connect() as db:
            db.execute(f"""UPDATE schedule_feishu_deliveries SET status='blocked',
                last_error='接收人不在当前飞书允许名单中。', next_retry_at=NULL, updated_at=?
                WHERE app_id=? AND status NOT IN ('blocked', 'delivered') AND recipient NOT IN ({placeholders})""",
                (timestamp, app_id, *allowed))
            db.execute(f"""UPDATE schedule_feishu_deliveries SET status='pending', last_error=NULL, updated_at=?
                WHERE app_id=? AND status='blocked' AND recipient IN ({placeholders})""",
                (timestamp, app_id, *allowed))

    def pending(self, app_id, allowed=None):
        allowed_clause = ""
        params = [app_id, stamp(datetime.now(UTC))]
        if allowed is not None:
            if not allowed:
                return []
            allowed_clause = "AND d.recipient IN (" + ",".join("?" for _ in allowed) + ")"
            params.extend(allowed)
        with self.store.connect() as db:
            rows = db.execute(f"""SELECT d.*, s.name, r.status AS run_status, r.output, r.error,
                    r.approval, r.updated_at AS run_updated_at
                FROM schedule_feishu_deliveries d JOIN schedules s ON s.id=d.schedule_id
                JOIN runs r ON r.id=d.run_id
                WHERE d.app_id=? AND d.status != 'delivered'
                  AND (d.next_retry_at IS NULL OR d.next_retry_at <= ?)
                  {allowed_clause}
                  AND (r.status IN ('completed','failed','cancelled')
                    OR (r.status='paused' AND NOT EXISTS (SELECT 1 FROM schedule_feishu_messages m
                        WHERE m.run_id=r.id AND m.message_key='paused:' || r.updated_at AND m.sent_at IS NOT NULL))
                    OR (r.status='awaiting_approval' AND NOT EXISTS (SELECT 1 FROM schedule_feishu_messages m
                        WHERE m.run_id=r.id AND m.message_key='approval_done:' || json_extract(r.approval, '$.call_id')
                        AND m.sent_at IS NOT NULL)))
                ORDER BY d.created_at LIMIT 100""", params)
            return [dict(row) for row in rows]

    def owns_run(self, app_id, sender, run_id):
        with self.store.connect() as db:
            return db.execute("""SELECT 1 FROM schedule_feishu_deliveries
                WHERE app_id=? AND recipient=? AND run_id=?""", (app_id, sender, run_id)).fetchone() is not None

    def waiting_approvals(self, app_id, sender):
        with self.store.connect() as db:
            return db.execute("""SELECT r.id, r.approval FROM schedule_feishu_deliveries d
                JOIN runs r ON r.id=d.run_id WHERE d.app_id=? AND d.recipient=?
                AND d.status != 'delivered' AND r.status='awaiting_approval'""", (app_id, sender)).fetchall()

    def message(self, run_id, key):
        with self.store.connect() as db:
            row = db.execute("SELECT * FROM schedule_feishu_messages WHERE run_id=? AND message_key=?",
                             (run_id, key)).fetchone()
            return dict(row) if row else None

    def resource_saved(self, run_id, key, resource_key):
        with self.store.connect() as db:
            db.execute("""INSERT INTO schedule_feishu_messages (run_id, message_key, resource_key)
                VALUES (?, ?, ?) ON CONFLICT(run_id, message_key) DO UPDATE SET resource_key=excluded.resource_key""",
                (run_id, key, resource_key))

    def sent(self, run_id, key):
        with self.store.connect() as db:
            db.execute("""INSERT INTO schedule_feishu_messages (run_id, message_key, sent_at) VALUES (?, ?, ?)
                ON CONFLICT(run_id, message_key) DO UPDATE SET sent_at=excluded.sent_at""",
                (run_id, key, stamp(datetime.now(UTC))))

    def succeeded(self, run_id, *, finished=False):
        timestamp = stamp(datetime.now(UTC))
        with self.store.connect() as db:
            db.execute("""UPDATE schedule_feishu_deliveries SET status=?, attempts=0, next_retry_at=NULL,
                last_error=NULL, updated_at=?, delivered_at=? WHERE run_id=?""",
                ("delivered" if finished else "pending", timestamp, timestamp if finished else None, run_id))

    def failed(self, run_id, message):
        now = datetime.now(UTC)
        with self.store.connect() as db:
            row = db.execute("SELECT attempts FROM schedule_feishu_deliveries WHERE run_id=?", (run_id,)).fetchone()
            if row is None:
                return
            attempts = row["attempts"] + 1
            retry_at = now + timedelta(seconds=min(3600, 5 * (2 ** min(attempts - 1, 10))))
            db.execute("""UPDATE schedule_feishu_deliveries SET status='retrying', attempts=?, next_retry_at=?,
                last_error=?, updated_at=? WHERE run_id=?""", (attempts, stamp(retry_at), message[:1000], stamp(now), run_id))

