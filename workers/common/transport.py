"""Connect an execution backend to a Harness server over an outbound WebSocket."""

import asyncio
import base64
import inspect
import ipaddress
import logging
import os
import secrets
from contextlib import aclosing, suppress
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed, WebSocketException

from harness.execution.protocol import (
    ARTIFACT_CHUNK_BYTES,
    HANDSHAKE_TIMEOUT,
    IMAGE_TYPES,
    MAX_BASH_TIMEOUT,
    MAX_BROWSER_VIEWERS,
    MAX_CALLS_PER_RUN,
    MAX_IMAGE_BYTES,
    MAX_JSON_BYTES,
    MAX_STREAM_FRAME_CHARS,
    VERSION,
    ExecutionBackend,
    authentication_proof,
    decode,
    encode,
    is_identifier,
    is_nonce,
    validate_artifact_response,
    verify_proof,
)
from harness.skills.profiles import skill_profiles

_LOG = logging.getLogger(__name__)
_MAX_PENDING_REQUESTS = 8


def _validate_url(url: str, allow_insecure: bool) -> None:
    parts = urlsplit(url)
    if (
        parts.scheme not in {"ws", "wss"} or not parts.hostname
        or parts.username is not None or parts.password is not None or parts.fragment
    ):
        raise ValueError("Expected a ws:// or wss:// worker endpoint without user information")
    if parts.scheme == "wss" or allow_insecure:
        return
    if parts.hostname == "localhost":
        return
    try:
        if ipaddress.ip_address(parts.hostname).is_loopback:
            return
    except ValueError:
        pass
    raise ValueError("A non-loopback worker endpoint requires wss://")


class _Runtime:
    def __init__(self, backend: ExecutionBackend):
        self.backend = backend
        self.lock = asyncio.Lock()
        self.active_run: dict[str, str] | None = None
        self.call_ids: set[str] = set()
        self.pending: set[asyncio.Task[None]] = set()
        self.operations: dict[asyncio.Task, str] = {}

    async def _run_metadata(self) -> dict:
        configured = os.getenv("MINI_WORKER_SKILLS_DIR")
        if not configured:
            return {}
        capabilities = self.backend.capabilities()
        if not capabilities.get("bash"):
            return {}
        directory = Path(configured).expanduser().resolve()
        profiles = await asyncio.to_thread(skill_profiles, directory, capabilities["environment"])
        directory_path = directory.as_posix()
        if translate := getattr(self.backend, "bash_path", None):
            try:
                directory_path = await translate(directory)
            except (OSError, RuntimeError):
                _LOG.warning("Could not resolve the configured file directory for Bash")
                return {}
        if directory_path != directory.as_posix():
            for profile in profiles:
                profile["path"] = f"{directory_path.rstrip('/')}/{profile['name']}/SKILL.md"
        return {"skill_profiles": profiles, "skill_directory": directory_path}

    async def execute(
        self, call_id: str, method: str, params: dict[str, Any]
    ) -> dict[str, Any]:
        if method == "worker.metadata":
            return await self._run_metadata()
        if method in {"task.status", "task.logs", "task.kill"}:
            task_id = params.get("task_id")
            if not is_identifier(task_id):
                raise ValueError("Invalid task ID")
            handler = getattr(self.backend, method.replace(".", "_"), None)
            if handler is None:
                raise ValueError(f"Unsupported task operation: {method}")
            if method == "task.status":
                return await handler(task_id, pid=params.get("pid"), log_path=params.get("log_path"),
                                     tail_lines=int(params.get("tail_lines", 100)))
            if method == "task.logs":
                return await handler(task_id, log_path=params.get("log_path"),
                                     tail_lines=int(params.get("tail_lines", 200)))
            return await handler(task_id, pid=params.get("pid"))
        run_id = params.get("run_id")
        if not is_identifier(run_id):
            raise ValueError("Invalid run ID")
        if method == "browser.frame":
            frame = getattr(self.backend, "browser_frame", None)
            if frame is None or self.active_run is None or self.active_run["run_id"] != run_id:
                return {}
            return await frame(run_id)
        if method == "run.close" and self.active_run and self.active_run["run_id"] == run_id:
            # Interrupt the backend call before waiting on the lock held by that call.
            for operation, owner in self.operations.items():
                if owner == run_id:
                    operation.cancel()
        async with self.lock:
            if method in {"run.open", "run.resume"}:
                workspace_id = params.get("workspace_id")
                if not is_identifier(workspace_id):
                    raise ValueError("Invalid workspace ID")
                requested_run = {"run_id": run_id, "workspace_id": workspace_id}
                if self.active_run == requested_run:
                    return await self._run_metadata()
                if method == "run.resume":
                    raise ValueError("The original workspace is unavailable. Start a new run.")
                if self.active_run is not None:
                    raise ValueError("Worker already has an active run")
                if params.get("workspace_must_exist") is True:
                    await self.backend.open_run(run_id, workspace_id, must_exist=True)
                else:
                    await self.backend.open_run(run_id, workspace_id)
                self.active_run = requested_run
                self.call_ids.clear()
                return await self._run_metadata()
            if method == "run.close" and self.active_run is None:
                return {}
            if self.active_run is None or self.active_run["run_id"] != run_id:
                raise ValueError("Run is not active on this worker")
            if method == "run.metadata":
                return await self._run_metadata()
            if method == "run.close":
                await self.backend.close_run(run_id)
                self.active_run = None
                self.call_ids.clear()
                return {}
            if method == "artifacts.stage":
                stage = getattr(self.backend, "stage_artifact", None)
                path, encoded = params.get("path"), params.get("data")
                if (
                    stage is None or not isinstance(path, str) or len(path) > 1024
                    or not isinstance(encoded, str) or len(encoded) > 4 * ((ARTIFACT_CHUNK_BYTES + 2) // 3)
                ):
                    raise ValueError("Worker artifact workspace or upload chunk is invalid")
                data = base64.b64decode(encoded, validate=True)
                await stage(run_id, path, params.get("offset"), params.get("total"), data)
                return {}
            if call_id in self.call_ids:
                raise ValueError("Call ID already handled. Check the run trace for its outcome.")
            if len(self.call_ids) >= MAX_CALLS_PER_RUN:
                raise ValueError("Run exceeded the worker call limit")
            if method == "task.start":
                task_id = params.get("task_id")
                command = params.get("command")
                wait_seconds = float(params.get("wait_seconds", 0))
                daemon = bool(params.get("daemon", False))
                if not is_identifier(task_id) or not isinstance(command, str) or not command.strip():
                    raise ValueError("Invalid task start parameters")
                start_task = getattr(self.backend, "start_task", None)
                if start_task is None:
                    raise ValueError("Background tasks are unsupported on this worker")
                self.call_ids.add(call_id)
                return await start_task(
                    run_id, task_id, command,
                    wait_seconds=max(0.0, min(wait_seconds, MAX_BASH_TIMEOUT)),
                    daemon=daemon, log_path=params.get("log_path"),
                )
            if method == "bash.execute":
                command = params.get("command")
                timeout = params.get("timeout")
                if not isinstance(command, str) or not command.strip():
                    raise ValueError("Bash requires a command")
                if type(timeout) is not int or not 1 <= timeout <= MAX_BASH_TIMEOUT:
                    raise ValueError(f"Bash timeout must be between 1 and {MAX_BASH_TIMEOUT} seconds")
                cli_capabilities = params.get("cli_capabilities")
                if cli_capabilities is not None and (
                    not isinstance(cli_capabilities, dict)
                    or set(cli_capabilities) != {"view", "register", "computer_use"}
                    or any(type(value) is not bool for value in cli_capabilities.values())
                ):
                    raise ValueError("Invalid CLI capability settings")
                self.call_ids.add(call_id)
                if cli_capabilities is None:
                    return await self.backend.bash(run_id, command, timeout)
                return await self.backend.bash(run_id, command, timeout, cli_capabilities=cli_capabilities)
            if method in {"computer.execute", "computer.cli"}:
                action = params.get("action")
                if not isinstance(action, dict):
                    raise ValueError("Computer action must be an object")
                if method == "computer.cli":
                    execute = getattr(self.backend, "computer_cli", None)
                    observe, output = params.get("observe"), params.get("output")
                    if execute is None or type(observe) is not bool or (
                        output is not None and (not isinstance(output, str) or len(output) > 512)
                    ):
                        raise ValueError("Invalid computer CLI options")
                    self.call_ids.add(call_id)
                    return await execute(run_id, action, observe=observe, output=output)
                self.call_ids.add(call_id)
                return await self.backend.computer(run_id, action)
            raise ValueError("Unknown worker method")

    async def respond(
        self,
        websocket: ClientConnection,
        send_lock: asyncio.Lock,
        call_id: str,
        method: str,
        params: dict[str, Any],
    ) -> None:
        image = None
        payloads = []
        try:
            if method in {"bash.execute", "computer.execute", "computer.cli"}:
                operation = asyncio.create_task(self.execute(call_id, method, params))
                self.operations[operation] = params.get("run_id")
                try:
                    result = dict(await operation)
                except asyncio.CancelledError:
                    if asyncio.current_task().cancelling():
                        raise
                    raise ValueError("Run was cancelled") from None
                finally:
                    self.operations.pop(operation, None)
            else:
                result = dict(await self.execute(call_id, method, params))
            image = result.pop("image", None)
            if image is not None:
                if (
                    not isinstance(image, bytes) or not 0 < len(image) <= MAX_IMAGE_BYTES
                    or result.get("mime_type") not in IMAGE_TYPES
                ):
                    raise ValueError("Worker screenshot exceeds the limit or has an unsupported format")
                result["image_bytes"] = len(image)
            if "content" in result:
                blocks = []
                for original in result["content"]:
                    block = dict(original)
                    if block.get("type") != "text":
                        data = block.pop("data", None)
                        if not isinstance(data, bytes):
                            raise ValueError("Worker artifact is missing file data")
                        block["data_bytes"] = len(data)
                        payloads.append(data)
                    blocks.append(block)
                validate_artifact_response(blocks)
                result["content"] = blocks
            response = encode({"id": call_id, "result": result})
        except Exception as exc:
            image = None
            payloads.clear()
            response = encode({"id": call_id, "error": str(exc)[:1000] or type(exc).__name__})
        async with send_lock:
            with suppress(ConnectionClosed):
                await websocket.send(response)
                if image is not None:
                    await websocket.send(image)
                for data in payloads:
                    for offset in range(0, len(data), ARTIFACT_CHUNK_BYTES):
                        await websocket.send(data[offset:offset + ARTIFACT_CHUNK_BYTES])

    async def close(self) -> None:
        tasks = tuple(self.pending)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        close_backend = getattr(self.backend, "close", None)
        if close_backend is not None:
            result = close_backend()
            if inspect.isawaitable(result):
                await result
        elif self.active_run is not None:
            await self.backend.close_run(self.active_run["run_id"])


async def _authenticate(
    websocket: ClientConnection, runtime: _Runtime, worker_id: str, secret: str
) -> float:
    challenge = decode(await websocket.recv())
    server_nonce = challenge.get("server_nonce")
    interval = challenge.get("heartbeat_interval")
    if (
        challenge.get("event") != "challenge" or challenge.get("version") != VERSION
        or not is_nonce(server_nonce)
        or type(interval) not in (int, float) or not 0.25 <= interval <= 60
    ):
        raise ValueError("Invalid Harness server challenge")
    capabilities = runtime.backend.capabilities()
    if inspect.isawaitable(capabilities):
        capabilities = await capabilities
    identity = {
        "server_nonce": server_nonce,
        "client_nonce": secrets.token_hex(32),
        "worker_id": worker_id,
        "capabilities": capabilities,
        "active_run": runtime.active_run,
        "heartbeat_interval": interval,
    }
    await websocket.send(encode({
        "event": "hello",
        "version": VERSION,
        "client_nonce": identity["client_nonce"],
        "worker_id": worker_id,
        "capabilities": capabilities,
        "active_run": identity["active_run"],
        "proof": authentication_proof(secret, identity, "worker"),
    }))
    ready = decode(await websocket.recv())
    if ready.get("event") != "ready" or not verify_proof(
        secret, identity, "server", ready.get("proof")
    ):
        raise ValueError("Harness server authentication failed")
    return interval


async def _heartbeat(
    websocket: ClientConnection, send_lock: asyncio.Lock, interval: float
) -> None:
    message = encode({"event": "heartbeat"})
    with suppress(ConnectionClosed):
        while True:
            await asyncio.sleep(interval)
            async with send_lock:
                await websocket.send(message)


async def _client_session(
    websocket: ClientConnection, runtime: _Runtime, interval: float
) -> None:
    send_lock = asyncio.Lock()
    heartbeat = asyncio.create_task(_heartbeat(websocket, send_lock, interval))
    streams: dict[str, asyncio.Task] = {}

    async def stream_browser(stream_id: str, run_id: str):
        async def send(event, **fields):
            async with send_lock:
                await websocket.send(encode({"event": event, "stream_id": stream_id, **fields}))

        try:
            frames = getattr(runtime.backend, "browser_frames", None)
            if frames and runtime.active_run and runtime.active_run["run_id"] == run_id:
                async with aclosing(frames(run_id)) as source:
                    async for data in source:
                        if len(data) <= MAX_STREAM_FRAME_CHARS:
                            await send("browser.frame", data=data)
                            await asyncio.sleep(0.08)
        except ConnectionClosed:
            return
        except Exception:
            _LOG.warning("Unable to stream the browser preview", exc_info=True)
        with suppress(ConnectionClosed):
            await send("browser.end")

    try:
        async for frame in websocket:
            request = decode(frame)
            event = request.get("event")
            if event in ("browser.subscribe", "browser.unsubscribe"):
                stream_id, run_id = request.get("stream_id"), request.get("run_id")
                if not is_identifier(stream_id) or not is_identifier(run_id):
                    raise ValueError("Invalid browser stream request")
                if event == "browser.unsubscribe":
                    if stream_id in streams:
                        streams[stream_id].cancel()
                elif stream_id not in streams and len(streams) < MAX_BROWSER_VIEWERS:
                    task = asyncio.create_task(stream_browser(stream_id, run_id))
                    streams[stream_id] = task
                    task.add_done_callback(lambda _, key=stream_id: streams.pop(key, None))
                continue
            call_id = request.get("id")
            method = request.get("method")
            params = request.get("params")
            if not is_identifier(call_id) or not isinstance(method, str) or not isinstance(params, dict):
                raise ValueError("Invalid call from Harness server")
            if len(runtime.pending) >= _MAX_PENDING_REQUESTS:
                async with send_lock:
                    await websocket.send(encode({"id": call_id, "error": "Worker is busy"}))
                continue
            task = asyncio.create_task(runtime.respond(websocket, send_lock, call_id, method, params))
            runtime.pending.add(task)
            task.add_done_callback(runtime.pending.discard)
    finally:
        tasks = (heartbeat, *streams.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def serve_worker(
    backend: ExecutionBackend,
    *,
    url: str,
    worker_id: str,
    secret: str,
    reconnect: bool = True,
    allow_insecure: bool = False,
) -> None:
    """Serve a worker and keep its current run available across transient disconnects."""
    _validate_url(url, allow_insecure)
    if not is_identifier(worker_id) or not isinstance(secret, str) or not secret:
        raise ValueError("A valid worker ID and nonempty worker secret are required")
    runtime = _Runtime(backend)
    delay = 1.0
    try:
        while True:
            try:
                async with connect(
                    url, open_timeout=HANDSHAKE_TIMEOUT, close_timeout=3, max_size=MAX_JSON_BYTES
                ) as websocket:
                    async with asyncio.timeout(HANDSHAKE_TIMEOUT):
                        interval = await _authenticate(websocket, runtime, worker_id, secret)
                    delay = 1.0
                    _LOG.info("Worker %s connected", worker_id)
                    await _client_session(websocket, runtime, interval)
            except (OSError, TimeoutError, ValueError, WebSocketException) as exc:
                if not reconnect:
                    raise
                _LOG.warning("Worker %s lost its connection (%s); retrying", worker_id, type(exc).__name__)
            if not reconnect:
                return
            await asyncio.sleep(delay)
            delay = min(delay * 2, 15.0)
    finally:
        await runtime.close()
