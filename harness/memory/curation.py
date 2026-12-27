"""Project traceable, owner-scoped memory records onto the editable Markdown workspace."""

import json
import logging
import re
from collections import defaultdict

logger = logging.getLogger(__name__)

_TOOL_KEY = re.compile(r"(?:^|[_.-])(?:tools?|workspace|environment|shell|editor|worker|os|ide|cli|env|path)(?:[_.-]|$)")
_LIMITS = {"USER.md": 20, "MEMORY.md": 15, "TOOLS.md": 12}


def active_conflicts(db, owner):
    rows = db.execute("""SELECT a.id,b.id FROM memory_conflicts c
        JOIN memories a ON c.first_id=a.id AND c.first_version=a.version
        JOIN memories b ON c.second_id=b.id AND c.second_version=b.version
        WHERE a.scope='global' AND a.scope_id=?""", (owner,))
    return {identifier for pair in rows for identifier in pair}


def suppressed_sources(db, owner):
    """A correction to the profile also suppresses its old source in other automatic views."""
    rows = db.execute("""SELECT suppressed FROM memory_documents d
        WHERE owner=? AND name IN ('USER.md','MEMORY.md','TOOLS.md')
        AND version=(SELECT MAX(version) FROM memory_documents WHERE owner=d.owner AND name=d.name)""",
        (owner,))
    return {identifier for row in rows for identifier in json.loads(row["suppressed"])}


def sync_enabled(values):
    return all(values.get(k) for k in ("enabled", "personal", "automatic"))


def record_review(db, snapshots, conflicts, selections):
    # The model can only select existing ids. Stale suggestions do not apply to new versions.
    for first, second in conflicts:
        a, b = snapshots[first], snapshots[second]
        db.execute("""INSERT OR REPLACE INTO memory_conflicts
            SELECT id, version, ?, ? FROM memories WHERE id=? AND version=?
            AND EXISTS (SELECT 1 FROM memories WHERE id=? AND version=?)""",
            (second, b["version"], first, a["version"], second, b["version"]))
    for identifier, name in selections.items():
        db.execute("""INSERT OR REPLACE INTO memory_selections
            SELECT id, version, ? FROM memories WHERE id=? AND version=?""",
            (name, identifier, snapshots[identifier]["version"]))


def refresh_documents(db, documents, owner):
    """Rebuild only the generated bullets. Never generate instructions or copy raw run traces."""
    groups = defaultdict(list)
    blocked = active_conflicts(db, owner) | suppressed_sources(db, owner)
    rows = db.execute("""SELECT m.id,m.kind,m.memory_key,m.content,m.updated_at,s.name
        FROM memories m LEFT JOIN memory_selections s ON s.memory_id=m.id AND s.version=m.version
        WHERE m.scope='global' AND m.scope_id=? AND m.kind!='short_term'
        ORDER BY m.updated_at DESC LIMIT 200""", (owner,))
    for row in rows:
        if row["id"] in blocked:
            continue
        name = row["name"]
        if not name:
            if _TOOL_KEY.search(row["memory_key"]) and row["kind"] != "episode":
                name = "TOOLS.md"
            elif row["kind"] in ("preference", "fact"):
                name = "USER.md"
            elif row["kind"] == "project":
                name = "MEMORY.md"
        if name in _LIMITS:
            groups[name].append(row)
        day = row["updated_at"][:10]
        groups[f"memory/{day}.md"].append(row)

    # Old diaries stay on disk. Only refresh dates represented in the current window.
    for name in dict.fromkeys([*_LIMITS, *groups]):
        try:
            documents.generate(owner, name, groups[name][:_LIMITS.get(name, 30)], db=db)
        except (ValueError, OSError):
            logger.warning("Could not update memory document %s", name)


def refresh_all(store, documents):
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        for row in db.execute("SELECT DISTINCT scope_id FROM memories WHERE scope='global'"):
            refresh_documents(db, documents, row["scope_id"])
