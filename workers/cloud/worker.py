import asyncio
import os
import shlex
import sys
from dataclasses import dataclass, field
from pathlib import Path

from harness.config import runtime_home
from harness.core.approval_shell import is_safe_bash
from workers.common.artifacts import add_artifact_content, artifact_requests, stage_upload
from workers.common.browser import BROWSER_ACTIONS, BrowserController, BrowserSession
from workers.common.computer_cli import run_computer_cli
from workers.common.config import env_flag
from workers.common.filesystem import session_workspace
from workers.common.shell import (
    host_bash_path, kill_process_group, pid_alive, read_log_tail, run_shell,
    start_background_shell, windows_bash_arguments, windows_environment,
)


@dataclass
class Run:
    path: Path
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    browser_session: BrowserSession = field(default_factory=BrowserSession)
    closed: bool = False


class WorkerBackend:
    def __init__(self, workspace_root: Path | None = None, executable_path: str | None = None):
        self.workspace_root = Path(
            workspace_root or os.getenv("MINI_WORKER_WORKSPACE_ROOT") or runtime_home() / "browser-workspaces"
        ).expanduser().resolve()
        self._runs: dict[str, Run] = {}
        self._tasks: dict[str, tuple[asyncio.subprocess.Process, Path]] = {}
        self._browser = BrowserController(
            executable_path or os.getenv("MINI_CLOUD_BROWSER_EXECUTABLE"),
            chromium_sandbox=env_flag("MINI_CLOUD_CHROMIUM_SANDBOX"),
        )

    def capabilities(self) -> dict:
        return {
            "environment": "cloud-browser", "desktop": False, "bash": True,
            "operating_system": {"darwin": "macOS", "linux": "Linux", "win32": "Windows"}.get(sys.platform, "unknown"),
            "safe_bash_path": True, "artifact_workspace": True,
            "session_workspace": True,
            "cli_capability_toggles": True, "browser_view": True, "browser_stream": True,
            "computer": True, "computer_cli": True, "download": True, "upload": True, "actions": list(BROWSER_ACTIONS),
            "computer_targets": {"browser": list(BROWSER_ACTIONS)},
        }

    async def open_run(self, run_id: str, workspace_id: str, *, must_exist: bool = False) -> None:
        if run_id in self._runs and not self._runs[run_id].closed:
            return
        if self._runs:
            raise RuntimeError("This cloud worker already has an active run")
        path = session_workspace(self.workspace_root, workspace_id, must_exist=must_exist)
        self._runs[run_id] = Run(path)

    def _get_run(self, run_id: str) -> Run:
        try:
            return self._runs[run_id]
        except KeyError:
            raise ValueError("Unknown run") from None

    async def stage_artifact(self, run_id: str, path: str, offset: int, total: int, data: bytes) -> None:
        run = self._get_run(run_id)
        async with run.lock:
            if run.closed:
                raise ValueError("Run is closed")
            stage_upload(run.path, path, offset, total, data)

    async def bash_path(self, path: Path) -> str:
        return await host_bash_path(path)

    async def _windows_bash(self, path: Path, options: list[str], environment: dict[str, str],
                            command: str) -> tuple[list[str], dict[str, str], str]:
        if os.getenv("MINI_DESKTOP_BASH_KIND", "git-bash") == "wsl":
            # WSL builds its own process environment, so export the run isolation
            # inside Bash instead of relying on the Windows environment.
            linux_path = await host_bash_path(path)
            environment = windows_environment()
            arguments = await windows_bash_arguments(path, options, environment=environment, linux_path=linux_path)
            command = (f"export PATH=/usr/local/bin:/usr/bin:/bin HOME={shlex.quote(linux_path)} "
                       f"TMPDIR={shlex.quote(linux_path)} LANG=C.UTF-8\n" + command)
            return arguments, environment, command
        # Git Bash translates Windows-style HOME and TMPDIR paths itself.
        return await windows_bash_arguments(path, options, environment=environment), environment, command

    def _bash_env(self, run: Run, *, safe: bool = False) -> tuple[list[str], dict[str, str]]:
        options = ["--noprofile", "--norc"] + (["-p"] if safe else [])
        default_path = (
            "/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin:/opt/homebrew/sbin"
            if sys.platform == "darwin"
            else "/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
        )
        environment = {"PATH": default_path, "HOME": str(run.path),
                       "TMPDIR": str(run.path), "LANG": "C.UTF-8"}
        return ["/bin/bash", *options], environment

    async def start_task(self, run_id: str, task_id: str, command: str, *,
                         wait_seconds: float = 0, daemon: bool = False, log_path: str | None = None) -> dict:
        run = self._get_run(run_id)
        async with run.lock:
            if run.closed:
                raise ValueError("Run is closed")
            safe = is_safe_bash(command)
            arguments, environment = self._bash_env(run, safe=safe)
            if safe:
                command = "PATH=/usr/bin:/bin\n" + command
            if sys.platform == "win32":
                options = ["--noprofile", "--norc"] + (["-p"] if safe else [])
                arguments, environment, command = await self._windows_bash(run.path, options, environment, command)
            target_log = Path(log_path) if log_path else (run.path / ".harness-tasks" / f"{task_id}.log")
            process = await start_background_shell(
                [*arguments, "-c", command], cwd=run.path, environment=environment, log_path=target_log,
            )
            self._tasks[task_id] = (process, target_log)
        if not daemon and wait_seconds > 0:
            try:
                exit_code = await asyncio.wait_for(process.wait(), timeout=wait_seconds)
                self._tasks.pop(task_id, None)
                return {
                    "status": "exited", "task_id": task_id, "pid": process.pid,
                    "exit_code": exit_code, "log_path": str(target_log),
                    "stdout": read_log_tail(target_log, max_lines=500),
                    "stderr": "", "timed_out": False, "truncated": False,
                }
            except TimeoutError:
                pass
        return {
            "status": "running", "task_id": task_id, "pid": process.pid,
            "daemon": bool(daemon), "log_path": str(target_log),
            "stdout": read_log_tail(target_log, max_lines=50),
        }

    async def task_status(self, task_id: str, *, pid: int | None = None,
                          log_path: str | None = None, tail_lines: int = 100) -> dict:
        entry = self._tasks.get(task_id)
        if entry is not None:
            process, stored_log = entry
            log_file = log_path or str(stored_log)
            if process.returncode is not None:
                self._tasks.pop(task_id, None)
                return {
                    "status": "exited", "task_id": task_id, "pid": process.pid,
                    "exit_code": process.returncode, "log_path": log_file,
                    "output": read_log_tail(log_file, max_lines=tail_lines),
                }
            return {
                "status": "running", "task_id": task_id, "pid": process.pid,
                "exit_code": None, "log_path": log_file,
                "output": read_log_tail(log_file, max_lines=tail_lines),
            }
        alive = pid_alive(pid)
        return {
            "status": "running" if alive else "exited",
            "task_id": task_id, "pid": pid, "exit_code": None,
            "log_path": log_path, "output": read_log_tail(log_path, max_lines=tail_lines),
        }

    async def task_logs(self, task_id: str, *, log_path: str | None = None, tail_lines: int = 200) -> dict:
        entry = self._tasks.get(task_id)
        stored_log = str(entry[1]) if entry is not None else log_path
        return {"task_id": task_id, "log_path": stored_log, "output": read_log_tail(stored_log, max_lines=tail_lines)}

    async def task_kill(self, task_id: str, *, pid: int | None = None) -> dict:
        entry = self._tasks.pop(task_id, None)
        target_pid = entry[0].pid if entry is not None else pid
        killed = await kill_process_group(target_pid)
        return {"task_id": task_id, "pid": target_pid, "status": "killed" if killed else "exited"}

    async def bash(self, run_id: str, command: str, timeout: float, *,
                   cli_capabilities: dict[str, bool] | None = None) -> dict:
        run = self._get_run(run_id)
        async with run.lock:
            if run.closed:
                raise ValueError("Run is closed")
            safe = is_safe_bash(command)
            options = ["--noprofile", "--norc"] + (["-p"] if safe else [])
            default_path = (
                "/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin:/opt/homebrew/sbin"
                if sys.platform == "darwin"
                else "/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
            )
            environment = {"PATH": default_path, "HOME": str(run.path),
                           "TMPDIR": str(run.path), "LANG": "C.UTF-8"}
            if safe:
                command = "PATH=/usr/bin:/bin\n" + command
            arguments = ["/bin/bash", *options]
            if sys.platform == "win32":
                arguments, environment, command = await self._windows_bash(run.path, options, environment, command)
            if safe or (cli_capabilities is not None and not any(cli_capabilities.values())):
                return await run_shell(
                    [*arguments, "-c", command], cwd=run.path, timeout=timeout, environment=environment,
                )
            with artifact_requests(run.path, cli_capabilities) as (setup, channel):
                result = await run_shell(
                    [*arguments, "-c", setup + command], cwd=run.path, timeout=timeout, environment=environment,
                )
                return await add_artifact_content(result, run.path, channel, cli_capabilities)

    async def computer(self, run_id: str, action: dict) -> dict:
        run = self._get_run(run_id)
        async with run.lock:
            if run.closed:
                raise ValueError("Run is closed")
            return await self._browser.computer(run.browser_session, run.path, action)

    async def computer_cli(self, run_id: str, action: dict, *, observe: bool, output: str | None) -> dict:
        run = self._get_run(run_id)
        async with run.lock:
            if run.closed:
                raise ValueError("Run is closed")

            async def execute(command):
                return await self._browser.computer(run.browser_session, run.path, command)

            return await run_computer_cli(run.path, action, execute, observe=observe, output=output)

    async def browser_frame(self, run_id: str) -> dict:
        run = self._runs.get(run_id)
        if run is None or run.closed or run.lock.locked():
            return {}
        async with run.lock:
            return await self._browser.frame(run.browser_session)

    async def browser_frames(self, run_id: str):
        run = self._runs.get(run_id)
        while run is not None and not run.closed:
            page = run.browser_session.page
            if page is None or page.is_closed():
                await asyncio.sleep(0.1)
                continue
            async with self._browser.screencast(page) as frames:
                while not run.closed and run.browser_session.page is page and not page.is_closed():
                    try:
                        yield await asyncio.wait_for(frames.get(), 1)
                    except TimeoutError:
                        continue

    async def close_run(self, run_id: str) -> None:
        run = self._runs.get(run_id)
        if run is None:
            return
        run.closed = True
        async with run.lock:
            await self._browser.close_session(run.browser_session)
            self._runs.pop(run_id, None)

    async def close(self) -> None:
        try:
            for run_id in list(self._runs):
                await self.close_run(run_id)
        finally:
            await self._browser.close()
