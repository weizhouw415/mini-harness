from __future__ import annotations

import asyncio
import json
import logging
import secrets
from ipaddress import ip_address
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import unquote

import httpx
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, WebSocket
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, StrictBool

from harness.api.chatgpt import ModelChoice, Selection, chatgpt_router
from harness.api.memory_documents import document_router
from harness.api.model_cli import cli_model_router
from harness.siwc import Accounts
from harness.artifacts.files import MAX_FILE_BYTES, MAX_UPLOADS, file_name
from harness.channels.feishu import FeishuService, FeishuSettings, MAX_TASK_LENGTH
from harness.channels.feishu_registration import FeishuRegistration, RegistrationMode
from harness.channels.feishu_transport import FeishuTransport
from harness.config import CapabilityConfig, MemoryConfig, ModelConfig, Settings
from harness.core.agent import Agent, TERMINAL_STATUSES
from harness.core.llm import ModelError, OpenAICompatible
from harness.execution.router import WorkerManager, WorkerTarget, WorkerUnavailable, desktop_workspace_id
from harness.skills.migration import migrate_skill_catalog
from harness.storage.sqlite import Conflict, NotFound, RunStore, SessionChannel
from harness.memory.store import MemoryStore
from harness.memory.jobs import MemoryJobs
from harness.power import KeepAwake
from harness.skills.jobs import SkillReviewJobs
from harness.scheduler.jobs import ScheduleJobs
from harness.scheduler.service import ScheduleService
from harness.scheduler.triggers import ScheduleError
from harness.tasks.jobs import BackgroundTaskJobs
from harness.tasks.service import BackgroundTaskService


class RunRequest(BaseModel):
    task: str = Field(default="", max_length=MAX_TASK_LENGTH)
    session_id: str | None = None
    worker_id: str | None = None
    worker_target: WorkerTarget | None = None
    route_by_tool: StrictBool = False
    approval_mode: Literal["manual", "auto", "allow"] | None = None
    upload_ids: list[Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")]] = Field(
        default_factory=list, max_length=MAX_UPLOADS,
    )


class PlanRunRequest(RunRequest):
    chatgpt: Selection


class ScheduleRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)
    name: str | None = None
    task: str | None = None
    cron: str | None = None
    every: str | None = None
    at: str | None = None
    local_at: str | None = None
    delay: str | None = Field(default=None, alias="in")
    timezone: str | None = None
    worker_id: str | None = None
    approval_mode: Literal["auto", "manual", "allow"] | None = None
    max_runs: int | None = None
    delivery_channel: Literal["web", "feishu"] | None = None
    delivery_recipient: str | None = None
    session_id: str | None = None
    paused: StrictBool | None = None


class ApprovalRequest(BaseModel):
    call_id: str
    approved: StrictBool


class ApprovalModeRequest(BaseModel):
    approval_mode: Literal["manual", "auto", "allow"]


class CapabilityRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    view: StrictBool
    register_artifacts: StrictBool = Field(alias="register")
    computer_use: StrictBool


class KeepAwakeRequest(BaseModel):
    enabled: StrictBool


class MemorySettingsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: StrictBool
    automatic: StrictBool
    personal: StrictBool


class MemoryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    session_id: str
    key: str = Field(min_length=1, max_length=256)
    content: str = Field(min_length=1, max_length=4000)
    kind: Literal["preference", "fact", "project", "episode", "short_term"] = "preference"
    scope: Literal["session", "global"] = "session"
    expected_version: int | None = None


class ModelRequest(BaseModel):
    model: str = Field(max_length=256)
    base_url: str = Field(max_length=2048)
    api_key: str | None = Field(default=None, max_length=8192)


class ProviderRequest(ModelRequest):
    name: str = Field(max_length=256)
    models: list[str] | None = Field(default=None, max_length=500)


class ProviderProbeRequest(BaseModel):
    base_url: str = Field(max_length=2048)
    api_key: str | None = Field(default=None, max_length=8192)
    provider_id: str | None = None
    model: str = Field(default="", max_length=256)


class ChatMessage(BaseModel):
    role: Literal["system", "user", "assistant", "developer"]
    content: str


class ChatRequest(BaseModel):
    model: str | None = None
    messages: list[ChatMessage] = Field(min_length=1, max_length=32)
    stream: bool = False
    session_id: str | None = None
    worker_id: str | None = None


def create_app(settings: Settings | None = None, *, llm=None, worker_manager=None,
               local_ui=False, feishu_transport_factory=FeishuTransport) -> FastAPI:
    settings = settings or Settings.from_env()
    if not settings.api_token:
        raise ValueError("Set HARNESS_API_TOKEN to protect the API.")
    if not settings.worker_secret and worker_manager is None:
        raise ValueError("Set HARNESS_WORKER_SECRET or HARNESS_WORKER_SECRETS to authenticate workers.")
    if settings.max_steps < 1 or settings.context_chars < 1_000 or settings.max_tool_seconds < 1:
        raise ValueError("Invalid run limits.")
    store = RunStore(settings.data_dir)
    keep_awake = KeepAwake(settings.data_dir, local_ui=local_ui)
    model_config = ModelConfig(settings)
    accounts = Accounts(settings.data_dir) if local_ui else None
    capability_config = CapabilityConfig(settings)
    memory_config = MemoryConfig(settings)
    memory_store = MemoryStore(store, memory_config)

    def retain_run(worker_id: str, run_id: str, workspace_id: str) -> bool:
        try:
            run = store.get(run_id)
        except NotFound:
            return False
        if run["status"] in TERMINAL_STATUSES:
            return False
        if run["worker_id"] == worker_id and run["workspace_id"] == workspace_id:
            return True
        return (run["route_by_tool"] and run["desktop_worker_id"] == worker_id
                and desktop_workspace_id(run["workspace_id"]) == workspace_id)

    workers = (worker_manager if worker_manager is not None
               else WorkerManager(settings.worker_secret, retain_run=retain_run,
                                  workspace_worker=store.workspace_worker, bind_workspace_worker=store.bind_workspace_worker))
    migrate_skill_catalog(settings.data_dir / "skills", settings.skills_dir)
    llm = llm if llm is not None else OpenAICompatible(model_config)
    agent = Agent(settings, store, workers, llm, capability_config=capability_config,
                  memory_store=memory_store, memory_config=memory_config, chatgpt=accounts)
    memory_jobs = MemoryJobs(store, memory_store, llm, memory_config)
    skill_jobs = SkillReviewJobs(store, llm, settings.skills_dir)
    schedules = ScheduleService(store, agent)
    schedule_jobs = ScheduleJobs(schedules)
    agent.schedule_service = schedules
    task_service = BackgroundTaskService(store, workers, agent)
    task_jobs = BackgroundTaskJobs(task_service)
    agent.task_service = task_service

    def start(task: str, session_id: str | None, worker_id: str | None,
              approval_mode: Literal["manual", "auto", "allow", "legacy"] = "legacy",
              upload_ids: list[str] | None = None, *, worker_target: WorkerTarget | None = None,
              route_by_tool: bool = False, local_model: tuple[str, str] | None = None,
              memory_input: str | None = None, run_id: str | None = None, channel: SessionChannel = "web"):
        if upload_ids and not task.strip():
            task = "请查看我上传的附件。"
        if not task.strip() or len(task) > MAX_TASK_LENGTH:
            raise HTTPException(422, f"The task must contain 1 to {MAX_TASK_LENGTH} characters.")
        if worker_id is not None and worker_target is not None:
            raise HTTPException(422, "Specify either worker_id or worker_target.")
        if route_by_tool and (worker_id is not None or worker_target is not None):
            raise HTTPException(422, "Tool routing cannot be combined with a fixed worker_id or worker_target.")
        run = store.create(task, session_id, worker_id, approval_mode, upload_ids=upload_ids,
                           worker_target=worker_target, route_by_tool=route_by_tool,
                           memory_input=memory_input if memory_input is not None else task,
                           run_id=run_id, channel=channel, local_model=local_model)
        agent.schedule(run["id"])
        return store.get(run["id"], include_files=True)

    def start_feishu(task: str, session_id: str | None, run_id: str, *, upload_ids: list[str]):
        return start(task, session_id, None, "auto", upload_ids, worker_target="browser", run_id=run_id,
                     channel="feishu")

    def decide_approval(run_id: str, request: ApprovalRequest):
        run = store.get(run_id)
        if run["status"] != "awaiting_approval" or run["approval"]["call_id"] != request.call_id:
            raise Conflict("This call is not awaiting approval.")
        store.transition(run_id, {"awaiting_approval"}, "queued",
                         event=("approval_decision", request.model_dump()))
        agent.schedule(run_id)
        return store.get(run_id)

    def decide_feishu(run_id: str, call_id: str, approved: bool):
        decide_approval(run_id, ApprovalRequest(call_id=call_id, approved=approved))

    async def cancel_task(run_id: str):
        store.get(run_id)
        store.transition(run_id, {"queued", "running", "paused", "awaiting_approval"}, "cancelled")
        task = agent.tasks.get(run_id)
        if task and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await agent.release(run_id)
        return store.get(run_id)

    feishu = FeishuService(store, start_feishu, feishu_transport_factory, decide_feishu,
                           model_config=model_config, cancel_task=cancel_task, accounts=accounts)
    agent.check_feishu_plan = feishu.check_plan_run
    schedules.feishu_settings = lambda: feishu.config
    feishu_registration = FeishuRegistration(feishu)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        store.recover_interrupted()
        for run_id in schedules.release_obsolete_create_approvals():
            agent.schedule(run_id)
        memory_jobs.start()
        skill_jobs.start()
        schedule_jobs.start()
        await task_service.reconcile_on_startup()
        task_jobs.start()
        feishu.start()
        try:
            if keep_awake.enabled:
                try:
                    keep_awake.start()
                except OSError:
                    logging.getLogger(__name__).exception("Could not prevent idle system sleep")
            yield
        finally:
            keep_awake.stop()
            if accounts:
                await accounts.stop()
            await feishu_registration.stop()
            await feishu.stop()
            await task_jobs.stop()
            await schedule_jobs.stop()
            await skill_jobs.stop()
            await memory_jobs.stop()
            await agent.stop()

    app = FastAPI(title="Mini Harness", version="0.1.0", lifespan=lifespan)
    app.state.store, app.state.workers = store, workers
    app.state.schedules = schedules
    app.state.schedule_jobs = schedule_jobs
    app.state.tasks = task_service
    app.state.task_jobs = task_jobs
    app.state.feishu = feishu

    async def authorize(authorization: str = Header(default="")):
        prefix, _, value = authorization.partition(" ")
        if prefix.lower() != "bearer" or not secrets.compare_digest(
            value.encode("utf-8"), settings.api_token.encode("utf-8")
        ):
            raise HTTPException(401, "Bearer authentication required.", headers={"WWW-Authenticate": "Bearer"})

    protected = [Depends(authorize)]

    def is_local_peer(request: Request) -> bool:
        if (
            not local_ui or request.url.hostname not in {"localhost", "127.0.0.1", "::1"}
            or any(name in request.headers for name in ("forwarded", "x-forwarded-for", "x-forwarded-host"))
            or request.client is None
        ):
            return False
        try:
            return ip_address(request.client.host).is_loopback
        except ValueError:
            return False

    def is_local_ui(request: Request) -> bool:
        return (is_local_peer(request) and request.headers.get("sec-fetch-site") == "same-origin"
                and request.headers.get("x-harness-ui") == "1")

    def require_local_cli(request: Request):
        if not is_local_peer(request) or "origin" in request.headers or "sec-fetch-site" in request.headers:
            raise HTTPException(403, "模型管理命令只允许通过本机回环地址直连。")

    async def authorize_control(request: Request, authorization: str = Header(default="")):
        if not is_local_ui(request):
            await authorize(authorization)

    control = [Depends(authorize_control)]

    @app.exception_handler(NotFound)
    async def not_found(_, error):
        return JSONResponse({"detail": str(error)}, 404)

    @app.exception_handler(Conflict)
    async def conflict(_, error):
        return JSONResponse({"detail": str(error)}, 409)

    @app.exception_handler(ScheduleError)
    async def schedule_error(_, error):
        return JSONResponse({"detail": str(error)}, 422)

    @app.exception_handler(ModelError)
    async def model_error(_, error):
        return JSONResponse({"detail": str(error)}, 502)

    @app.exception_handler(RequestValidationError)
    async def validate_request(request: Request, error: RequestValidationError):
        if request.url.path.startswith("/ui/memory/documents/"):
            return JSONResponse({"detail": "请检查文档大小、版本和操作类型。"}, 422)
        if request.url.path.rstrip("/") == "/v1/settings/feishu":
            # Validation errors can otherwise echo the credential or the request body.
            return JSONResponse({"detail": "飞书配置格式有误，请检查 App ID、App Secret 和用户 Open ID。"}, 422)
        return await request_validation_exception_handler(request, error)

    @app.get("/health")
    async def health():
        return {"status": "ok"}

    web = Path(__file__).with_name("web")
    # Keep the UI paired with the routes loaded by this process. Serving files
    # from disk on each request can mix a newly updated UI with an older server.
    web_media_types = {
        "index.html": "text/html",
        "logo.svg": "image/svg+xml",
        "logo-light.svg": "image/svg+xml",
        "app.js": "text/javascript",
        "chatgpt.js": "text/javascript",
        "schedule.js": "text/javascript",
        "memory.js": "text/javascript",
        "schedule.css": "text/css",
        "tasks.js": "text/javascript",
        "tasks.css": "text/css",
        "appearance.js": "text/javascript",
        "style.css": "text/css",
        "settings.css": "text/css",
        "markdown.js": "text/javascript",
        "markdown.css": "text/css",
        "marked.umd.js": "text/javascript",
        "purify.min.js": "text/javascript",
    }
    web_assets = {name: (web / name).read_bytes() for name in web_media_types}

    @app.get("/", include_in_schema=False)
    async def web_ui():
        return Response(web_assets["index.html"], media_type=web_media_types["index.html"], headers={
            "Content-Security-Policy": "default-src 'self'; img-src 'self' blob:; "
                                       "object-src 'none'; base-uri 'none'; frame-ancestors 'none'",
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "no-cache",
        })

    def model_status():
        config = model_config.values
        return JSONResponse({
            "configured": bool(config["model"]), "model": config["model"],
            "base_url": config["base_url"], "has_api_key": bool(config["api_key"]),
        }, headers={"Cache-Control": "no-store"})

    def providers_status():
        plan = accounts.status() if accounts else None
        if plan is not None:
            config = feishu.config
            plan["feishu"] = {"app_id": config.app_id, "binding": accounts.feishu_binding(),
                              "open_ids": config.allowed_open_ids if config.enabled else []}
        return JSONResponse({
            "chatgpt": plan,
            "providers": [{"id": p["id"], "name": p["name"], "model": p["model"],
                           "base_url": p["base_url"], "models": p["models"], "has_api_key": bool(p["api_key"])}
                          for p in model_config.providers],
            "active_provider_id": model_config.active_provider_id,
            "configured": plan["ready"] if plan and plan["selected"] else bool(model_config.values["model"]),
        }, headers={"Cache-Control": "no-store"})

    def require_local_model_access(request: Request):
        if not is_local_ui(request):
            raise HTTPException(403, "Open the Web UI on the local server's loopback address.")

    if accounts:
        app.include_router(chatgpt_router(accounts, require_local_model_access, feishu))
        cli_access = [*protected, Depends(require_local_cli)]
        app.include_router(cli_model_router(model_config, accounts, cli_access))

        @app.post("/ui/chatgpt/runs", status_code=202, include_in_schema=False)
        async def plan_run(request: Request, body: PlanRunRequest):
            require_local_model_access(request)
            choice = body.chatgpt
            if choice.model_dump() != accounts.status()["selected"]:
                raise HTTPException(409, "模型设置已更改，请刷新页面后重试。")
            accounts.check_model(choice.id, choice.model)
            return start(body.task, body.session_id, body.worker_id, body.approval_mode or "legacy",
                         body.upload_ids, worker_target=body.worker_target, route_by_tool=body.route_by_tool,
                         local_model=(choice.id, choice.model))

    @app.get("/v1/settings/feishu", dependencies=control)
    async def read_feishu_settings():
        return JSONResponse(feishu.status(), headers={"Cache-Control": "no-store"})

    @app.put("/v1/settings/feishu", dependencies=control)
    async def write_feishu_settings(config: FeishuSettings):
        try:
            await feishu.save(config)
        except ValueError as error:
            raise HTTPException(422, str(error)) from error
        return JSONResponse(feishu.status(), headers={"Cache-Control": "no-store"})

    @app.post("/v1/settings/feishu/registration", dependencies=control, status_code=202)
    async def start_feishu_registration(mode: RegistrationMode = "create"):
        return JSONResponse(feishu_registration.start(mode), status_code=202, headers={"Cache-Control": "no-store"})

    @app.get("/v1/settings/feishu/registration/{registration_id}", dependencies=control)
    async def read_feishu_registration(registration_id: str):
        return JSONResponse(feishu_registration.status(registration_id), headers={"Cache-Control": "no-store"})

    @app.delete("/v1/settings/feishu/registration/{registration_id}", dependencies=control, status_code=204)
    async def cancel_feishu_registration(registration_id: str):
        await feishu_registration.cancel(registration_id)
        return Response(status_code=204)

    app.include_router(document_router(memory_store.documents, require_local_model_access))

    @app.get("/ui/memory/settings", include_in_schema=False)
    async def read_memory_settings(request: Request):
        require_local_model_access(request)
        return JSONResponse(memory_config.values, headers={"Cache-Control": "no-store"})

    @app.put("/ui/memory/settings", include_in_schema=False)
    async def write_memory_settings(request: Request, config: MemorySettingsRequest):
        require_local_model_access(request)
        memory_config.save(config.model_dump())
        return JSONResponse(memory_config.values, headers={"Cache-Control": "no-store"})

    @app.get("/v1/memory", dependencies=control)
    async def search_memory(session_id: str, q: str = ""):
        return memory_store.search(session_id, q, limit=50, include_global=memory_config.values["personal"])

    @app.post("/v1/memory", dependencies=control)
    def remember(request: MemoryRequest):
        if request.scope == "global" and not memory_config.values["personal"]:
            raise HTTPException(403, "Personal memory is disabled.")
        try:
            return memory_store.remember(request.session_id, request.key, request.content, scope=request.scope,
                                         kind=request.kind, expected_version=request.expected_version)
        except ValueError as error:
            if isinstance(error, (Conflict, NotFound)):
                raise
            raise HTTPException(422, str(error)) from error

    @app.get("/v1/memory/profile", dependencies=control)
    async def memory_profile(session_id: str):
        items = memory_store.search(session_id, limit=100, include_global=memory_config.values["personal"])
        return [item for item in items if item["kind"] == "preference"][:10]

    def require_history_enabled():
        if not memory_config.values["enabled"]:
            raise HTTPException(403, "Memory is disabled in settings.")

    @app.get("/v1/memory/history/recent", dependencies=control)
    async def recent_history(session_id: str, limit: int = Query(default=10, ge=1, le=20)):
        require_history_enabled()
        return await asyncio.to_thread(memory_store.history.recent, session_id, limit=limit,
                                       include_global=memory_config.values["personal"])

    @app.get("/v1/memory/history/search", dependencies=control)
    async def search_history(session_id: str, q: str = Query(min_length=1, max_length=500),
                             limit: int = Query(default=5, ge=1, le=20)):
        require_history_enabled()
        try:
            return await asyncio.to_thread(memory_store.history.search, session_id, q, limit=limit,
                                           include_global=memory_config.values["personal"])
        except NotFound:
            raise
        except ValueError as error:
            raise HTTPException(422, str(error)) from error

    @app.get("/v1/memory/history/{run_id}", dependencies=control)
    async def get_history(run_id: str, session_id: str, q: str = Query(default="", max_length=500)):
        require_history_enabled()
        try:
            return await asyncio.to_thread(memory_store.history.get, session_id, run_id, query=q,
                                           include_global=memory_config.values["personal"])
        except NotFound:
            raise
        except ValueError as error:
            raise HTTPException(422, str(error)) from error

    @app.get("/v1/memory/history/{run_id}/events/{seq}", dependencies=control)
    async def get_history_event(run_id: str, seq: int, session_id: str, offset: int = Query(default=0, ge=0)):
        require_history_enabled()
        try:
            return await asyncio.to_thread(memory_store.history.event, session_id, run_id, seq, offset=offset,
                                           include_global=memory_config.values["personal"])
        except NotFound:
            raise
        except ValueError as error:
            raise HTTPException(422, str(error)) from error

    @app.get("/v1/memory/history/{run_id}/fields/{field}", dependencies=control)
    async def get_history_field(run_id: str, field: Literal["task", "output"], session_id: str,
                                offset: int = Query(default=0, ge=0)):
        require_history_enabled()
        return await asyncio.to_thread(memory_store.history.field, session_id, run_id, field, offset=offset,
                                       include_global=memory_config.values["personal"])

    @app.get("/v1/memory/{memory_id}", dependencies=control)
    async def get_memory(memory_id: str, session_id: str):
        return memory_store.get(session_id, memory_id, include_global=memory_config.values["personal"])

    @app.get("/v1/memory/{memory_id}/source", dependencies=control)
    async def memory_source(memory_id: str, session_id: str):
        return memory_store.source(session_id, memory_id, include_global=memory_config.values["personal"])

    @app.delete("/v1/memory/{memory_id}", dependencies=control)
    def forget_memory(memory_id: str, session_id: str):
        return memory_store.forget(session_id, memory_id, include_global=memory_config.values["personal"])

    @app.get("/ui/capabilities", include_in_schema=False)
    async def read_capabilities(request: Request):
        require_local_model_access(request)
        return JSONResponse(capability_config.values, headers={"Cache-Control": "no-store"})

    @app.put("/ui/capabilities", include_in_schema=False)
    async def write_capabilities(request: Request, config: CapabilityRequest):
        require_local_model_access(request)
        capability_config.save(config.model_dump(by_alias=True))
        return JSONResponse(capability_config.values, headers={"Cache-Control": "no-store"})

    def power_status():
        return JSONResponse({"supported": keep_awake.supported, "enabled": keep_awake.enabled,
                             "active": keep_awake.active}, headers={"Cache-Control": "no-store"})

    @app.get("/ui/power", include_in_schema=False)
    async def read_power(request: Request):
        require_local_model_access(request)
        return power_status()

    @app.put("/ui/power", include_in_schema=False)
    async def write_power(request: Request, config: KeepAwakeRequest):
        require_local_model_access(request)
        if not keep_awake.supported:
            raise HTTPException(409, "当前服务不支持阻止系统睡眠。")
        try:
            keep_awake.save(config.enabled)
        except OSError:
            raise HTTPException(500, "无法应用后台运行设置。") from None
        return power_status()

    def validate_model(config: ModelRequest):
        model, base_url = config.model.strip(), config.base_url.strip().rstrip("/")
        try:
            url = httpx.URL(base_url)
            valid_url = (url.scheme in {"http", "https"} and url.host and not url.userinfo
                         and not url.query and not url.fragment and not any(c in base_url for c in "?#"))
        except (httpx.InvalidURL, ValueError):
            valid_url = False
        if not model or not valid_url:
            raise HTTPException(422, "Enter a model name and a valid HTTP(S) Base URL without credentials or query.")
        if config.api_key is not None and any(not 33 <= ord(c) <= 126 for c in config.api_key):
            raise HTTPException(422, "The API key must contain only printable ASCII characters without spaces.")
        return model, base_url

    def validate_provider(config: ProviderRequest):
        name = config.name.strip()
        if not name:
            raise HTTPException(422, "Enter a provider name.")
        model, base_url = validate_model(config)
        models = config.models if config.models is not None else [model]
        models = list(dict.fromkeys(item.strip() for item in models))
        if any(not item or len(item) > 256 or any(ord(c) < 32 for c in item) for item in models) or model not in models:
            raise HTTPException(422, "Models must be nonempty IDs and include the selected model.")
        return name, model, base_url, models

    def require_provider(provider_id: str):
        if model_config.provider(provider_id) is None:
            raise HTTPException(404, "Provider not found.")

    @app.get("/ui/model", include_in_schema=False)
    async def read_model(request: Request):
        require_local_model_access(request)
        return model_status()

    @app.put("/ui/model", include_in_schema=False)
    async def write_model(request: Request, config: ModelRequest):
        require_local_model_access(request)
        model, base_url = validate_model(config)
        model_config.save(model, base_url, config.api_key)
        return model_status()

    async def probe_provider(request: Request, config: ProviderProbeRequest, *, list_models: bool):
        require_local_model_access(request)
        model, base_url = validate_model(ModelRequest(model=config.model or "probe", base_url=config.base_url, api_key=config.api_key))
        previous = model_config.provider(config.provider_id) if config.provider_id else None
        key = config.api_key
        if key is None:
            key = previous["api_key"] if previous and previous["base_url"] == base_url else ""
        headers = {"Authorization": "Bearer " + key} if key else {}
        try:
            async with httpx.AsyncClient(timeout=20, follow_redirects=False) as client:
                if list_models:
                    response = await client.get(base_url + "/models", headers=headers)
                else:
                    if not config.model.strip():
                        raise HTTPException(422, "Enter a model ID to test.")
                    response = await client.post(base_url + "/chat/completions", headers=headers, json={
                        "model": model, "messages": [{"role": "user", "content": "Reply OK."}],
                        "max_tokens": 8, "stream": False,
                    })
                if not response.is_success:
                    raise HTTPException(502, f"Model service returned HTTP {response.status_code}.")
                body = response.json()
                if list_models:
                    data = body.get("data") if isinstance(body, dict) else None
                    if not isinstance(data, list):
                        raise ValueError("Invalid models response")
                    ids = list(dict.fromkeys(item["id"] for item in data if isinstance(item, dict)
                                             and isinstance(item.get("id"), str) and 0 < len(item["id"]) <= 256
                                             and not any(ord(c) < 32 for c in item["id"])))
                    return {"models": ids[:500]}
                if not isinstance(body, dict) or not isinstance(body.get("choices"), list) or not body["choices"]:
                    raise ValueError("Invalid completion response")
                return {"ok": True}
        except httpx.HTTPError as error:
            raise HTTPException(502, f"Model service connection failed ({type(error).__name__}).") from None
        except (ValueError, TypeError):
            raise HTTPException(502, "Model service returned an invalid response.") from None

    @app.post("/ui/providers/models", include_in_schema=False)
    async def discover_models(request: Request, config: ProviderProbeRequest):
        return await probe_provider(request, config, list_models=True)

    @app.post("/ui/providers/test", include_in_schema=False)
    async def test_provider(request: Request, config: ProviderProbeRequest):
        return await probe_provider(request, config, list_models=False)

    @app.get("/ui/providers", include_in_schema=False)
    async def read_providers(request: Request):
        require_local_model_access(request)
        return providers_status()

    @app.post("/ui/providers", status_code=201, include_in_schema=False)
    async def create_provider(request: Request, config: ProviderRequest):
        require_local_model_access(request)
        name, model, base_url, models = validate_provider(config)
        model_config.create(name, model, base_url, config.api_key, models)
        response = providers_status()
        response.status_code = 201
        return response

    @app.put("/ui/providers/{provider_id}", include_in_schema=False)
    async def update_provider(request: Request, provider_id: str, config: ProviderRequest):
        require_local_model_access(request)
        require_provider(provider_id)
        name, model, base_url, models = validate_provider(config)
        model_config.update(provider_id, name, model, base_url, config.api_key, models)
        return providers_status()

    @app.put("/ui/providers/{provider_id}/activate", include_in_schema=False)
    async def activate_provider(request: Request, provider_id: str, choice: ModelChoice | None = None):
        require_local_model_access(request)
        require_provider(provider_id)
        try:
            model_config.activate(provider_id, model=choice.model if choice else None)
        except ValueError as error:
            raise HTTPException(422, str(error)) from None
        accounts.use_api()
        return providers_status()

    @app.delete("/ui/providers/{provider_id}", include_in_schema=False)
    async def delete_provider(request: Request, provider_id: str):
        require_local_model_access(request)
        require_provider(provider_id)
        model_config.delete(provider_id)
        return providers_status()

    @app.get("/ui/{asset}", include_in_schema=False)
    async def web_asset(asset: str):
        if asset == "index.html" or asset not in web_assets:
            raise HTTPException(404, "Asset not found.")
        return Response(web_assets[asset], media_type=web_media_types[asset], headers={"Cache-Control": "no-cache"})

    @app.websocket("/v1/workers/ws")
    async def worker_socket(websocket: WebSocket):
        await workers.accept(websocket)

    @app.get("/v1/workers", dependencies=control)
    async def worker_list():
        return workers.list_workers()

    @app.post("/v1/uploads", status_code=201, dependencies=control)
    async def upload_file(request: Request, x_file_name: str = Header()):
        try:
            name = file_name(unquote(x_file_name, encoding="utf-8", errors="strict"))
            if name.lower().startswith(".upload-"):
                raise ValueError("This file name is reserved for uploads.")
        except ValueError as error:
            raise HTTPException(422, str(error)) from error
        if request.headers.get("content-type") != "application/octet-stream":
            raise HTTPException(415, "Send the raw file as application/octet-stream.")
        content = bytearray()
        async for chunk in request.stream():
            if len(content) + len(chunk) > MAX_FILE_BYTES:
                raise HTTPException(413, "Each file may be up to 20 MiB.")
            content.extend(chunk)
        return await asyncio.to_thread(store.add_upload, name, bytes(content))

    @app.post("/cli/runs", status_code=202, dependencies=protected, include_in_schema=False)
    async def cli_run(request: Request, body: RunRequest):
        # A container can publish its ordinary API to localhost without enabling personal accounts.
        local_model = None
        if accounts:
            require_local_cli(request)
            selected = accounts.status()["selected"]
            if selected:
                accounts.check_model(selected["id"], selected["model"])
                local_model = (selected["id"], selected["model"])
        return start(body.task, body.session_id, body.worker_id, body.approval_mode or "legacy",
                     body.upload_ids, worker_target=body.worker_target, route_by_tool=body.route_by_tool,
                     local_model=local_model)

    @app.post("/v1/runs", status_code=202, dependencies=control)
    async def start_run(request: RunRequest, http_request: Request):
        if is_local_ui(http_request) and accounts.status()["selected"]:
            raise HTTPException(409, "当前已选择 ChatGPT 套餐，请刷新页面后重试。")
        return start(request.task, request.session_id, request.worker_id, request.approval_mode or "legacy",
                     request.upload_ids, worker_target=request.worker_target, route_by_tool=request.route_by_tool)

    @app.get("/v1/schedules", dependencies=control)
    async def list_schedules():
        return schedules.list()

    @app.post("/v1/schedules", status_code=201, dependencies=control)
    async def create_schedule(request: ScheduleRequest):
        return schedules.create(request.model_dump(exclude_unset=True, by_alias=True))

    @app.post("/v1/schedules/preview", dependencies=control)
    async def preview_schedule(request: ScheduleRequest):
        return schedules.preview(request.model_dump(exclude_unset=True, by_alias=True))

    @app.get("/v1/schedules/{schedule_id}", dependencies=control)
    async def get_schedule(schedule_id: str):
        return schedules.get(schedule_id)

    @app.patch("/v1/schedules/{schedule_id}", dependencies=control)
    async def update_schedule(schedule_id: str, request: ScheduleRequest):
        fields = request.model_dump(exclude_unset=True, by_alias=True)
        if "session_id" in fields or "paused" in fields:
            raise ScheduleError("Use pause or resume to change schedule status. The session cannot be changed.")
        return schedules.update(schedule_id, fields)

    @app.get("/v1/schedules/{schedule_id}/history", dependencies=control)
    async def schedule_history(schedule_id: str, limit: int = Query(default=50, ge=1, le=200)):
        return schedules.history(schedule_id, limit=limit)

    @app.post("/v1/schedules/{schedule_id}/run", status_code=202, dependencies=control)
    async def run_schedule(schedule_id: str):
        return schedules.trigger(schedule_id, manual=True)

    @app.post("/v1/schedules/{schedule_id}/pause", dependencies=control)
    async def pause_schedule(schedule_id: str):
        return schedules.change_status(schedule_id, "pause")

    @app.post("/v1/schedules/{schedule_id}/resume", dependencies=control)
    async def resume_schedule(schedule_id: str):
        return schedules.change_status(schedule_id, "resume")

    @app.delete("/v1/schedules/{schedule_id}", dependencies=control)
    async def delete_schedule(schedule_id: str):
        return schedules.change_status(schedule_id, "delete")

    @app.get("/v1/tasks", dependencies=control)
    async def list_background_tasks(
        session_id: str | None = None,
        status: Literal["running", "completed", "failed", "killed"] | None = None,
        limit: int = Query(default=100, ge=1, le=500),
    ):
        return task_service.list(session_id=session_id, status=status, limit=limit)

    @app.get("/v1/tasks/{task_id}", dependencies=control)
    async def get_background_task(task_id: str):
        return task_service.get(task_id)

    @app.get("/v1/tasks/{task_id}/logs", dependencies=control)
    async def get_background_task_logs(task_id: str, tail: int = Query(default=200, ge=1, le=2000)):
        return await task_service.logs(task_id, tail=tail)

    @app.post("/v1/tasks/{task_id}/kill", dependencies=control)
    async def kill_background_task(task_id: str):
        return await task_service.kill(task_id)

    @app.get("/v1/runs", dependencies=control)
    async def list_runs():
        return store.recent()

    @app.get("/v1/sessions", dependencies=control)
    async def list_sessions(channel: SessionChannel | None = None):
        return store.recent_sessions(channel)

    @app.get("/v1/sessions/{session_id}/runs", dependencies=control)
    async def list_session_runs(session_id: str):
        return store.session_runs(session_id)

    @app.get("/v1/runs/{run_id}", dependencies=control)
    async def get_run(run_id: str):
        return store.get(run_id, include_files=True)

    @app.get("/v1/runs/{run_id}/browser/stream", dependencies=control)
    async def browser_stream(run_id: str):
        store.get(run_id)

        async def events():
            loop = asyncio.get_running_loop()
            while (run := store.get(run_id))["status"] not in TERMINAL_STATUSES:
                if run["worker_id"]:
                    try:
                        async with workers.watch_browser(run["worker_id"], run_id) as frames:
                            check_status_at = loop.time()
                            while True:
                                if loop.time() >= check_status_at:
                                    if store.get(run_id)["status"] in TERMINAL_STATUSES:
                                        yield b"event: end\ndata: done\n\n"
                                        return
                                    check_status_at = loop.time() + 0.5
                                try:
                                    frame = await asyncio.wait_for(frames.get(), 1)
                                except TimeoutError:
                                    yield b": keepalive\n\n"
                                    continue
                                if frame is None:
                                    break
                                yield f"data: {frame}\n\n".encode("ascii")
                    except WorkerUnavailable:
                        pass
                yield b": waiting for browser\n\n"
                await asyncio.sleep(0.5)
            yield b"event: end\ndata: done\n\n"

        return StreamingResponse(events(), media_type="text/event-stream", headers={
            "Cache-Control": "no-store", "X-Accel-Buffering": "no",
        })

    @app.get("/v1/runs/{run_id}/browser", dependencies=control)
    async def browser_view(run_id: str):
        run = store.get(run_id)
        headers = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}
        path = store.browser_frame_path(run_id)
        if path.is_file():
            return FileResponse(path, media_type="image/jpeg", headers={**headers, "X-Browser-Frame": "final"})
        if frame := await agent.browser_frame(run):
            return Response(frame, media_type="image/jpeg", headers={**headers, "X-Browser-Frame": "live"})
        return Response(status_code=204, headers=headers)

    @app.get("/v1/runs/{run_id}/skill-review", dependencies=control)
    async def get_skill_review(run_id: str):
        store.get(run_id)
        with store.connect() as db:
            row = db.execute("SELECT status, result FROM skill_review_jobs WHERE run_id=?", (run_id,)).fetchone()
        if row is None:
            return {"status": "not_scheduled"}
        if row["status"] == "done" and row["result"]:
            return json.loads(row["result"])
        return {"status": row["status"]}

    @app.get("/v1/runs/{run_id}/files", dependencies=control)
    async def run_files(run_id: str):
        return store.files(run_id)

    @app.get("/v1/runs/{run_id}/files/{file_id}", dependencies=control)
    async def download_file(run_id: str, file_id: str):
        file, path = store.run_file(run_id, file_id)
        return FileResponse(path, filename=file["name"], media_type="application/octet-stream", headers={
            "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'none'; sandbox",
        })

    @app.get("/v1/runs/{run_id}/events", dependencies=control)
    async def get_events(run_id: str, after: int = 0):
        return store.events(run_id, after=after)

    @app.get("/v1/runs/{run_id}/artifacts/{name}", dependencies=control)
    async def artifact(run_id: str, name: str):
        store.get(run_id)
        path = store.image_path(run_id, name)
        if not path.is_file():
            raise NotFound("Artifact not found.")
        return FileResponse(path, headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})

    async def authorize_continuation(run_id: str, request: Request):
        if (store.get(run_id)["model_provider_id"] or "").startswith("siwc-"):
            if request.headers.get("x-harness-cli") == "1":
                require_local_cli(request)  # The control dependency has already verified the bearer token.
            else:
                require_local_model_access(request)

    continuation = [*control, Depends(authorize_continuation)]

    @app.post("/v1/runs/{run_id}/approve", status_code=202, dependencies=continuation)
    async def decide(run_id: str, request: ApprovalRequest):
        return decide_approval(run_id, request)

    @app.patch("/v1/runs/{run_id}/approval-mode", dependencies=continuation)
    async def change_approval_mode(run_id: str, request: ApprovalModeRequest):
        run, requeued = store.update_approval_mode(run_id, request.approval_mode)
        if requeued:
            agent.schedule(run_id)
        return run

    @app.post("/v1/runs/{run_id}/resume", status_code=202, dependencies=continuation)
    async def resume_run(run_id: str):
        store.get(run_id)
        store.transition(run_id, {"paused"}, "queued")
        agent.schedule(run_id)
        return store.get(run_id)

    @app.post("/v1/runs/{run_id}/cancel", dependencies=control)
    async def cancel_run(run_id: str):
        return await cancel_task(run_id)

    @app.post("/v1/runs/{run_id}/compact", status_code=202, dependencies=continuation)
    async def compact_run(run_id: str):
        run = store.get(run_id)
        if run["status"] not in {"queued", "running", "paused", "awaiting_approval"}:
            raise Conflict("Only an active or paused run can schedule context compaction.")
        store.event(run_id, "compaction_requested", {"source": "api"})
        return run

    @app.post("/v1/chat/completions", dependencies=protected)
    async def chat(request: ChatRequest):
        if request.stream:
            raise HTTPException(400, "Streaming is unavailable. Use /v1/runs to poll events.")
        model = model_config.values["model"]
        if request.model and model and request.model != model:
            raise HTTPException(404, "Model does not match the configured model.")
        if request.messages[-1].role != "user":
            raise HTTPException(422, "The final message must have the user role.")
        if len(request.messages) == 1:
            task = request.messages[0].content
        else:
            task = "\n\n".join(f"{message.role}: {message.content}" for message in request.messages)
        run = start(task, request.session_id, request.worker_id, memory_input=request.messages[-1].content)
        deadline = asyncio.get_running_loop().time() + 60
        while run["status"] in {"queued", "running"} and asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(0.15)
            run = store.get(run["id"])
        if run["status"] != "completed":
            raise HTTPException(409, {"run_id": run["id"], "status": run["status"], "error": run["error"]})
        return {
            "id": f"chatcmpl-{run['id']}", "object": "chat.completion",
            "created": int(datetime.fromisoformat(run["created_at"]).timestamp()),
            "model": model or request.model or "mini-harness",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": run["output"]},
                         "finish_reason": "stop"}],
            "session_id": run["session_id"], "run_id": run["id"],
        }

    return app
