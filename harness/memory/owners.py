"""Resolve personal memory ownership from authenticated channel metadata only."""

import json
from hashlib import sha256

from harness.storage.sqlite import NotFound

WEB_OWNER = "installation"


def _feishu(app, sender):
    identity = json.dumps([app, sender], ensure_ascii=False).encode()
    return "feishu:" + sha256(identity).hexdigest()


def owner_for(db, session_id: str) -> str:
    session = db.execute("SELECT channel FROM sessions WHERE id=?", (session_id,)).fetchone()
    if not session:
        raise NotFound("Session not found.")
    if session["channel"] == "web":
        # Feishu schedules have their own Web session, including any follow-up runs.
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='schedules'").fetchone():
            scheduled = db.execute("""SELECT owner_id FROM schedules WHERE session_id=?
                                    AND owner_type='feishu' LIMIT 1""", (session_id,)).fetchone()
            if scheduled:
                try:
                    pair = json.loads(scheduled["owner_id"])
                except (ValueError, TypeError):
                    pair = None
                if isinstance(pair, list) and len(pair) == 2 and all(isinstance(v, str) and v for v in pair):
                    return _feishu(*pair)
                return "isolated:" + session_id
        return WEB_OWNER
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='feishu_inbox'").fetchone():
        owners = db.execute("""SELECT DISTINCT i.app_id,i.sender FROM runs r JOIN feishu_inbox i
                              ON i.run_id=r.id WHERE r.session_id=? LIMIT 2""", (session_id,)).fetchall()
        if len(owners) == 1:
            return _feishu(owners[0]["app_id"], owners[0]["sender"])
    # An unverified or ambiguous legacy session must never inherit another user's data.
    return "isolated:" + session_id


def migrate_owners(db):
    """Move legacy rows with unambiguous Feishu provenance once. Never copy shared data."""
    db.execute("BEGIN IMMEDIATE")
    db.execute("CREATE TABLE IF NOT EXISTS memory_migrations (name TEXT PRIMARY KEY)")
    if not db.execute("INSERT OR IGNORE INTO memory_migrations VALUES ('owner_scopes')").rowcount:
        return
    owners = {}
    sessions = {}
    verified = set()
    for row in db.execute("""SELECT m.id,r.session_id,m.updated_at,e.created_at FROM memories m
            JOIN memory_evidence e ON e.memory_id=m.id JOIN runs r ON r.id=e.run_id
            WHERE m.scope='global' AND m.scope_id='installation'"""):
        # An unaffiliated management update after the last source must stay private to Web.
        if row["updated_at"] == row["created_at"]:
            verified.add(row["id"])
        session = row["session_id"]
        if session not in sessions:
            sessions[session] = owner_for(db, session)
        owners.setdefault(row["id"], set()).add(sessions[session])
    for identifier, scopes in owners.items():
        if identifier in verified and len(scopes) == 1 and WEB_OWNER not in scopes:
            db.execute("UPDATE memories SET scope_id=? WHERE id=?", (next(iter(scopes)), identifier))
