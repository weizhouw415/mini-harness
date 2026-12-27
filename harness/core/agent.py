from __future__ import annotations

import asyncio
import json
import logging
from functools import partial
from urllib.parse import urlsplit
from uuid import uuid4

from harness.artifacts.files import MAX_PREVIEWS
from harness.artifacts.preview import preview
from harness.config import Settings
from harness.core.approval import ApprovalDecision, decide_approval
from harness.core.compaction import (
    compact_context, compaction_requested, is_compact_command, latest_compaction, run_compact_command,
)
from harness.core.context import DEFAULT_BASH_TIMEOUT, build_messages, build_tools, image_input_unavailable
from harness.core.environment import execution_context
from harness.core.llm import (
    LLM, ContextOverflowError, ModelError, ModelRetries, OpenAICompatible, TransientModelError, UnsupportedImageInput,
    llm_for_provider,
)
from harness.core.responses import ChatGPTModel
from harness.core.multimodal import artifact_block, has_visual_result, persist_content
from harness.execution.computer_cli import BROWSER_HELP, CHROME_HELP, COMPUTER_HELP, parse_computer_command
from harness.execution.protocol import MAX_BASH_TIMEOUT
from harness.execution.router import (
    WorkerCallError, WorkerConnection, WorkerDisconnected, WorkerManager, WorkerUnavailable, desktop_workspace_id,
)
from harness.memory.commands import is_memory_command, requests_forget, run_memory_command
from harness.scheduler.commands import MUTATIONS, is_schedule_command, parse_command, run_schedule_command
from harness.tasks.commands import is_task_command, run_task_command
from harness.memory.history import references_history
from harness.memory.recall import recall
from harness.memory.workspace import clip, load_workspace
from harness.memory.working import working_checkpoint
from harness.storage.sqlite import RunStore
from workers.common.actions import (
    CHROME_ACTIONS, GUI_ACTIONS, MAC_ACTIONS, SCROLL_DIRECTIONS, STATE_ACTIONS, app_name, integer_field,
    point_fields, scroll_deltas, text_field,
)

logger = logging.getLogger(__name__)
COMPUTER_ACTIONS = {
    *GUI_ACTIONS, *STATE_ACTIONS, *MAC_ACTIONS, *CHROME_ACTIONS, "observe", "navigate", "press", "download", "upload", "screen_info",
}
COMPUTER_TEXT_FIELDS = {"action", "target", "direction", "url", "selector", "text", "key", "path", "app", "ref"}
COMPUTER_INTEGER_FIELDS = {"x", "y", "end_x", "end_y", "amount", "dx", "dy"}
GUI_TOOLS = {"browser_use", "computer_use"}
TERMINAL_STATUSES = {"completed", "failed", "cancelled"}
ASSISTANT_DELTA_INTERVAL = 0.15


class Agent:
    def __init__(self, settings: Settings, store: RunStore, workers: WorkerManager, llm: LLM, *,
                 capability_config=None, memory_store=None, memory_config=None, chatgpt=None):
        self.chatgpt = chatgpt
        self.check_feishu_plan = None
        self.settings, self.store, self.workers, self.llm = settings, store, workers, llm
        self.capability_config = capability_config
        self.memory_store, self.memory_config = memory_store, memory_config
        self.schedule_service = None
        self.task_service = None
        self.tasks: dict[str, asyncio.Task] = {}

    def schedule(self, run_id: str):
        current = self.tasks.get(run_id)
        if current and not current.done():
            current.add_done_callback(lambda _: self._schedule_queued(run_id))
            return
        task = asyncio.create_task(self._execute(run_id), name=f"run-{run_id}")
        self.tasks[run_id] = task
        task.add_done_callback(lambda _: self.tasks.pop(run_id, None) if self.tasks.get(run_id) is task else None)

    def _schedule_queued(self, run_id: str):
        if self.store.get(run_id)["status"] == "queued":
            self.schedule(run_id)

    async def stop(self):
        tasks = list(self.tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def _execute(self, run_id: str):
        run = self.store.get(run_id)
        worker_id = run["worker_id"]
        self.store.transition(run_id, {"queued"}, "running")

        def bind(worker):
            nonlocal worker_id
            worker_id = worker.worker_id
            self.store.transition(run_id, {"running"}, "running", worker_id=worker_id,
                                  event=("worker_bound", {"worker_id": worker_id,
                                                          "capabilities": worker.capabilities}))

        try:
            if run["route_by_tool"]:
                await self._loop(run, {}, routed_workers={})
                return
            if worker_id:
                worker = await self.workers.resume(worker_id, run_id, run["workspace_id"])
            elif run["worker_target"]:
                worker = await self.workers.acquire_target(
                    run["worker_target"], run_id, run["workspace_id"], on_reserved=bind,
                )
            else:
                worker = await self.workers.acquire(
                    run["requested_worker"], run_id, run["workspace_id"], on_reserved=bind,
                )
            await self._loop(self.store.get(run_id), worker.capabilities,
                             getattr(worker, "skill_profiles", ()), getattr(worker, "skill_directory", ""))
        except WorkerUnavailable as error:
            if not run["route_by_tool"]:
                worker_id = worker_id or getattr(error, "worker_id", None)
            self.store.transition(run_id, {"running"}, "paused", worker_id=worker_id, error=str(error))
        except asyncio.CancelledError:
            if self.store.get(run_id)["status"] == "running":
                self.store.transition(run_id, {"running"}, "paused", worker_id=worker_id, error="Server stopped.")
            raise
        except (ModelError, WorkerCallError) as error:
            self.store.transition(run_id, {"running"}, "failed", error=str(error))
        except Exception:
            logger.exception("Unexpected error in run %s", run_id)
            if self.store.get(run_id)["status"] == "running":
                self.store.transition(run_id, {"running"}, "failed", error="Unexpected server error. Check server logs.")
        finally:
            if self.store.get(run_id)["status"] in TERMINAL_STATUSES:
                await self.release(run_id)

    async def browser_frame(self, run: dict) -> bytes | None:
        frame = getattr(self.workers, "browser_frame", None)
        if frame is None or not run["worker_id"]:
            return None
        try:
            return await frame(run["worker_id"], run["id"])
        except (WorkerUnavailable, WorkerCallError):
            return None

    async def release(self, run_id: str) -> None:
        run = self.store.get(run_id)
        try:
            if not self.store.browser_frame_path(run_id).is_file() and (frame := await self.browser_frame(run)):
                await asyncio.to_thread(self.store.save_browser_frame, run_id, frame)
        except OSError:
            logger.warning("Could not save the final browser frame for run %s", run_id, exc_info=True)
        finally:
            for worker_id in (run["desktop_worker_id"], run["worker_id"]):
                if worker_id:
                    try:
                        await self.workers.release(worker_id, run_id)
                    except (WorkerUnavailable, WorkerCallError):
                        logger.info("Worker cleanup deferred for run %s", run_id)

    async def _routed_worker(self, run_id: str, target: str, enabled: dict) -> WorkerConnection:
        run = self.store.get(run_id)
        binding = "desktop_worker_id" if target == "desktop" else "worker_id"
        workspace_id = run["workspace_id"]
        if target == "desktop":
            workspace_id = desktop_workspace_id(workspace_id)

        def bind(worker):
            kind = "desktop_bound" if target == "desktop" else "worker_bound"
            self.store.transition(run_id, {"running"}, "running", **{binding: worker.worker_id},
                                  event=(kind, {"worker_id": worker.worker_id, "capabilities": worker.capabilities}))

        if worker_id := run[binding]:
            worker = await self.workers.resume(worker_id, run_id, workspace_id)
        else:
            worker = await self.workers.acquire_target(target, run_id, workspace_id, on_reserved=bind)
        self._check_capabilities(worker.capabilities, enabled)
        if target == "browser" and not any(
            event["type"] == "uploads_staged" for event in self.store.events(run_id, include_deltas=False)
        ):
            uploads = self._uploads(run_id)
            if uploads:
                await self._stage_uploads(run_id, worker.worker_id, worker.capabilities, uploads)
                self.store.event(run_id, "uploads_staged", {})
        return worker

    async def _loop(self, run: dict, capabilities: dict, skill_profiles=(), skill_directory="", *,
                    routed_workers: dict[str, WorkerConnection] | None = None):
        run_id = run["id"]
        if self.schedule_service and self.schedule_service.delivers_to_feishu(run_id):
            run = {**run, "delivery_channel": "feishu"}
        provider = run["model_provider_id"]
        plan_run = (provider or "").startswith("siwc-")
        if plan_run:
            if not self.chatgpt:
                raise ModelError("当前服务没有启用 ChatGPT 套餐。")
            guard = None
            if run["channel"] != "web":
                if run["channel"] != "feishu" or self.check_feishu_plan is None:
                    raise ModelError("此来源没有 ChatGPT 套餐授权。")

                guard = partial(self.check_feishu_plan, run)
                guard()
            llm = ChatGPTModel(self.chatgpt, provider, run["model_id"], authorize=guard)
        else:
            llm = llm_for_provider(self.llm, provider, session_id=run["session_id"], model_id=run["model_id"])
        snapshots = [event["data"] for event in self.store.events(run_id, include_deltas=False)
                     if event["type"] == "capability_snapshot"]
        enabled = snapshots[0] if snapshots else (dict(self.capability_config.values) if self.capability_config
                                                  else {"view": True, "register": True, "computer_use": True})
        if not snapshots:
            self.store.event(run_id, "capability_snapshot", enabled)
        if routed_workers is None:
            self._check_capabilities(capabilities, enabled)
        directory = self.store.directory / "artifacts" / run_id
        previous = self.store.previous(run["session_id"], run_id)
        previous_size = len(json.dumps(previous, ensure_ascii=False))
        history_input = run["task"]
        if self.memory_store:
            with self.store.connect() as db:
                if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='memory_inputs'").fetchone():
                    row = db.execute("SELECT user_input FROM memory_inputs WHERE run_id=?", (run_id,)).fetchone()
                    if row:
                        history_input = row["user_input"]
        history_requested = references_history(history_input)
        memory_ids = None
        history_ids = None
        overflow_retries = 0
        await self._prepare_uploads(run, capabilities, stage=routed_workers is None)
        while True:
            events = self.store.events(run_id, include_deltas=False)
            turns = [event["data"] for event in events if event["type"] == "assistant"]
            if turns:
                latest = turns[-1]
                if not latest["calls"]:
                    output = latest["message"]["content"]
                    self.store.transition(run_id, {"running"}, "completed", output=output,
                                          memory_extract=bool(not plan_run and not requests_forget(history_input)
                                                              and self.memory_config
                                                              and self.memory_config.values["enabled"]
                                                              and self.memory_config.values["automatic"]),
                                          skill_review=False if plan_run else "auto")
                    return
                if not await self._deliver(run, capabilities, latest["calls"], events, enabled,
                                           routed_workers=routed_workers):
                    return
                events = self.store.events(run_id, include_deltas=False)
            if len(turns) >= self.settings.max_steps:
                raise ModelError("Maximum number of model steps reached.")
            checkpoint = await working_checkpoint(run, events, self.settings.context_chars, llm, self.store,
                                                  previous=previous)
            compaction = latest_compaction(events)
            if compaction_requested(events) or (compaction is None and previous_size > self.settings.context_chars):
                reason = "requested" if compaction_requested(events) else "budget"
                compaction = await compact_context(run, events, previous, llm, self.store, reason=reason)
            memories, history_matches, memory_documents = [], [], {}
            memory_settings = self.memory_config.values if self.memory_config else {}
            if self.memory_store and memory_settings.get("enabled"):
                personal = memory_settings["personal"]
                budget = self.settings.context_chars // (2 ** overflow_retries)
                memory_documents, excluded = await asyncio.to_thread(
                    load_workspace, self.memory_store, run["session_id"], history_input, personal=personal,
                    budget=budget // 5, using_tools=bool(turns))
                remaining = min(4500, budget // 10)
                if memory_ids is None:
                    snapshot = next((event["data"] for event in events if event["type"] == "memory_snapshot"), None)
                    if snapshot is None:
                        matches = await recall(self.memory_store, run["session_id"], history_input,
                                               include_global=personal, exclude_ids=excluded,
                                               limit=max(1, remaining // 350))
                        snapshot = {"ids": [item["id"] for item in matches]}
                        self.store.event(run_id, "memory_snapshot", snapshot)
                    memory_ids = snapshot["ids"]
                rendered_docs = "\n".join(memory_documents.values())
                for identifier in memory_ids:
                    if identifier in excluded:
                        continue
                    try:
                        item = self.memory_store.get(run["session_id"], identifier, include_global=personal)
                    except ValueError:
                        continue
                    if item["content"] in rendered_docs:
                        continue
                    overhead = len(item["memory_key"]) + len(identifier) + 50
                    if remaining <= overhead:
                        break
                    content = clip(item["content"], remaining // 3, remaining - overhead)
                    memories.append({"id": item["id"], "memory_key": item["memory_key"], "content": content})
                    remaining -= overhead + sum(1 if c.isascii() else 3 for c in content)
                if history_requested:
                    query = (history_input if len(history_input) <= 500
                             else history_input[:249] + " " + history_input[-250:])
                    if history_ids is None:
                        snapshot = next((event["data"] for event in events if event["type"] == "history_snapshot"), None)
                        if snapshot is None:
                            matches = await asyncio.to_thread(
                                self.memory_store.history.search, run["session_id"], query,
                                limit=3, include_global=personal, current_run_id=run_id)
                            snapshot = {"ids": [item["run_id"] for item in matches]}
                            self.store.event(run_id, "history_snapshot", snapshot)
                        history_ids = snapshot["ids"]
                    for identifier in history_ids:
                        try:
                            item = await asyncio.to_thread(
                                self.memory_store.history.get, run["session_id"], identifier, query=query,
                                include_global=personal, current_run_id=run_id)
                        except ValueError:
                            continue
                        history_matches.append({**item, "task": item["task"][:500], "output": item["output"][:500],
                                                "excerpts": item["excerpts"][:2]})
            workspace_worker = routed_workers.get("browser") if routed_workers is not None else None
            worker_id = workspace_worker.worker_id if workspace_worker else None
            if routed_workers is None:
                worker_id = run["worker_id"]
            refresh = getattr(self.workers, "refresh_run_metadata", None)
            if refresh and worker_id:
                worker = await refresh(worker_id, run_id)
                skill_profiles = worker.skill_profiles
                skill_directory = worker.skill_directory
                capabilities = worker.capabilities
            elif routed_workers is not None and not worker_id:
                preview = getattr(self.workers, "preview_run_metadata", None)
                if callable(preview):
                    skill_profiles, skill_directory = await preview("browser")
            environment = None
            list_workers = getattr(self.workers, "list_workers", None)
            if routed_workers is not None and callable(list_workers):
                environment = execution_context(list_workers(), run, routed_workers,
                                                computer_use=enabled.get("computer_use", False))
            # A setting can change during network-backed retrieval or a worker refresh.
            if self.memory_config and self.memory_config.values != memory_settings:
                continue
            messages = build_messages(run, capabilities, skill_profiles, previous, events, directory,
                                      self.settings.context_chars,
                                      file_path=lambda identifier: self.store.run_file(run_id, identifier)[1],
                                      cli_capabilities=enabled, memories=memories, history_matches=history_matches,
                                      memory_documents=memory_documents,
                                      memory_enabled=memory_settings.get("enabled", False),
                                      memory_personal=memory_settings.get("personal", False),
                                      history_requested=history_requested,
                                      working_checkpoint=checkpoint, skill_directory=skill_directory,
                                      compaction=compaction, execution_context=environment)
            try:
                await self._complete_turn(run_id, messages, enabled, llm=llm)
            except ContextOverflowError:
                overflow_retries += 1
                if overflow_retries > 2:
                    raise
                await compact_context(run, events, previous, llm, self.store,
                                      reason="context_overflow", truncate=overflow_retries >= 2)
            except UnsupportedImageInput:
                if image_input_unavailable(events):
                    raise
                results = {event["data"]["call_id"]: event["data"]["result"] for event in events
                           if event["type"] == "tool_result"}
                calls = turns[-1]["calls"] if turns else []
                rejected_calls = [call["call_id"] for call in calls
                                  if has_visual_result(results.get(call["call_id"], {}))]
                self.store.event(run_id, "model_compatibility", {
                    "image_input": "unsupported", "call_ids": rejected_calls,
                })

    async def _complete_turn(self, run_id: str, messages: list[dict], cli_capabilities: dict | None = None, *,
                             llm: LLM | None = None):
        events = self.store.events(run_id, include_deltas=False)
        llm = self.llm if llm is None else llm
        tools = build_tools(cli_capabilities, image_input_supported=not image_input_unavailable(events),
                            max_tool_seconds=self.settings.max_tool_seconds if self.settings else MAX_BASH_TIMEOUT,
                            auto_notify=not isinstance(llm, ChatGPTModel))
        stream_complete = getattr(llm, "stream_complete", None)
        retries = ModelRetries()
        while True:
            generation = {"generation_id": uuid4().hex}
            loop = asyncio.get_running_loop()
            buffered: dict[str, list[str]] = {}
            last_flush = float("-inf")
            scheduled: asyncio.TimerHandle | None = None

            def flush():
                nonlocal last_flush, scheduled
                scheduled = None
                if buffered:
                    delta = {key: "".join(parts) for key, parts in buffered.items()}
                    self.store.event(run_id, "assistant_delta", {**generation, **delta})
                    buffered.clear()
                    last_flush = loop.time()

            def on_delta(delta: dict[str, str]):
                nonlocal scheduled
                for key, text in delta.items():
                    buffered.setdefault(key, []).append(text)
                if scheduled is None:
                    delay = last_flush + ASSISTANT_DELTA_INTERVAL - loop.time()
                    if delay <= 0:
                        flush()
                    else:
                        scheduled = loop.call_later(delay, flush)

            try:
                if isinstance(llm, OpenAICompatible):
                    reply = await llm.stream_complete(messages, tools, on_delta=on_delta, retries=retries,
                                                      include_model_info=True)
                elif stream_complete is not None:
                    reply = await stream_complete(messages, tools, on_delta=on_delta)
                else:
                    reply = await llm.complete(messages, tools)
                message, calls = self._normalize(reply)
            except TransientModelError:
                if not retries.take():
                    raise
            else:
                break
            finally:
                if scheduled is not None:
                    scheduled.cancel()
                flush()
            self.store.event(run_id, "model_retry", {"attempt": retries.used})
            await retries.backoff()
        if reply.get("_compatibility") == {"reasoning_effort": "none"} and not any(
            event["type"] == "model_compatibility" and event["data"].get("reasoning_effort") == "none"
            for event in self.store.events(run_id, include_deltas=False)
        ):
            self.store.event(run_id, "model_compatibility", {"reasoning_effort": "none"})
        self.store.event(run_id, "assistant", {**generation, "message": message, "calls": calls,
                                               "usage": reply.get("_usage")})

    @staticmethod
    def _check_capabilities(capabilities: dict, enabled: dict | None) -> None:
        if enabled and not all(enabled.values()) and capabilities.get("cli_capability_toggles") is not True:
            raise WorkerCallError("This Worker cannot enforce CLI capability settings. Update the Worker and retry.")

    def _uploads(self, run_id: str) -> list[dict]:
        return [file for file in self.store.files(run_id) if file["source"] == "upload"]

    async def _stage_uploads(self, run_id: str, worker_id: str, capabilities: dict, uploads: list[dict]):
        if capabilities.get("artifact_workspace") is not True:
            raise WorkerCallError("This Worker cannot accept attachments. Update the Worker and retry in a new run.")
        for upload in uploads:
            path = self.store.run_file(run_id, upload["id"])[1]
            await self.workers.stage_artifact(worker_id, run_id, upload["path"], await asyncio.to_thread(path.read_bytes))

    async def _prepare_uploads(self, run: dict, capabilities: dict, *, stage: bool = True):
        run_id = run["id"]
        uploads = self._uploads(run_id)
        if not uploads or any(event["type"] == "uploads_ready"
                              for event in self.store.events(run_id, include_deltas=False)):
            return
        if stage:
            await self._stage_uploads(run_id, run["worker_id"], capabilities, uploads)
        content = []
        remaining_images = MAX_PREVIEWS
        remaining_text = min(24_000, self.settings.context_chars // 2)
        for upload in uploads:
            path = self.store.run_file(run_id, upload["id"])[1]
            content.append(artifact_block(upload, "artifact"))
            try:
                blocks = await asyncio.to_thread(preview, path, filename=upload["name"], automatic=True,
                                                 max_images=min(3, remaining_images))
            except (OSError, ValueError):
                blocks = [{"type": "text", "text": "Automatic preview is unavailable. The file is staged."}]
            previews = persist_content(self.store, run_id, blocks, preview_prefix=f"previews/{upload['id']}")
            for block in previews:
                if block["type"] == "image":
                    remaining_images -= 1
                    content.append(block)
                elif remaining_text:
                    text = block["text"][:remaining_text]
                    remaining_text -= len(text)
                    content.append({"type": "text", "text": text})
        self.store.event(run_id, "uploads_ready", {"content": content})

    def _normalize(self, reply: dict) -> tuple[dict, list[dict]]:
        if not isinstance(reply, dict):
            raise TransientModelError("Model returned an invalid assistant message.")
        text = reply.get("content")
        if text is not None and not isinstance(text, str):
            raise ModelError("Model returned invalid assistant content.")
        raw_calls = reply.get("tool_calls") or []
        if not isinstance(raw_calls, list) or len(raw_calls) > 8:
            raise ModelError("Model returned an invalid number of tool calls.")
        message = {"role": "assistant", "content": text}
        reasoning = reply.get("reasoning_content")
        if reasoning is not None:
            if not isinstance(reasoning, str):
                raise ModelError("Model returned invalid reasoning content.")
            message["reasoning_content"] = reasoning
        calls, ids, tool_calls = [], set(), []
        for item in raw_calls:
            try:
                provider_id, function = item["id"], item["function"]
                name, arguments = function["name"], function["arguments"]
            except (KeyError, TypeError) as error:
                raise TransientModelError("Model returned a malformed tool call.") from error
            if not all(isinstance(value, str) for value in (provider_id, name, arguments)):
                raise TransientModelError("Model tool calls require string IDs, names and arguments.")
            if not provider_id or provider_id in ids or len(arguments) > 65_536:
                raise ModelError("Model returned duplicate IDs or oversized tool arguments.")
            ids.add(provider_id)
            tool_calls.append({"id": provider_id, "type": "function", "function": {
                "name": name, "arguments": arguments,
            }})
            call = {"call_id": uuid4().hex, "provider_id": provider_id, "name": name, "arguments": arguments}
            if name != "bash":
                call["unsupported"] = True
            calls.append(call)
        if calls:
            message["tool_calls"] = tool_calls
        elif not text:
            raise TransientModelError("Model returned neither text nor tool calls.")
        return message, calls

    async def _deliver(self, run: dict, capabilities: dict, calls: list[dict], events: list[dict],
                       cli_capabilities: dict | None = None, *,
                       routed_workers: dict[str, WorkerConnection] | None = None) -> bool:
        run_id = run["id"]
        outcomes = {event["data"]["call_id"] for event in events if event["type"] == "tool_result"}
        started = {event["data"]["call_id"]: event["data"] for event in events if event["type"] == "tool_call"}
        approvals = {event["data"]["call_id"]: event["data"]["approved"]
                     for event in events if event["type"] == "approval_decision"}
        requests = {event["data"]["call_id"]: event["data"]
                    for event in events if event["type"] == "approval_requested"}
        for call in calls:
            call_id = call["call_id"]
            if call_id in outcomes:
                continue
            if call_id in started:
                self._result(run_id, call, self._unknown(), tool=started[call_id]["tool"])
                continue
            previous_request = requests.get(call_id)
            try:
                event = self._dispatch_event(call, previous_request, capabilities, cli_capabilities,
                                             route_by_tool=routed_workers is not None)
            except ValueError as error:
                self._result(run_id, call, {"error": str(error)})
                continue
            tool, args = event["tool"], event["arguments"]
            if event.get("schedule_command"):
                try:
                    command = parse_command(args["command"])
                    if self.schedule_service is None:
                        raise ValueError("Scheduled tasks are unavailable.")
                except ValueError as error:
                    self._result(run_id, call, {"exit_code": 1, "stdout": "", "stderr": str(error)}, tool=tool)
                    continue
                if approvals.get(call_id) is False:
                    self._result(run_id, call, {"error": "The operator declined this action."}, tool=tool)
                    continue
                approval_mode = self.store.get(run_id)["approval_mode"]
                needs_confirmation = command.schedule_action in MUTATIONS and approval_mode == "manual"
                if needs_confirmation and call_id not in approvals:
                    event["reason"] = "完全手动模式需要确认定时任务操作。"
                    request_event = ("approval_requested", event) if event != previous_request else None
                    self.store.transition(run_id, {"running"}, "awaiting_approval", approval=event, event=request_event)
                    return False
                if command.schedule_action in MUTATIONS and call_id not in approvals:
                    event["auto_approval_reason"] = "按当前审批模式直接执行定时任务命令。"
                self.store.event(run_id, "tool_call", event)
                result = run_schedule_command(self.schedule_service, command, run)
                self._result(run_id, call, result, tool=tool)
                continue
            if event.get("memory_command"):
                self.store.event(run_id, "tool_call", event)
                result = await asyncio.to_thread(run_memory_command, args["command"], self.memory_store,
                                                 self.memory_config, run)
                self._result(run_id, call, result, tool=tool)
                continue
            if event.get("compact_command"):
                self.store.event(run_id, "tool_call", event)
                result = run_compact_command(args["command"], run, self.store)
                self._result(run_id, call, result, tool=tool)
                continue
            if event.get("task_command"):
                self.store.event(run_id, "tool_call", event)
                if self.task_service is None:
                    result = {"exit_code": 1, "stdout": "", "stderr": "Background tasks are unavailable."}
                else:
                    result = await run_task_command(self.task_service, args["command"], run)
                self._result(run_id, call, result, tool=tool)
                continue
            if approvals.get(call_id) is False:
                self._result(run_id, call, {"error": "The operator declined this action."}, tool=tool)
                continue
            worker_id, worker_capabilities = run["worker_id"], capabilities
            if routed_workers is not None and not event.get("help"):
                target = args["target"] if tool in GUI_TOOLS else "browser"
                if target not in routed_workers:
                    routed_workers[target] = await self._routed_worker(run_id, target, cli_capabilities)
                worker = routed_workers[target]
                worker_id, worker_capabilities = worker.worker_id, worker.capabilities
                if tool in GUI_TOOLS:
                    try:
                        args = event["arguments"] = self._route_computer(args, worker_capabilities)
                    except ValueError as error:
                        self._result(run_id, call, {"error": str(error)}, tool=tool)
                        continue
            if call_id not in approvals:
                approval_mode = self.store.get(run_id)["approval_mode"]
                decision = decide_approval(
                    approval_mode, tool, args, worker_capabilities,
                    trust_cloud_bash=self.settings.trust_cloud_bash,
                )
                if event.get("help") and approval_mode != "manual":
                    decision = ApprovalDecision(False, "仅查看内置命令帮助。")
                if decision.needs_operator:
                    if decision.reason:
                        event["reason"] = decision.reason
                    request_event = ("approval_requested", event) if event != previous_request else None
                    self.store.transition(run_id, {"running"}, "awaiting_approval", approval=event,
                                          event=request_event)
                    return False
                if decision.reason:
                    event["auto_approval_reason"] = decision.reason
                elif previous_request is not None:
                    event["auto_approval_reason"] = "审批模式已更新，操作直接执行。"

            self.store.event(run_id, "tool_call", event)
            try:
                if event.get("help"):
                    help_text = {"browser": BROWSER_HELP, "chrome": CHROME_HELP}.get(event["help"], COMPUTER_HELP)
                    result = {"exit_code": 0, "stdout": help_text, "stderr": ""}
                elif tool == "bash":
                    if (args.get("daemon") or "wait_seconds" in args) and self.task_service is not None:
                        task_id = self.task_service.new_task_id()
                        daemon = bool(args.get("daemon", False))
                        wait_seconds = 0 if daemon else int(args.get("wait_seconds", 0))
                        result = await self.workers.start_task(
                            worker_id, run_id, call_id, task_id, args["command"],
                            wait_seconds=wait_seconds, daemon=daemon,
                        )
                        if result.get("status") == "running":
                            self.task_service.record(
                                task_id=task_id, session_id=run["session_id"], run_id=run_id,
                                worker_id=worker_id, command=args["command"],
                                pid=result.get("pid"), log_path=result.get("log_path"),
                                is_daemon=daemon, status="running",
                            )
                    elif cli_capabilities and not all(cli_capabilities.values()):
                        result = await self.workers.bash(worker_id, run_id, call_id, args["command"], args["timeout"],
                                                         cli_capabilities=cli_capabilities)
                    else:
                        result = await self.workers.bash(worker_id, run_id, call_id, args["command"], args["timeout"])
                elif event.get("entrypoint") == "bash":
                    result = await self._computer_cli(worker_id, run_id, event, worker_capabilities)
                else:
                    result = await self.workers.computer(worker_id, run_id, call_id, args)
            except WorkerDisconnected:
                self._result(run_id, call, self._unknown(), tool=tool)
                raise
            except WorkerCallError as error:
                result = {"error": str(error)}
            self._result(run_id, call, result, tool=tool)
        return True

    def _dispatch_event(self, call: dict, previous_request: dict | None, capabilities: dict,
                        cli_capabilities: dict | None = None, *, route_by_tool: bool = False) -> dict:
        if call.get("unsupported"):
            raise ValueError("Unknown tool. Use bash.")
        if cli_capabilities is not None and not cli_capabilities.get("computer_use"):
            if call["name"] in GUI_TOOLS or (previous_request and previous_request.get("tool") in GUI_TOOLS):
                raise ValueError("This capability is disabled for this run.")
        if previous_request:
            # Resume with the exact target, arguments, and timeout shown for approval.
            return {key: value for key, value in previous_request.items() if key != "reason"}
        args = self._arguments(call)
        event = {"call_id": call["call_id"], "tool": call["name"], "arguments": args}
        if call["name"] == "computer_use":
            # Compatible with native computer calls persisted before the CLI was introduced.
            event["arguments"] = self._route_computer(args, capabilities)
            return event
        if is_memory_command(args["command"]):
            event["memory_command"] = True
            return event
        if is_schedule_command(args["command"]):
            event["schedule_command"] = True
            return event
        if is_compact_command(args["command"]):
            event["compact_command"] = True
            return event
        if is_task_command(args["command"]):
            event["task_command"] = True
            return event
        command = parse_computer_command(args["command"])
        if command is None:
            return event
        if cli_capabilities is not None and not cli_capabilities.get("computer_use"):
            raise ValueError("This capability is disabled for this run.")
        if command.action is None:
            return {**event, "help": command.entrypoint}
        action = self._validate_computer(command.action)
        tool = "browser_use" if command.entrypoint == "browser" else "computer_use"
        if route_by_tool:
            action.setdefault("target", "desktop")
            if action["target"] == "browser":
                tool = "browser_use"
        else:
            action = self._route_computer(action, capabilities)
        if command.observe:
            action["observe"] = True
        if command.output is not None:
            action["output"] = command.output
        return {**event, "tool": tool, "entrypoint": "bash", "arguments": action,
                "command": args["command"], "timeout": args["timeout"]}

    async def _computer_cli(self, worker_id: str, run_id: str, event: dict, capabilities: dict) -> dict:
        action = dict(event["arguments"])
        observe, output = action.pop("observe", False), action.pop("output", None)
        if capabilities.get("computer_cli") is True:
            result = await self.workers.computer_cli(worker_id, run_id, event["call_id"], action,
                                                     observe=observe, output=output, timeout=event["timeout"])
        else:
            if observe or output is not None or action.get("return_state") or action["action"] == "screen_info":
                raise WorkerCallError("This command option requires a Worker with the updated Computer CLI.")
            result = await self.workers.computer(worker_id, run_id, event["call_id"], action)
        output_fields = {key: value for key, value in result.items() if key not in {"image", "content", "error"}}
        if "state_diff" in output_fields:
            output_fields.pop("state", None)
        return {"exit_code": int(bool(result.get("error"))), "stdout": json.dumps(output_fields, ensure_ascii=False),
                "stderr": result.get("error", ""), **result}

    def _arguments(self, call: dict, previous_request: dict | None = None) -> dict:
        try:
            # Keep the exact arguments already presented to the operator on resume.
            args = previous_request["arguments"] if previous_request else json.loads(call["arguments"])
        except ValueError as error:
            raise ValueError("Tool arguments must be a JSON object.") from error
        if not isinstance(args, dict):
            raise ValueError("Tool arguments must be a JSON object.")
        if call["name"] == "bash":
            command = args.get("command")
            timeout_limit = min(self.settings.max_tool_seconds, MAX_BASH_TIMEOUT)
            timeout = args.get("timeout", min(DEFAULT_BASH_TIMEOUT, timeout_limit))
            if set(args) - {"command", "timeout", "wait_seconds", "daemon"} or not isinstance(command, str) or not command.strip():
                raise ValueError("bash requires a nonempty command string and optional timeout, wait_seconds, or daemon.")
            if type(timeout) is not int or not 1 <= timeout <= timeout_limit:
                raise ValueError(f"bash timeout must be 1–{timeout_limit} seconds.")
            normalized = {"command": command, "timeout": timeout}
            if "wait_seconds" in args:
                wait_seconds = args["wait_seconds"]
                if type(wait_seconds) is not int or not 0 <= wait_seconds <= timeout_limit:
                    raise ValueError(f"bash wait_seconds must be 0–{timeout_limit} seconds.")
                normalized["wait_seconds"] = wait_seconds
            if "daemon" in args:
                if type(args["daemon"]) is not bool:
                    raise ValueError("bash daemon must be a boolean.")
                normalized["daemon"] = args["daemon"]
            return normalized
        if call["name"] != "computer_use":
            raise ValueError("Unknown tool.")
        return self._validate_computer(args)

    @staticmethod
    def _validate_computer(args: dict) -> dict:
        if not isinstance(args.get("action"), str) or args["action"] not in COMPUTER_ACTIONS:
            raise ValueError("Unknown computer action.")
        for key, value in args.items():
            if key == "return_state" and type(value) is bool:
                continue
            if key == "full" and type(value) is bool and args["action"] in {"state", "chrome_state"}:
                continue
            if key == "tab" and args["action"] == "chrome_use" and integer_field(args, "tab") > 0:
                continue
            if key in COMPUTER_TEXT_FIELDS and type(value) is str:
                continue
            if key in COMPUTER_INTEGER_FIELDS and type(value) is int:
                continue
            raise ValueError(f"Invalid computer action argument: {key}.")
        if "target" in args and args["target"] not in {"browser", "desktop"}:
            raise ValueError("Computer target must be browser or desktop.")
        if "direction" in args and args["direction"] not in SCROLL_DIRECTIONS:
            raise ValueError("Scroll direction must be up, down, left, or right.")
        action = args["action"]
        if action in CHROME_ACTIONS:
            if args.get("target") != "desktop" or {"url", "path", "selector"} & args.keys():
                raise ValueError("Shared Chrome requires a desktop and a selected tab.")
            action = action.removeprefix("chrome_")
            if action == "use" and "tab" not in args:
                raise ValueError("Choose a shared tab ID.")
        if action == "open_app":
            app_name(args)
        elif action in {"click_ref", "fill"}:
            text_field(args, "ref", limit=10)
            if action == "fill":
                text_field(args, "text", allow_empty=True, limit=4096)
        elif action == "navigate":
            url = urlsplit(args.get("url", ""))
            if url.scheme not in {"http", "https"} or not url.hostname or url.username or url.password:
                raise ValueError("Navigate requires an HTTP or HTTPS URL without embedded credentials.")
        elif action in {"click", "double_click", "right_click", "download"}:
            if "selector" in args:
                text_field(args, "selector")
            else:
                point_fields(args)
        elif action in {"move", "drag"}:
            point_fields(args)
            if action == "drag":
                point_fields(args, "end_x", "end_y")
        elif action in {"key", "press"}:
            text_field(args, "key", limit=80)
        elif action == "type":
            text_field(args, "text", allow_empty=True, limit=100_000)
        elif action == "scroll":
            scroll_deltas(args)
            if "x" in args or "y" in args:
                point_fields(args)
        elif action == "upload":
            text_field(args, "selector")
            text_field(args, "path")
        return args

    @staticmethod
    def _route_computer(args: dict, capabilities: dict) -> dict:
        native_target = "browser" if capabilities.get("environment") == "cloud-browser" else "desktop"
        targets = capabilities.get("computer_targets")
        target = args.get("target", native_target)
        if capabilities.get("computer") is False:
            raise ValueError(f"Computer operations are unavailable on target {target}.")
        if target == "desktop" and args["action"] in {"click", "double_click", "right_click"}:
            point_fields(args)
        actions = targets.get(target) if isinstance(targets, dict) else capabilities.get("actions")
        state_action = "chrome_state" if args["action"] in CHROME_ACTIONS else "state"
        if args.get("return_state") and (not isinstance(actions, list) or state_action not in actions
                                        or capabilities.get("computer_cli") is not True):
            raise ValueError("This Worker cannot return --state. No action taken. Use --observe instead.")
        if not isinstance(targets, dict):
            if target != native_target:
                raise ValueError(f"This worker does not support computer target: {target}.")
            return args

        if not isinstance(actions, list):
            raise ValueError(f"This worker does not support computer target: {target}.")
        supported_action = "screenshot" if args["action"] == "screen_info" else args["action"]
        if supported_action not in actions:
            raise ValueError(f"Computer action {args['action']} is unavailable on target {target}.")
        return {**args, "target": target}

    @staticmethod
    def _unknown() -> dict:
        return {"error": "The action outcome is unknown after interruption. Inspect the worker state before retrying.",
                "outcome_unknown": True}

    def _result(self, run_id: str, call: dict, result: dict, *, tool: str | None = None):
        result = dict(result)
        blocks = result.pop("content", None)
        content = (persist_content(self.store, run_id, blocks) if isinstance(blocks, list) else [])
        image = result.pop("image", None)
        mime = result.pop("mime_type", "image/png")
        if image is not None:
            extension = {"image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp"}.get(mime)
            if not isinstance(image, bytes) or not extension or len(image) > 12 * 1024 * 1024:
                result["error"] = "Invalid or oversized worker screenshot."
            else:
                name = call["call_id"] + extension
                file = self.store.add_run_file(run_id, "preview", f"screenshots/{name}", image,
                                               mime_type=mime, legacy_name=name)
                content.append(artifact_block(file, "image"))
                result.update({"artifact": name, "mime_type": mime})
        if content:
            result["content"] = content
        self.store.event(run_id, "tool_result", {"call_id": call["call_id"], "tool": tool or call["name"],
                                                 "result": result})
