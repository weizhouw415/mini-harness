"""Authenticate outbound workers and route requests to their reserved workspaces."""

import asyncio
import base64
import re
import secrets
from collections.abc import Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any, Literal

from anyio import move_on_after
from starlette.websockets import WebSocket, WebSocketDisconnect

from .protocol import (
    ARTIFACT_CHUNK_BYTES,
    HANDSHAKE_TIMEOUT,
    IMAGE_TYPES,
    MAX_IMAGE_BYTES,
    MAX_ARTIFACT_FILE_BYTES,
    MAX_BROWSER_VIEWERS,
    MAX_STREAM_FRAME_CHARS,
    VERSION,
    authentication_proof,
    decode,
    encode,
    is_identifier,
    is_nonce,
    validate_artifact_response,
    verify_proof,
)


WorkerTarget = Literal["auto", "browser", "desktop"]


def desktop_workspace_id(workspace_id: str) -> str:
    return f"{workspace_id}-desktop"


class WorkerUnavailable(RuntimeError):
    """No matching worker can take this run."""


class WorkerDisconnected(WorkerUnavailable):
    """The worker was lost and the outcome of its current operation may be unknown."""

    def __init__(self, worker_id: str, message: str | None = None):
        self.worker_id = worker_id
        super().__init__(message or f"Worker {worker_id} disconnected")


class WorkerCallError(RuntimeError):
    """The worker rejected a call or reported a backend error."""


@dataclass
class WorkerConnection:
    worker_id: str
    capabilities: dict[str, Any]
    websocket: WebSocket
    pending: dict[str, asyncio.Future[dict[str, Any]]] = field(default_factory=dict)
    send_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    browser_streams: dict[str, asyncio.Queue[str | None]] = field(default_factory=dict)

    skill_profiles: list[dict[str, str]] = field(default_factory=list)
    skill_directory: str = ""

    async def request(
        self, call_id: str, method: str, params: dict[str, Any], timeout: float
    ) -> dict[str, Any]:
        if not is_identifier(call_id) or call_id in self.pending:
            raise WorkerCallError("Invalid or already pending worker call ID")
        try:
            message = encode({"id": call_id, "method": method, "params": params})
        except (TypeError, ValueError) as exc:
            raise WorkerCallError("Worker call arguments are invalid or too large") from exc
        future = asyncio.get_running_loop().create_future()
        self.pending[call_id] = future
        try:
            async with asyncio.timeout(timeout):
                async with self.send_lock:
                    await self.websocket.send_text(message)
                return await future
        except TimeoutError as exc:
            raise WorkerDisconnected(
                self.worker_id, f"Worker {self.worker_id} did not confirm {method}"
            ) from exc
        except (WebSocketDisconnect, OSError, RuntimeError) as exc:
            if isinstance(exc, (WorkerDisconnected, WorkerCallError)):
                raise
            raise WorkerDisconnected(self.worker_id) from exc
        finally:
            self.pending.pop(call_id, None)
            if future.done() and not future.cancelled():
                future.exception()
            else:
                future.cancel()

    def disconnect(self) -> None:
        for future in self.pending.values():
            if not future.done():
                future.set_exception(WorkerDisconnected(self.worker_id))
        for stream_id in self.browser_streams:
            self.browser_event({"stream_id": stream_id, "event": "browser.end"})

    def browser_event(self, message: dict[str, Any]) -> None:
        stream_id = message.get("stream_id")
        if not is_identifier(stream_id):
            raise ValueError("Invalid browser stream ID")
        queue = self.browser_streams.get(stream_id)
        if queue is None:
            return
        data = message.get("data") if message["event"] == "browser.frame" else None
        if message["event"] == "browser.frame" and (
            not isinstance(data, str) or len(data) > MAX_STREAM_FRAME_CHARS or not re.fullmatch(r"[A-Za-z0-9+/=]+", data)
        ):
            raise ValueError("Invalid browser stream frame")
        if queue.full():
            queue.get_nowait()
        queue.put_nowait(data)


@dataclass
class _Reservation:
    run_id: str
    workspace_id: str
    releasing: bool = False
    closing: bool = False


async def _receive(websocket: WebSocket) -> str | bytes:
    frame = await websocket.receive()
    if frame["type"] == "websocket.disconnect":
        raise WebSocketDisconnect(frame.get("code", 1000))
    if frame.get("text") is not None:
        return frame["text"]
    if frame.get("bytes") is not None:
        return frame["bytes"]
    raise ValueError("Invalid WebSocket frame")


class WorkerManager:
    def __init__(
        self,
        secret: str | Mapping[str, str],
        *,
        heartbeat_timeout: float = 30,
        retain_run: Callable[[str, str, str], bool] | None = None,
        workspace_worker: Callable[[str], str | None] | None = None,
        bind_workspace_worker: Callable[[str, str], None] | None = None,
    ):
        if heartbeat_timeout < 1:
            raise ValueError("Worker heartbeat timeout must be at least one second")
        if isinstance(secret, str):
            if not secret:
                raise ValueError("A worker secret is required")
        elif any(
            not is_identifier(key) or not isinstance(value, str) or not value
            for key, value in secret.items()
        ):
            raise ValueError("Worker credentials must use valid IDs and nonempty secrets")
        self._secret = secret if isinstance(secret, str) else dict(secret)
        self._heartbeat_timeout = heartbeat_timeout
        self._retain_run = retain_run
        self._workspace_worker = workspace_worker
        self._bind_workspace_worker = bind_workspace_worker
        self._connecting: set[str] = set()
        self._workers: dict[str, WorkerConnection] = {}
        self._known_workers: dict[str, dict[str, Any]] = {}
        self._reservations: dict[str, _Reservation] = {}

    def list_workers(self) -> list[dict[str, Any]]:
        workers = []
        for worker_id, capabilities in sorted(self._known_workers.items()):
            reservation = self._reservations.get(worker_id)
            workers.append({
                "worker_id": worker_id,
                "connected": worker_id in self._workers,
                "environment": capabilities.get("environment"),
                "capabilities": capabilities,
                "run_id": reservation.run_id if reservation else None,
                "releasing": reservation.releasing if reservation else False,
            })
        return workers

    async def accept(self, websocket: WebSocket) -> None:
        worker: WorkerConnection | None = None
        cleanup: asyncio.Task[None] | None = None
        close_code = 1000
        await websocket.accept()
        try:
            async with asyncio.timeout(HANDSHAKE_TIMEOUT):
                worker = await self._authenticate(websocket)
            reservation = self._reservations.get(worker.worker_id)
            if reservation and reservation.releasing:
                cleanup = asyncio.create_task(self.release(worker.worker_id, reservation.run_id))
            while True:
                async with asyncio.timeout(self._heartbeat_timeout):
                    message = decode(await _receive(websocket))
                    if message == {"event": "heartbeat"}:
                        continue
                    if message.get("event") in ("browser.frame", "browser.end"):
                        worker.browser_event(message)
                        continue
                    await self._receive_result(worker, message)
        except WebSocketDisconnect:
            pass
        except (TimeoutError, ValueError, TypeError, OSError, RuntimeError):
            close_code = 1008
        finally:
            if worker:
                if self._workers.get(worker.worker_id) is worker:
                    self._workers.pop(worker.worker_id)
                worker.disconnect()
            if cleanup is not None:
                await asyncio.gather(cleanup, return_exceptions=True)
            try:
                await websocket.close(code=close_code)
            except (RuntimeError, OSError):
                pass

    async def _authenticate(self, websocket: WebSocket) -> WorkerConnection:
        server_nonce = secrets.token_hex(32)
        heartbeat_interval = min(5.0, self._heartbeat_timeout / 3)
        await websocket.send_text(encode({
            "event": "challenge",
            "version": VERSION,
            "server_nonce": server_nonce,
            "heartbeat_interval": heartbeat_interval,
        }))
        hello = decode(await _receive(websocket))
        worker_id = hello.get("worker_id")
        capabilities = hello.get("capabilities")
        active_run = hello.get("active_run")
        if (
            hello.get("event") != "hello"
            or hello.get("version") != VERSION
            or not is_identifier(worker_id)
            or not is_nonce(hello.get("client_nonce"))
            or not isinstance(capabilities, dict)
            or not isinstance(capabilities.get("environment"), str)
            or (
                active_run is not None
                and (
                    not isinstance(active_run, dict)
                    or not is_identifier(active_run.get("run_id"))
                    or not is_identifier(active_run.get("workspace_id"))
                )
            )
        ):
            raise ValueError("Invalid worker hello")
        secret = self._secret if isinstance(self._secret, str) else self._secret.get(worker_id)
        identity = {
            "server_nonce": server_nonce,
            "client_nonce": hello["client_nonce"],
            "worker_id": worker_id,
            "capabilities": capabilities,
            "active_run": active_run,
            "heartbeat_interval": heartbeat_interval,
        }
        if not secret or not verify_proof(secret, identity, "worker", hello.get("proof")):
            raise ValueError("Invalid worker proof")
        if worker_id in self._workers or worker_id in self._connecting:
            raise ValueError("Worker ID is already connected")
        reservation = self._reservations.get(worker_id)
        if active_run is not None and reservation is not None and (
            active_run["run_id"] != reservation.run_id
            or active_run["workspace_id"] != reservation.workspace_id
        ):
            raise ValueError("Worker reports a conflicting active run")
        if active_run is not None and self._workspace_reserved(
            active_run["run_id"], active_run["workspace_id"], except_worker=worker_id,
        ):
            raise ValueError("Worker reports a workspace reserved on another worker")
        if active_run is not None:
            if reservation is None:
                reservation = _Reservation(active_run["run_id"], active_run["workspace_id"])
            if self._retain_run is not None and not self._retain_run(
                worker_id, reservation.run_id, reservation.workspace_id
            ):
                reservation.releasing = True
            self._reservations[worker_id] = reservation
        worker = WorkerConnection(worker_id, capabilities, websocket)
        self._connecting.add(worker_id)
        try:
            await websocket.send_text(encode({
                "event": "ready",
                "proof": authentication_proof(secret, identity, "server"),
            }))
        finally:
            self._connecting.remove(worker_id)
        self._workers[worker_id] = worker
        self._known_workers[worker_id] = capabilities
        return worker

    async def _receive_result(
        self, worker: WorkerConnection, message: dict[str, Any]
    ) -> None:
        call_id = message.get("id")
        if not is_identifier(call_id):
            raise ValueError("Invalid worker response ID")
        error = message.get("error")
        result = message.get("result")
        if isinstance(error, str) and result is None:
            response: dict[str, Any] | Exception = WorkerCallError(error)
        elif isinstance(result, dict) and error is None and "image" not in result:
            response = result
            if "content" in result:
                validate_artifact_response(result["content"])
            if "image_bytes" in result:
                size = result.pop("image_bytes")
                if (
                    type(size) is not int
                    or not 0 < size <= MAX_IMAGE_BYTES
                    or result.get("mime_type") not in IMAGE_TYPES
                ):
                    raise ValueError("Invalid worker image metadata")
                binary = await _receive(worker.websocket)
                if not isinstance(binary, bytes) or len(binary) != size:
                    raise ValueError("Invalid worker image frame")
                result["image"] = binary
            for block in result.get("content", []):
                if "data_bytes" not in block:
                    continue
                size = block.pop("data_bytes")
                data = bytearray()
                while len(data) < size:
                    binary = await _receive(worker.websocket)
                    if not isinstance(binary, bytes) or len(binary) != min(ARTIFACT_CHUNK_BYTES, size - len(data)):
                        raise ValueError("Invalid worker artifact frame")
                    data.extend(binary)
                block["data"] = bytes(data)
        else:
            raise ValueError("Invalid worker response")
        future = worker.pending.get(call_id)
        if future is not None and not future.done():
            if isinstance(response, Exception):
                future.set_exception(response)
            else:
                future.set_result(response)

    async def acquire(
        self,
        worker_id: str | None,
        run_id: str,
        workspace_id: str,
        *,
        on_reserved: Callable[[WorkerConnection], None] | None = None,
    ) -> WorkerConnection:
        self._validate_run(run_id, workspace_id)
        if self._workspace_reserved(run_id, workspace_id):
            raise WorkerUnavailable(f"Workspace for run {run_id} is already reserved")
        owner = self._workspace_worker(workspace_id) if self._workspace_worker else None
        if owner and worker_id and worker_id != owner:
            raise WorkerUnavailable(f"Workspace is on worker {owner}; the requested worker cannot access it")
        if owner:
            worker_id = owner
        if worker_id is None:
            worker_id = self._default_worker_id()
        worker = self._workers.get(worker_id)
        if worker is None:
            raise WorkerUnavailable(f"Worker {worker_id} is offline")
        if self._workspace_worker and worker.capabilities.get("session_workspace") is not True:
            raise WorkerUnavailable(f"Worker {worker_id} needs an update to support session workspaces")
        if worker_id in self._reservations:
            raise WorkerUnavailable(f"Worker {worker_id} is already running another task")
        self._reservations[worker_id] = _Reservation(run_id, workspace_id)
        if on_reserved is not None:
            try:
                on_reserved(worker)
            except Exception:
                self._reservations.pop(worker_id, None)
                raise
        try:
            await self._prepare(worker, "run.open", run_id, workspace_id, workspace_must_exist=bool(owner))
            if self._bind_workspace_worker:
                self._bind_workspace_worker(workspace_id, worker_id)
        except WorkerCallError:
            self._reservations.pop(worker_id, None)
            raise
        return worker

    async def acquire_target(
        self,
        target: WorkerTarget,
        run_id: str,
        workspace_id: str,
        *,
        on_reserved: Callable[[WorkerConnection], None],
    ) -> WorkerConnection:
        owner = self._workspace_worker(workspace_id) if self._workspace_worker else None
        if owner:
            worker = self._workers.get(owner)
            targets = ("desktop", "browser") if target == "auto" else (target,)
            if worker and not any(self._matches_target(worker.capabilities, mode) for mode in targets):
                raise WorkerUnavailable(f"Workspace is on worker {owner}, which does not match the requested target")
            return await self.acquire(owner, run_id, workspace_id, on_reserved=on_reserved)
        targets = ("desktop", "browser") if target == "auto" else (target,)
        for mode in targets:
            worker_id = self._available_worker_id(mode)
            if worker_id is not None:
                return await self.acquire(worker_id, run_id, workspace_id, on_reserved=on_reserved)
        raise WorkerUnavailable({
            "auto": "No desktop or cloud browser worker is available. Resume when one is available.",
            "browser": "No cloud browser worker is available. Resume when one is available.",
            "desktop": "Desktop workers are busy or offline. Resume when one is available.",
        }[target])

    @staticmethod
    def _matches_target(capabilities: dict[str, Any], target: Literal["browser", "desktop"]) -> bool:
        environment = capabilities["environment"]
        if target == "browser":
            return environment == "cloud-browser"
        return environment in {"macos-desktop", "windows-desktop"} and capabilities.get("computer") is True

    def _available_worker_id(self, target: Literal["browser", "desktop"]) -> str | None:
        for worker_id, worker in sorted(self._workers.items()):
            if (worker_id not in self._reservations and self._matches_target(worker.capabilities, target)
                    and (not self._workspace_worker or worker.capabilities.get("session_workspace") is True)):
                return worker_id
        return None

    def _default_worker_id(self) -> str:
        if any(self._matches_target(capabilities, "desktop") for capabilities in self._known_workers.values()):
            worker_id = self._available_worker_id("desktop")
            if worker_id is not None:
                return worker_id
            raise WorkerUnavailable("Desktop workers are busy or offline. Resume when one is available.")

        worker_id = self._available_worker_id("browser")
        if worker_id is not None:
            return worker_id
        raise WorkerUnavailable("No cloud browser worker is available")

    async def resume(
        self, worker_id: str, run_id: str, workspace_id: str
    ) -> WorkerConnection:
        self._validate_run(run_id, workspace_id)
        worker = self._workers.get(worker_id)
        if worker is None:
            raise WorkerDisconnected(worker_id)
        if self._workspace_reserved(run_id, workspace_id, except_worker=worker_id):
            raise WorkerUnavailable(f"Workspace for run {run_id} is reserved on a different worker")
        reservation = self._reservations.get(worker_id)
        if reservation is None:
            reservation = _Reservation(run_id, workspace_id)
            self._reservations[worker_id] = reservation
        if (
            reservation.run_id != run_id
            or reservation.workspace_id != workspace_id
            or reservation.releasing
        ):
            raise WorkerUnavailable(f"Worker {worker_id} is reserved for another task")
        await self._prepare(worker, "run.resume", run_id, workspace_id)
        if self._bind_workspace_worker:
            self._bind_workspace_worker(workspace_id, worker_id)
        return worker

    async def _prepare(
        self, worker: WorkerConnection, method: str, run_id: str, workspace_id: str, *, workspace_must_exist: bool = False
    ) -> None:
        metadata = await worker.request(
            secrets.token_hex(16),
            method,
            {"run_id": run_id, "workspace_id": workspace_id, "workspace_must_exist": workspace_must_exist},
            60,
        )
        self._set_metadata(worker, metadata)

    @staticmethod
    def _set_metadata(worker: WorkerConnection, metadata: dict) -> None:
        profiles = metadata.get("skill_profiles")
        worker.skill_profiles = [
            {key: profile[key] for key in ("name", "description", "path")}
            for profile in profiles[:512]
            if isinstance(profile, dict) and all(isinstance(profile.get(key), str) and len(profile[key]) <= 4096
                                                 for key in ("name", "description", "path"))
        ] if isinstance(profiles, list) else []
        directory = metadata.get("skill_directory")
        worker.skill_directory = directory if isinstance(directory, str) and len(directory) <= 4096 else ""

    async def refresh_run_metadata(self, worker_id: str, run_id: str) -> WorkerConnection:
        worker = self._get_worker(worker_id, run_id)
        metadata = await worker.request(secrets.token_hex(16), "run.metadata", {"run_id": run_id}, 60)
        self._set_metadata(worker, metadata)
        return worker

    async def preview_run_metadata(self, target: str = "browser") -> tuple[list[dict[str, str]], str]:
        """Read skill metadata from a matching connected worker without reserving it."""
        candidates = [
            worker for worker in self._workers.values()
            if self._matches_target(worker.capabilities, target)
        ]
        if not candidates:
            return [], ""
        worker = next((item for item in candidates if item.worker_id not in self._reservations), candidates[0])
        try:
            metadata = await worker.request(secrets.token_hex(16), "worker.metadata", {}, 15)
        except (WorkerDisconnected, WorkerCallError, ValueError):
            return list(worker.skill_profiles), worker.skill_directory
        self._set_metadata(worker, metadata)
        return list(worker.skill_profiles), worker.skill_directory

    @staticmethod
    def _validate_run(run_id: str, workspace_id: str) -> None:
        if not is_identifier(run_id) or not is_identifier(workspace_id):
            raise ValueError("Invalid run or workspace ID")

    def _workspace_reserved(self, run_id: str, workspace_id: str, *, except_worker: str | None = None) -> bool:
        return any(
            key != except_worker and item.workspace_id == workspace_id
            for key, item in self._reservations.items()
        )

    def _get_worker(self, worker_id: str, run_id: str) -> WorkerConnection:
        reservation = self._reservations.get(worker_id)
        if reservation is None or reservation.run_id != run_id or reservation.releasing:
            raise WorkerUnavailable(f"Run {run_id} has no usable reservation on worker {worker_id}")
        worker = self._workers.get(worker_id)
        if worker is None:
            raise WorkerDisconnected(worker_id)
        return worker

    async def bash(
        self, worker_id: str, run_id: str, call_id: str, command: str, timeout: int, *,
        cli_capabilities: dict[str, bool] | None = None,
    ) -> dict[str, Any]:
        return await self._get_worker(worker_id, run_id).request(
            call_id, "bash.execute",
            {"run_id": run_id, "command": command, "timeout": timeout,
             **({"cli_capabilities": cli_capabilities} if cli_capabilities is not None else {})},
            timeout + 15,
        )

    async def start_task(
        self, worker_id: str, run_id: str, call_id: str, task_id: str, command: str, *,
        wait_seconds: int = 0, daemon: bool = False, log_path: str | None = None,
    ) -> dict[str, Any]:
        return await self._get_worker(worker_id, run_id).request(
            call_id, "task.start",
            {"run_id": run_id, "task_id": task_id, "command": command,
             "wait_seconds": wait_seconds, "daemon": daemon,
             **({"log_path": log_path} if log_path else {})},
            wait_seconds + 30,
        )

    async def task_rpc(self, worker_id: str | None, method: str, params: dict[str, Any]) -> dict[str, Any] | None:
        """Send a lock-free task RPC to the specified worker (or any connected cloud worker)."""
        worker = self._workers.get(worker_id) if worker_id else None
        if worker is None:
            candidates = [w for w in self._workers.values() if self._matches_target(w.capabilities, "browser")]
            worker = candidates[0] if candidates else None
        if worker is None:
            return None
        try:
            return await worker.request(secrets.token_hex(16), method, params, 15)
        except (WorkerDisconnected, WorkerCallError, ValueError):
            return None

    async def computer(
        self, worker_id: str, run_id: str, call_id: str, action: dict[str, Any]
    ) -> dict[str, Any]:
        return await self._get_worker(worker_id, run_id).request(
            call_id, "computer.execute", {"run_id": run_id, "action": action}, 120
        )

    async def computer_cli(
        self, worker_id: str, run_id: str, call_id: str, action: dict[str, Any], *,
        observe: bool, output: str | None, timeout: int = 120,
    ) -> dict[str, Any]:
        return await self._get_worker(worker_id, run_id).request(
            call_id, "computer.cli", {"run_id": run_id, "action": action, "observe": observe, "output": output},
            timeout,
        )

    async def browser_frame(self, worker_id: str, run_id: str) -> bytes | None:
        worker = self._get_worker(worker_id, run_id)
        if worker.capabilities.get("environment") != "cloud-browser" or worker.capabilities.get("browser_view") is not True:
            return None
        result = await worker.request(secrets.token_hex(16), "browser.frame", {"run_id": run_id}, 5)
        return result.get("image") if result.get("mime_type") == "image/jpeg" else None

    @asynccontextmanager
    async def watch_browser(self, worker_id: str, run_id: str):
        worker = self._get_worker(worker_id, run_id)
        if worker.capabilities.get("environment") != "cloud-browser" or worker.capabilities.get("browser_stream") is not True:
            raise WorkerUnavailable("Live preview is unavailable on this worker.")
        if len(worker.browser_streams) >= MAX_BROWSER_VIEWERS:
            raise WorkerUnavailable("The browser already has the maximum number of viewers.")
        stream_id = secrets.token_hex(16)
        queue: asyncio.Queue[str | None] = asyncio.Queue(maxsize=1)
        worker.browser_streams[stream_id] = queue

        async def send(event):
            async with worker.send_lock:
                await worker.websocket.send_text(encode({"event": event, "stream_id": stream_id, "run_id": run_id}))

        try:
            async with asyncio.timeout(2):
                await send("browser.subscribe")
            yield queue
        except (WebSocketDisconnect, OSError, RuntimeError) as error:
            raise WorkerDisconnected(worker_id) from error
        finally:
            worker.browser_streams.pop(stream_id, None)
            if self._workers.get(worker_id) is worker:
                with move_on_after(2, shield=True):
                    try:
                        await send("browser.unsubscribe")
                    except (WebSocketDisconnect, OSError, RuntimeError):
                        pass

    async def stage_artifact(self, worker_id: str, run_id: str, path: str, content: bytes) -> None:
        if not isinstance(content, bytes) or len(content) > MAX_ARTIFACT_FILE_BYTES:
            raise WorkerCallError("Upload exceeds the worker file size limit")
        for offset in range(0, max(len(content), 1), ARTIFACT_CHUNK_BYTES):
            chunk = content[offset:offset + ARTIFACT_CHUNK_BYTES]
            await self._get_worker(worker_id, run_id).request(
                secrets.token_hex(16), "artifacts.stage", {
                    "run_id": run_id, "path": path, "offset": offset, "total": len(content),
                    "data": base64.b64encode(chunk).decode("ascii"),
                }, 15,
            )

    async def release(self, worker_id: str, run_id: str) -> None:
        reservation = self._reservations.get(worker_id)
        if reservation is None or reservation.run_id != run_id:
            return
        reservation.releasing = True
        worker = self._workers.get(worker_id)
        if worker is None or reservation.closing:
            return
        reservation.closing = True
        try:
            await worker.request(secrets.token_hex(16), "run.close", {"run_id": run_id}, 30)
        except (WorkerDisconnected, WorkerCallError):
            return
        else:
            if self._reservations.get(worker_id) is reservation:
                self._reservations.pop(worker_id)
        finally:
            reservation.closing = False
