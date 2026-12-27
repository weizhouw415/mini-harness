"""Owner-scoped Markdown files. SQLite tracks revisions and the origin of Dream bullets."""

from __future__ import annotations

import json
import logging
import os
import re
import stat
import tempfile
from contextlib import contextmanager
from datetime import date
from hashlib import sha256
from pathlib import Path

from harness.config import runtime_home
from harness.memory.owners import WEB_OWNER
from harness.memory.redaction import _safe_text
from harness.storage.sqlite import Conflict, NotFound, now

logger = logging.getLogger(__name__)

TEMPLATES = {
    "SOUL.md": """# 人格与原则

- 保持独立判断，说明不确定性，主动核实重要信息。
- 尊重隐私和用户的选择，坦诚说明限制和错误。
- 交流直接、友善，优先给出具体可行的建议。
""",
    "IDENTITY.md": """# 身份

- 名称：Mini Harness
- 角色：协助用户长期学习、开发和处理日常工作的个人助手。
- 默认使用用户当前的语言交流。
""",
    "USER.md": """# 用户画像

## 称呼与背景

## 沟通偏好与工作习惯

""",
    "AGENTS.md": """# 协作规范

- 先理解目标和已有约束，再安排工作步骤。
- 维护现有项目和用户的改动，重要操作前确认影响范围。
- 完成后验证结果，说明尚未解决的问题。
""",
    "MEMORY.md": """# 长期记忆

## 长期项目、重要决策与经验

""",
    "TOOLS.md": """# 工具与环境

## 常用工具、工作目录与环境经验

""",
}
_MANUAL_ONLY = {"SOUL.md", "IDENTITY.md", "AGENTS.md"}
_DAILY = re.compile(r"memory/([0-9]{4}-[0-9]{2}-[0-9]{2})\.md")
_MAX_BYTES = 64 * 1024
_CREDENTIAL = re.compile(
    r"(?i)(?:\bsk-[A-Za-z0-9_-]{12,}|\b(?:ghp|gho|github_pat)_[A-Za-z0-9_]{12,}|"
    r"\bAKIA[A-Z0-9]{16}\b|-----BEGIN [A-Z ]*PRIVATE KEY-----|"
    r"(?:密码|口令|密钥|令牌|凭证)\s*[:：=是]\s*\S+)"
)


def generated_line(content: str) -> str:
    return "- " + " ".join(content.split())


def _template(name):
    if name in TEMPLATES:
        return TEMPLATES[name]
    match = _DAILY.fullmatch(name)
    if not match:
        raise ValueError("Invalid memory document name")
    return f"# {date.fromisoformat(match[1])}\n\n"


def _validate(text):
    if not isinstance(text, str) or "\x00" in text or len(text.encode()) > _MAX_BYTES:
        raise ValueError("Expected a UTF-8 Markdown document of at most 64 KiB")
    if _CREDENTIAL.search(text) or _safe_text(text, len(text)) != text:
        raise ValueError("Credentials cannot be saved in memory documents")


def _read_file(path):
    if path.is_symlink():
        raise ValueError("Unsafe memory document path")
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("Expected a regular memory document")
        text = stream.read(_MAX_BYTES + 1).decode("utf-8")
        _validate(text)
        return text


def _write_file(path, old, text):
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".memory-", delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(text.encode())
            stream.close()
            if _read_file(path) != old:
                raise Conflict("Memory document changed on disk")
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def _unpack(row):
    return {**row, "generated": json.loads(row["generated"]), "suppressed": json.loads(row["suppressed"])}


def _manual_revision(current, content):
    # Only exact, unmodified generated bullets are still owned by Dream.
    lines = set(content.splitlines())
    generated = {key: line for key, line in current["generated"].items() if line in lines}
    suppressed = set(current["suppressed"]) | (current["generated"].keys() - generated.keys())
    return {"content": content, "generated": generated, "suppressed": sorted(suppressed)}


class MemoryDocuments:
    def __init__(self, runs, root=None):
        self.runs = runs
        base = runtime_home() if runs.directory == runtime_home() / "data" else runs.directory
        self.root = Path(root) if root is not None else base / "workspace"
        with self._transaction() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS memory_documents (
                owner TEXT NOT NULL, name TEXT NOT NULL, version INTEGER NOT NULL,
                content TEXT NOT NULL, generated TEXT NOT NULL, suppressed TEXT NOT NULL,
                source TEXT NOT NULL, updated_at TEXT NOT NULL,
                PRIMARY KEY(owner, name, version))""")
            db.execute("""CREATE TABLE IF NOT EXISTS memory_document_cleanup (
                owner TEXT NOT NULL, name TEXT NOT NULL, line_hash TEXT NOT NULL,
                PRIMARY KEY(owner, name, line_hash))""")
            for name in TEMPLATES:
                try:
                    self.read(WEB_OWNER, name, db=db)
                except (OSError, ValueError):
                    logger.warning("Skipping unavailable memory document %s", name)

    @contextmanager
    def _transaction(self, db=None):
        if db is not None:
            yield db
            return
        with self.runs.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            yield connection

    def _directory(self, owner, daily=False):
        if not isinstance(owner, str) or not owner:
            raise ValueError("Missing memory document owner")
        parts = [] if owner == WEB_OWNER else ["owners", sha256(owner.encode()).hexdigest()]
        if daily:
            parts.append("memory")
        path = self.root
        for part in ["", *parts]:
            path = path / part
            path.mkdir(mode=0o700, exist_ok=True)
            if path.is_symlink() or getattr(path, "is_junction", lambda: False)():
                raise ValueError("Unsafe memory document directory")
        return path

    def _path(self, owner, name):
        _template(name)  # Validate before constructing or creating any path.
        return self._directory(owner, name not in TEMPLATES) / name.split("/")[-1]

    def list(self, owner, *, db=None):
        names = []
        for path in self._directory(owner, True).iterdir():
            name = "memory/" + path.name
            try:
                _template(name)
            except ValueError:
                continue
            if not path.is_symlink() and path.is_file():
                names.append(name)
        return [*TEMPLATES, *sorted(names, reverse=True)]

    @staticmethod
    def _record(db, owner, name, version=None):
        row = db.execute("""SELECT name, content, version, source, updated_at, generated, suppressed
            FROM memory_documents WHERE owner=? AND name=? AND (? IS NULL OR version=?)
            ORDER BY version DESC LIMIT 1""", (owner, name, version, version)).fetchone()
        if row is None:
            raise NotFound("Memory document version not found")
        return _unpack(row)

    def _publish(self, db, owner, current, revision, source, *, external=False):
        name = current["name"]
        _validate(revision["content"])
        if all(current[key] == value for key, value in revision.items()) and source not in {"restore", "reset"}:
            return current
        result = dict(revision, name=name, source=source, version=current["version"] + 1, updated_at=now())
        if not external and current["content"] != result["content"]:
            _write_file(self._path(owner, name), current["content"], result["content"])
        db.execute("INSERT INTO memory_documents VALUES (?,?,?,?,?,?,?,?)",
                   (owner, name, result["version"], result["content"], json.dumps(result["generated"]),
                    json.dumps(result["suppressed"]), source, result["updated_at"]))
        return result

    def _current(self, db, owner, name):
        path = self._path(owner, name)
        text = _read_file(path)
        # A failed rewrite during forget must never re-import a stale bullet as human text.
        pending = {row[0] for row in db.execute(
            "SELECT line_hash FROM memory_document_cleanup WHERE owner=? AND name=?", (owner, name))}
        if pending:
            cleaned = _clean(text, pending) if text else text
            if cleaned != text:
                _write_file(path, text, cleaned)
                text = cleaned
            db.execute("DELETE FROM memory_document_cleanup WHERE owner=? AND name=?", (owner, name))
        try:
            current = self._record(db, owner, name)
        except NotFound:
            current = dict(name=name, content=None, version=0, generated={}, suppressed=[])
        if text is None and current["version"]:
            # A removed file must not resurrect earlier content on the next read.
            _write_file(path, None, "")
            text = ""
        if text is None and name in TEMPLATES:
            return self._publish(db, owner, current, _manual_revision(current, TEMPLATES[name]), "template")
        if text != current["content"]:
            return self._publish(db, owner, current, _manual_revision(current, text), "external", external=True)
        return current

    def read(self, owner, name, version=None, *, db=None):
        with self._transaction(db) as connection:
            if version is not None:
                return self._record(connection, owner, name, version)
            current = self._current(connection, owner, name)
            if not current["version"]:
                raise NotFound("Memory document not found")
            return current

    def versions(self, owner, name):
        with self._transaction() as db:
            self.read(owner, name, db=db)
            return [dict(row) for row in db.execute("""SELECT name, version, source, updated_at
                FROM memory_documents WHERE owner=? AND name=? ORDER BY version DESC""", (owner, name))]

    def _edit(self, owner, name, expected_version, source, content=None, version=None):
        with self._transaction() as db:
            current = self._current(db, owner, name)
            if current["version"] != expected_version:
                raise Conflict("Memory document version has changed")
            if source == "restore":
                prior = self._record(db, owner, name, version)
                revision = {key: prior[key] for key in ("content", "generated", "suppressed")}
            else:
                _validate(content)
                revision = _manual_revision(current, content)
            return self._publish(db, owner, current, revision, source)

    def save(self, owner, name, content, expected_version):
        return self._edit(owner, name, expected_version, "edit", content)

    def restore(self, owner, name, version, expected_version):
        return self._edit(owner, name, expected_version, "restore", version=version)

    def reset(self, owner, name, expected_version):
        return self._edit(owner, name, expected_version, "reset", _template(name))

    def generate(self, owner, name, entries, *, db=None):
        """Replace the managed set, keeping user text and respecting manual deletions."""
        if name in _MANUAL_ONLY:
            raise ValueError("Only the user may edit this memory document")
        with self._transaction(db) as connection:
            current = self._current(connection, owner, name)
            text = current["content"] if current["version"] else _template(name)
            previous = set(current["generated"].values())
            manual = "".join(s for s in text.splitlines(keepends=True) if s.rstrip("\r\n") not in previous)
            seen = {s.strip().removeprefix("- ") for s in manual.splitlines()}
            remaining = _MAX_BYTES - len(manual.encode()) - 1
            generated = {}
            for entry in entries:
                key = entry["id"]
                line = generated_line(entry["content"])
                value = line[2:]
                if key in current["suppressed"] or not value or value in seen:
                    continue
                size = len(line.encode()) + 1
                if size > remaining:
                    continue
                _validate(line)
                generated[key] = line
                seen.add(value)
                remaining -= size
            if generated:
                if manual and not manual.endswith("\n"):
                    manual += "\n"
                manual += "".join(line + "\n" for line in generated.values())
            revision = dict(content=manual, generated=generated, suppressed=current["suppressed"])
            return self._publish(connection, owner, current, revision, "dream")

    def forget(self, memory_id, owner=None, content=None, *, db=None):
        """Redact every linked version, plus exact copied lines in the same owner's files."""
        with self._transaction(db) as connection:
            linked = connection.execute("""SELECT DISTINCT owner,name FROM memory_documents
                WHERE instr(generated, ?) OR instr(suppressed, ?)""", (memory_id, memory_id))
            targets = {tuple(row) for row in linked}
            if owner and content:
                targets.update((owner, row[0]) for row in connection.execute(
                    "SELECT DISTINCT name FROM memory_documents WHERE owner=? AND instr(content, ?)",
                    (owner, content)))
                try:
                    targets.update((owner, name) for name in self.list(owner))
                except (ValueError, OSError):
                    logger.warning("Cannot access workspace during memory removal")
            for scope, name in targets:
                if name in _MANUAL_ONLY:
                    continue
                self._forget_file(connection, scope, name, memory_id, content if scope == owner else None)

    def _forget_file(self, db, owner, name, memory_id, content):
        # Sync external edits before redacting so the new revision cannot reintroduce a line.
        try:
            current = self.read(owner, name, db=db)
            writable = True
        except (ValueError, OSError):
            writable = False
            try:
                current = self._record(db, owner, name)
            except NotFound:
                current = None
        rows = db.execute("""SELECT * FROM memory_documents WHERE owner=? AND name=?
            AND (instr(generated, ?) OR instr(suppressed, ?) OR instr(content, ?))""",
            (owner, name, memory_id, memory_id, generated_line(content)[2:] if content else None)).fetchall()
        hashes = {_line_hash(generated_line(content))} if content else set()
        for row in rows:
            line = json.loads(row["generated"]).get(memory_id)
            if line:
                hashes.add(_line_hash(line))
        if current:
            revision = _redact(current, memory_id, hashes)
            if writable:
                try:
                    self._publish(db, owner, current, revision, "forget")
                except (ValueError, OSError):
                    writable = False
            if not writable:
                self._publish(db, owner, current, revision, "forget", external=True)
        if not writable:
            logger.warning("Cannot access %s during memory removal, deferring disk cleanup", name)
            db.executemany("INSERT OR IGNORE INTO memory_document_cleanup VALUES (?,?,?)",
                           ((owner, name, digest) for digest in hashes))
        for row in rows:
            record = _unpack(row)
            revision = _redact(record, memory_id, hashes)
            if any(record[key] != value for key, value in revision.items()):
                db.execute("""UPDATE memory_documents SET content=?, generated=?, suppressed=?
                    WHERE owner=? AND name=? AND version=?""", (
                    revision["content"], json.dumps(revision["generated"]), json.dumps(revision["suppressed"]),
                    owner, name, row["version"]))


def _line_hash(line):
    return sha256(line.strip().removeprefix("- ").encode()).hexdigest()


def _clean(text, hashes):
    return "".join(s for s in text.splitlines(keepends=True) if _line_hash(s) not in hashes)


def _redact(record, memory_id, hashes):
    generated = {key: s for key, s in record["generated"].items() if _line_hash(s) not in hashes}
    return dict(content=_clean(record["content"], hashes), generated=generated,
                suppressed=[key for key in record["suppressed"] if key != memory_id])
