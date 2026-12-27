"""Automatic and CLI-triggered context compaction for long runs and sessions.

Compaction summarizes earlier session runs into durable ``run_summary`` events and
forces a working checkpoint over the current run's trace. A ``context_compaction``
event on the current run tells build_messages to use the summaries and, in the
emergency stage, to truncate large tool results. The full trace always remains in
the run history.
"""

from __future__ import annotations

import json
import logging
import re

from harness.core.multimodal import model_result
from harness.memory.working import PROMPT, bounded_group, parse_state, working_checkpoint

logger = logging.getLogger(__name__)

COMPACT_GUIDANCE = """## Context management
When earlier execution details are no longer needed, run one standalone `harness compact`
command in Bash to summarize them before the next model step. The full trace remains in
the run history. Compaction also runs automatically when the context grows too large."""

_COMPACT_COMMAND = re.compile(
    r"(?:harness|'harness'|\"harness\")[ \t]+(?:compact|'compact'|\"compact\")(?:[ \t]+(?:--help|help))?"
)


def is_compact_command(command: str) -> bool:
    return bool(_COMPACT_COMMAND.fullmatch(command.strip()))


def run_compact_command(command: str, run: dict, store) -> dict:
    """Server-side handler for the agent's `harness compact` Bash command."""
    if not is_compact_command(command):
        return {"exit_code": 1, "stdout": "", "stderr": "Use one standalone harness compact command."}
    if command.strip().split()[-1] in {"--help", "help"}:
        value = {"help": COMPACT_GUIDANCE}
    else:
        events = store.events(run["id"], include_deltas=False)
        applied = max((event["seq"] for event in events if event["type"] == "context_compaction"), default=0)
        if any(event["type"] == "compaction_requested" and event["seq"] > applied for event in events):
            value = {"status": "already_scheduled"}
        else:
            store.event(run["id"], "compaction_requested", {"source": "agent"})
            value = {"status": "scheduled"}
        value["note"] = ("Earlier steps will be summarized before the next model step. "
                         "Continue the task normally.")
    return {"exit_code": 0, "stdout": json.dumps(value, ensure_ascii=False), "stderr": ""}


def latest_compaction(events: list[dict]) -> dict | None:
    return next((event["data"] for event in reversed(events) if event["type"] == "context_compaction"), None)


def compaction_requested(events: list[dict]) -> bool:
    applied = max((event["seq"] for event in events if event["type"] == "context_compaction"), default=0)
    return any(event["type"] == "compaction_requested" and event["seq"] > applied for event in events)


def _fallback_summary(prior: dict) -> dict:
    """Extractive summary used when the model cannot produce one."""
    text = json.dumps(prior["events"], ensure_ascii=False)
    paths = list(dict.fromkeys(re.findall(r"(?:/|\./|\.\./)[\w./~@+-]{2,240}", text)))[:100]
    return {"goal": prior["task"][:2000], "constraints": [],
            "completed": [prior["output"][:4000]] if prior["output"] else [],
            "pending": [], "paths": paths, "current_issue": (prior["error"] or "")[:1000]}


async def summarize_previous(previous: list[dict], llm, store) -> dict:
    """Summarize earlier session runs once; reuse the durable summaries afterwards."""
    summaries = {}
    for prior in previous:
        existing = next((event["data"] for event in reversed(prior["events"])
                         if event["type"] == "run_summary"), None)
        if existing is not None:
            summaries[prior["id"]] = existing["summary"]
            continue
        trace = []
        for event in prior["events"]:
            if event["type"] not in {"assistant", "tool_result"}:
                continue
            data = event["data"]
            if event["type"] == "assistant" and isinstance(data.get("message"), dict):
                data = {**data, "message": {key: value for key, value in data["message"].items()
                                             if key != "reasoning_content"}}
            elif event["type"] == "tool_result":
                data = {**data, "result": model_result(data, latest=False)}
            trace.append(data)
        source = json.dumps({"task": prior["task"], "status": prior["status"], "error": prior["error"],
                             "output": prior["output"], "trace": bounded_group(trace)}, ensure_ascii=False)
        try:
            reply = await llm.complete([{"role": "system", "content": PROMPT},
                                        {"role": "user", "content": source}], [])
            summary = parse_state(reply.get("content"))
        except Exception:
            logger.exception("Run summary failed for run %s", prior["id"])
            summary = _fallback_summary(prior)
        store.event(prior["id"], "run_summary", {"summary": summary})
        summaries[prior["id"]] = summary
    return summaries


async def compact_context(run: dict, events: list[dict], previous: list[dict], llm, store, *,
                          reason: str, truncate: bool = False) -> dict:
    """Compact the session history and the current run, then record how to build messages."""
    summaries = await summarize_previous(previous, llm, store) if previous else {}
    await working_checkpoint(run, events, 0, llm, store, previous=previous)
    previous_compaction = latest_compaction(events)
    truncate = bool(truncate or (previous_compaction and previous_compaction.get("truncate")))
    data = {"reason": reason, "previous": summaries, "truncate": truncate}
    store.event(run["id"], "context_compaction", data)
    return data
