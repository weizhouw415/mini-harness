"""Bounded memory context for the main agent. File contents never become system instructions."""

from __future__ import annotations

import logging
import re
from datetime import UTC, datetime

from harness.memory.curation import active_conflicts, suppressed_sources
from harness.memory.documents import generated_line
from harness.memory.history import references_history
from harness.memory.owners import WEB_OWNER, owner_for

logger = logging.getLogger(__name__)

_SHARED = {"SOUL.md": 500, "IDENTITY.md": 150, "AGENTS.md": 800}
_PERSONAL = {"USER.md": 800, "MEMORY.md": 1000}
_TOOL_REQUEST = re.compile(
    r"工具|环境|工作区|目录|路径|终端|部署|安装|配置|命令|编译|调试|运行|代码|脚本|浏览器|桌面|文件|仓库|服务器|"
    r"\b(?:tools?|environment|workspace|path|directory|repo|config\w*|worker|shell|terminal|command|"
    r"install|deploy|run|build|debug|code|script|browser|desktop|files?|server|git|bash|python)\b", re.I)
_DIARY_REQUEST = re.compile(
    r"今天|昨天|前天|最近|前几天|日记|近况|回顾|继续|接着|上回|"
    r"\b(?:today|yesterday|recent\w*|diary|journal|recap|resume|continue)\b", re.I)


def clip(text, tokens, chars):
    """Conservative approximation for mixed Chinese/English without a provider tokenizer."""
    units = tokens * 3
    for i, ch in enumerate(text):
        units -= 1 if ch.isascii() else 3
        if units < 0 or i >= chars:
            return text[:max(0, i - 1)] + "…" if i else ""
    return text


def load_workspace(store, session_id, query, *, personal, budget, using_tools=False):
    documents = store.documents
    result, excluded = {}, set()
    with store.runs.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        owner = owner_for(db, session_id)
        limits = dict(_SHARED)
        if personal:
            limits.update(_PERSONAL)
            excluded.update(active_conflicts(db, owner))
            if using_tools or _TOOL_REQUEST.search(query):
                limits["TOOLS.md"] = 500
            if references_history(query) or _DIARY_REQUEST.search(query):
                today = datetime.now(UTC).date().isoformat()
                try:
                    recent = [name for name in documents.list(owner) if name.startswith("memory/")
                              and name[7:17] <= today][:2]
                    for name in recent:
                        limits[name] = 800 // len(recent)
                except (OSError, ValueError):
                    logger.warning("Cannot list memory journals")
        # Per-file caps reserve room for every core file even when one is very large.
        total = sum(limits.values())
        items = {}
        for name in limits:
            try:
                item = documents.read(WEB_OWNER if name in _SHARED else owner, name, db=db)
            except (OSError, ValueError):
                logger.warning("Skipping unavailable memory document %s", name)
                continue
            items[name] = item
            excluded.update(item["suppressed"])

        if personal:
            excluded.update(suppressed_sources(db, owner))
        # A previous revision, an expired source or a pending refresh must not resurrect old facts.
        sources = {identifier for item in items.values() for identifier in item["generated"]}
        current = {}
        if sources:
            marks = ",".join("?" for _ in sources)
            current = {row["id"]: generated_line(row["content"]) for row in db.execute(
                f"SELECT id,content FROM memories WHERE scope='global' AND scope_id=? AND id IN ({marks})",
                (owner, *sources))}
        for name, item in items.items():
            managed = {line: key for key, line in item["generated"].items()}
            lines, generated = [], []
            for line in item["content"].splitlines():
                key = managed.get(line)
                if key and (key in excluded or current.get(key) != line):
                    continue
                if key:
                    generated.append(line)
                else:
                    lines.append(line)
            if generated:
                lines.extend(["", "自动整理（仅作参考）", *generated])
            text = clip("\n".join(lines).strip(), limits[name], budget * limits[name] // total)
            if text:
                result[name] = text
                excluded.update(managed[line] for line in text.splitlines() if line in managed)
    return result, excluded
