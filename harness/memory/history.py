"""Search retained run records without turning them into permanent memories."""

from __future__ import annotations

import json
import re

from harness.memory.redaction import _safe_text
from harness.storage.sqlite import NotFound


_HISTORY_REQUEST = re.compile(
    r"之前|以前|上次|曾经|先前|此前|过去|历史|早先|前几次|"
    r"\b(?:previous(?:ly)?|earlier|last time|past (?:session|conversation|chat)|"
    r"history|before|remember (?:when|we|the|that)|we (?:discussed|talked|used))\b", re.I,
)
_TOKEN = re.compile(r"[\u4e00-\u9fff]+|[a-z0-9][a-z0-9_.:/-]*", re.I)
_SECRET = re.compile(
    r"(?i)\b(?:sk-[a-z0-9_-]{12,}|(?:ghp|gho|ghu|ghs|ghr|github_pat)_[a-z0-9_]{12,}|"
    r"AKIA[A-Z0-9]{16})\b"
)
_PRIVATE_KEY = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)")
_CHINESE_SECRET = re.compile(r"((?:密码|口令|密钥|令牌|凭证)\s*(?:是|为|[:：=])\s*)[^\s,，;；]+")
_STATUSES = "r.status IN ('completed', 'failed', 'cancelled')"
_PAGE_SIZE = 3000


def references_history(text: str) -> bool:
    """Recognize requests likely to benefit from an initial history lookup."""
    return bool(_HISTORY_REQUEST.search(text))


def _safe_history(text: str) -> str:
    text = _PRIVATE_KEY.sub("[private key omitted]", text)
    text = _CHINESE_SECRET.sub(r"\1[omitted]", text)
    text = _SECRET.sub("[omitted]", text)
    return _safe_text(text, len(text))


def _terms(query: str) -> dict[str, int]:
    if not isinstance(query, str) or not query.strip() or len(query) > 500:
        raise ValueError("History query must contain 1 to 500 characters.")
    terms: dict[str, int] = {}
    fragments: dict[str, int] = {}
    for token in _TOKEN.findall(query.casefold()):
        if "\u4e00" <= token[0] <= "\u9fff":
            if len(token) == 1:
                continue
            if len(token) <= 20:
                terms[token] = max(terms.get(token, 0), len(token) * 2)
            for size in (4, 3, 2):
                for index in range(len(token) - size + 1):
                    fragment = token[index:index + size]
                    fragments.setdefault(fragment, size - 1)
        elif len(token) >= 2:
            terms[token] = max(terms.get(token, 0), min(len(token), 12))
    # Preserve whole keywords first, then sample fragments across a long query
    # instead of letting its opening phrase crowd out later search terms.
    terms = dict(list(terms.items())[:64])
    remaining = 64 - len(terms)
    candidates = [(key, value) for key, value in fragments.items() if key not in terms]
    if len(candidates) > remaining > 1:
        candidates = [candidates[index * (len(candidates) - 1) // (remaining - 1)] for index in range(remaining)]
    terms.update(candidates[:remaining])
    return terms


def _matches(text: str, terms: dict[str, int]) -> set[str]:
    folded = text.casefold()
    return {term for term in terms if term in folded}


def _excerpt(text: str, matches: set[str], terms: dict[str, int], limit: int = 600) -> tuple[str, int]:
    if len(text) <= limit:
        return text, 0
    folded = text.casefold()
    best = max(matches, key=lambda term: (terms[term], len(term)), default="")
    position = folded.find(best) if best else 0
    start = max(0, position - limit // 3)
    end = min(len(text), start + limit)
    return ("…" if start else "") + text[start:end] + ("…" if end < len(text) else ""), start


def _page(text: str, offset: int) -> tuple[str, int | None]:
    if type(offset) is not int or offset < 0:
        raise ValueError("Offset must be a non-negative integer.")
    text = _safe_history(text)
    next_offset = offset + _PAGE_SIZE if offset + _PAGE_SIZE < len(text) else None
    return text[offset:offset + _PAGE_SIZE], next_offset


def _event_text(kind: str, data: dict, memory_calls: set[str]) -> str | None:
    if data.get("call_id") in memory_calls or data.get("memory_command"):
        return None
    if kind == "tool_call":
        args = data.get("arguments")
        if isinstance(args, dict) and isinstance(args.get("command"), str):
            return args["command"]
    elif kind == "tool_result":
        result = data.get("result")
        if isinstance(result, dict):
            return "\n".join(str(result[key]) for key in ("stdout", "stderr", "error")
                             if isinstance(result.get(key), str) and result[key]) or None
    elif kind == "assistant":
        message = data.get("message")
        if isinstance(message, dict) and isinstance(message.get("content"), str):
            return message["content"] or None
    return None


class HistorySearch:
    """Search existing terminal runs; never index model reasoning or memory commands."""

    def __init__(self, runs):
        self.runs = runs

    @staticmethod
    def _scope(db, session_id: str, include_global: bool, current_run_id: str | None):
        session = db.execute("SELECT channel FROM sessions WHERE id=?", (session_id,)).fetchone()
        if session is None:
            raise NotFound("Session not found.")
        if not include_global:
            return "r.session_id=?", [session_id]
        # A Feishu-created schedule runs in a Web session so its results are
        # visible there, but it must retain the sender's history scope.
        if current_run_id and db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='schedule_executions'").fetchone():
            scheduled = db.execute("""SELECT s.owner_id FROM schedule_executions e
                JOIN schedules s ON s.id=e.schedule_id WHERE e.run_id=? AND s.owner_type='feishu'""",
                (current_run_id,)).fetchone()
            if scheduled:
                app_id, sender = json.loads(scheduled["owner_id"])
                return ("(r.session_id=? OR (s.channel='feishu' AND EXISTS "
                        "(SELECT 1 FROM feishu_inbox i WHERE i.run_id=r.id AND i.app_id=? AND i.sender=?)) "
                        "OR EXISTS (SELECT 1 FROM schedule_executions se JOIN schedules sc ON sc.id=se.schedule_id "
                        "WHERE se.run_id=r.id AND sc.owner_type='feishu' AND sc.owner_id=?))",
                        [session_id, app_id, sender, scheduled["owner_id"]])
        if session["channel"] == "web":
            # The instance owner can already inspect both channels in the Web UI.
            # Feishu requests still use the sender-bound scope below.
            return "1=1", []
        # A Feishu user's history is limited to that app and sender. Older
        # records without a verifiable sender remain session-only.
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='feishu_inbox'").fetchone():
            return "r.session_id=?", [session_id]
        owner = db.execute("""
            SELECT i.app_id, i.sender FROM runs current JOIN feishu_inbox i ON i.run_id=current.id
            WHERE current.session_id=? ORDER BY (current.id=?) DESC, current.created_at DESC LIMIT 1
        """, (session_id, current_run_id or "")).fetchone()
        if owner is None:
            return "r.session_id=?", [session_id]
        return ("(r.session_id=? OR (s.channel='feishu' AND EXISTS "
                "(SELECT 1 FROM feishu_inbox i WHERE i.run_id=r.id AND i.app_id=? AND i.sender=?)))",
                [session_id, owner["app_id"], owner["sender"]])

    @staticmethod
    def _memory_calls(db, run_id: str) -> set[str]:
        calls = set()
        for row in db.execute("SELECT data FROM events WHERE run_id=? AND type='tool_call'", (run_id,)):
            data = json.loads(row["data"])
            if data.get("memory_command") and data.get("call_id"):
                calls.add(data["call_id"])
        return calls

    def recent(self, session_id: str, *, limit: int = 10, include_global: bool = False,
               current_run_id: str | None = None) -> list[dict]:
        if type(limit) is not int or not 1 <= limit <= 20:
            raise ValueError("History limit must be between 1 and 20.")
        with self.runs.connect() as db:
            scope, params = self._scope(db, session_id, include_global, current_run_id)
            rows = db.execute(f"""SELECT r.id, r.session_id, s.channel, r.status, r.created_at, r.task, r.output
                                  FROM runs r JOIN sessions s ON s.id=r.session_id
                                  WHERE {_STATUSES} AND {scope} AND r.id != ?
                                  ORDER BY r.created_at DESC, r.rowid DESC LIMIT ?""",
                              [*params, current_run_id or "", limit])
            return [{"run_id": row["id"], "session_id": row["session_id"], "channel": row["channel"], "status": row["status"],
                     "created_at": row["created_at"], "task": _safe_history(row["task"])[:500],
                     "output": _safe_history(row["output"] or "")[:500]} for row in rows]

    def search(self, session_id: str, query: str, *, limit: int = 5, include_global: bool = False,
               current_run_id: str | None = None) -> list[dict]:
        if type(limit) is not int or not 1 <= limit <= 20:
            raise ValueError("History limit must be between 1 and 20.")
        terms = _terms(query)
        if not terms:
            return []
        conditions = " OR ".join("{} LIKE ? ESCAPE '\\'" for _ in terms)
        patterns = ["%" + term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
                    for term in terms]
        found: dict[str, dict] = {}

        def add(run, source, raw, seq=None):
            if not raw:
                return
            text = _safe_history(raw)
            matched = _matches(text, terms)
            if not matched:
                return
            item = found.setdefault(run["id"], {"run": {key: run[key] for key in
                                                        ("id", "session_id", "channel", "status", "created_at")},
                                                "terms": set(), "excerpts": []})
            item["terms"].update(matched)
            excerpt, offset = _excerpt(text, matched, terms)
            item["excerpts"].append((sum(terms[t] for t in matched), {
                "source": source, "seq": seq, "offset": offset, "text": excerpt,
            }))
            if len(item["excerpts"]) > 3:
                item["excerpts"].sort(key=lambda pair: pair[0], reverse=True)
                item["excerpts"].pop()

        with self.runs.connect() as db:
            scope, params = self._scope(db, session_id, include_global, current_run_id)
            where = f"{_STATUSES} AND {scope} AND r.id != ?"
            base_params = [*params, current_run_id or ""]
            run_conditions = conditions.format(*(["r.task"] * len(terms)))
            output_conditions = conditions.format(*(["COALESCE(r.output, '')"] * len(terms)))
            runs = db.execute(f"""
                SELECT r.id, r.session_id, s.channel, r.status, r.created_at, r.task, r.output
                FROM runs r JOIN sessions s ON s.id=r.session_id
                WHERE {where} AND (({run_conditions}) OR ({output_conditions}))
            """, [*base_params, *patterns, *patterns])
            for run in runs:
                add(run, "task", run["task"])
                add(run, "output", run["output"])
            event_conditions = conditions.format(*(["e.data"] * len(terms)))
            events = db.execute(f"""
                SELECT r.id, r.session_id, s.channel, r.status, r.created_at, e.seq, e.type, e.data FROM events e
                JOIN runs r ON r.id=e.run_id JOIN sessions s ON s.id=r.session_id
                WHERE {where} AND e.type IN ('tool_call', 'tool_result', 'assistant') AND ({event_conditions})
            """, [*base_params, *patterns])
            memory_calls: dict[str, set[str]] = {}
            for event in events:
                if event["id"] not in memory_calls:
                    memory_calls[event["id"]] = self._memory_calls(db, event["id"])
                data = json.loads(event["data"])
                text = _event_text(event["type"], data, memory_calls[event["id"]])
                add(event, event["type"], text, event["seq"])

        ranked = sorted(found.values(), key=lambda item: (
            sum(terms[term] for term in item["terms"]), item["run"]["created_at"], item["run"]["id"]), reverse=True)
        return [{"run_id": item["run"]["id"], "session_id": item["run"]["session_id"],
                 "channel": item["run"]["channel"],
                 "status": item["run"]["status"], "created_at": item["run"]["created_at"],
                 "excerpts": [excerpt for _, excerpt in sorted(item["excerpts"], key=lambda pair: pair[0], reverse=True)[:3]]}
                for item in ranked[:limit]]

    def get(self, session_id: str, run_id: str, *, query: str = "", include_global: bool = False,
            current_run_id: str | None = None) -> dict:
        terms = _terms(query) if query else {}
        with self.runs.connect() as db:
            run = self._visible_run(db, session_id, run_id, include_global, current_run_id)
            calls = self._memory_calls(db, run_id)
            excerpts = []
            count = 0

            def add_excerpt(source, seq, text, matched):
                nonlocal count
                count += 1
                excerpt, offset = _excerpt(text, matched, terms)
                excerpts.append((sum(terms[term] for term in matched), {
                    "seq": seq, "source": source, "offset": offset, "text": excerpt, "length": len(text),
                }))
                if len(excerpts) > 10:
                    if terms:
                        excerpts.sort(key=lambda pair: pair[0], reverse=True)
                    excerpts.pop()

            if terms:
                for source in ("task", "output"):
                    text = _safe_history(run[source] or "")
                    matched = _matches(text, terms)
                    if matched:
                        add_excerpt(source, None, text, matched)
            for event in db.execute("""SELECT seq, type, data FROM events WHERE run_id=?
                                       AND type IN ('tool_call', 'tool_result', 'assistant') ORDER BY seq""", (run_id,)):
                text = _event_text(event["type"], json.loads(event["data"]), calls)
                if not text:
                    continue
                text = _safe_history(text)
                matched = _matches(text, terms)
                if terms and not matched:
                    continue
                add_excerpt(event["type"], event["seq"], text, matched)
            if terms:
                excerpts.sort(key=lambda pair: pair[0], reverse=True)
            return {"run_id": run["id"], "session_id": run["session_id"], "channel": run["channel"], "status": run["status"],
                    "created_at": run["created_at"], "task": _safe_history(run["task"])[:2000],
                    "output": _safe_history(run["output"] or "")[:2000],
                    "excerpts": [item for _, item in excerpts], "more_excerpts": count > 10}

    def event(self, session_id: str, run_id: str, seq: int, *, offset: int = 0, include_global: bool = False,
              current_run_id: str | None = None) -> dict:
        if type(seq) is not int or seq < 1:
            raise ValueError("Event sequence must be a positive integer.")
        with self.runs.connect() as db:
            run = self._visible_run(db, session_id, run_id, include_global, current_run_id)
            event = db.execute("SELECT type, data FROM events WHERE run_id=? AND seq=?", (run_id, seq)).fetchone()
            if event is None:
                raise NotFound("History event not found.")
            text = _event_text(event["type"], json.loads(event["data"]), self._memory_calls(db, run_id))
            if not text:
                raise NotFound("History event not found.")
            text, next_offset = _page(text, offset)
            return {"run_id": run_id, "channel": run["channel"], "seq": seq, "source": event["type"], "offset": offset,
                    "text": text, "next_offset": next_offset}

    def field(self, session_id: str, run_id: str, field: str, *, offset: int = 0, include_global: bool = False,
              current_run_id: str | None = None) -> dict:
        if field not in {"task", "output"}:
            raise ValueError("History field must be task or output.")
        with self.runs.connect() as db:
            run = self._visible_run(db, session_id, run_id, include_global, current_run_id)
            text, next_offset = _page(run[field] or "", offset)
            return {"run_id": run_id, "channel": run["channel"], "source": field, "offset": offset,
                    "text": text, "next_offset": next_offset}

    def _visible_run(self, db, session_id, run_id, include_global, current_run_id):
        scope, params = self._scope(db, session_id, include_global, current_run_id)
        run = db.execute(f"""SELECT r.id, r.session_id, s.channel, r.status, r.created_at, r.task, r.output
                             FROM runs r JOIN sessions s ON s.id=r.session_id
                             WHERE {_STATUSES} AND {scope} AND r.id=? AND r.id != ?""",
                         [*params, run_id, current_run_id or ""]).fetchone()
        if run is None:
            raise NotFound("History run not found.")
        return run
