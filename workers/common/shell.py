import asyncio
import contextlib
import os
import signal
import subprocess
import sys
from pathlib import Path


OUTPUT_LIMIT = 64 * 1024


async def _read_output(stream: asyncio.StreamReader) -> tuple[str, bool]:
    collected = bytearray()
    truncated = False
    while chunk := await stream.read(16 * 1024):
        available = OUTPUT_LIMIT - len(collected)
        collected.extend(chunk[:available])
        truncated |= len(chunk) > available
    return collected.decode("utf-8", errors="replace"), truncated


async def _stop_process(process: asyncio.subprocess.Process) -> None:
    if os.name == "posix":
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(process.pid, signal.SIGKILL)
    elif process.returncode is None:
        with contextlib.suppress(OSError, TimeoutError):
            stop = await asyncio.create_subprocess_exec(
                "taskkill.exe", "/T", "/F", "/PID", str(process.pid),
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            await asyncio.wait_for(stop.wait(), timeout=5)
        if process.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                process.kill()


async def run_shell(
    arguments: list[str],
    *,
    cwd: Path,
    environment: dict[str, str],
    timeout: float,
) -> dict:
    process_options = (
        {"start_new_session": True} if os.name == "posix"
        else {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
    )
    process = await asyncio.create_subprocess_exec(
        *arguments, cwd=cwd, env=environment, stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, **process_options,
    )
    stdout_task = asyncio.create_task(_read_output(process.stdout))
    stderr_task = asyncio.create_task(_read_output(process.stderr))
    done = asyncio.gather(process.wait(), stdout_task, stderr_task)
    try:
        try:
            exit_code, stdout, stderr = await asyncio.wait_for(asyncio.shield(done), timeout)
            timed_out = False
        except TimeoutError:
            timed_out = True
            await _stop_process(process)
            _, stdout, stderr = await asyncio.wait_for(asyncio.shield(done), 5)
            exit_code = None
    finally:
        if timed_out or process.returncode is None:
            await _stop_process(process)
        if not done.done():
            done.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await done
    return {
        "stdout": stdout[0], "stderr": stderr[0], "exit_code": exit_code,
        "timed_out": timed_out, "truncated": stdout[1] or stderr[1],
    }


def pid_alive(pid: int | None) -> bool:
    """Return True if a POSIX/Windows process still exists (including root-owned ones)."""
    if not pid or pid <= 0:
        return False
    if os.name == "posix":
        try:
            os.kill(pid, 0)
            return True
        except PermissionError:
            return True
        except ProcessLookupError:
            return False
        except OSError:
            return False
    return False


async def kill_process_group(pid: int | None, *, grace_seconds: float = 2.0) -> bool:
    """Terminate a detached process group gracefully, then forcefully."""
    if not pid or pid <= 0:
        return False
    if os.name == "posix":
        if not pid_alive(pid):
            return False
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(pid, signal.SIGTERM)
        deadline = asyncio.get_running_loop().time() + grace_seconds
        while asyncio.get_running_loop().time() < deadline:
            if not pid_alive(pid):
                return True
            await asyncio.sleep(0.1)
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(pid, signal.SIGKILL)
        return True
    with contextlib.suppress(OSError, TimeoutError):
        stop = await asyncio.create_subprocess_exec(
            "taskkill.exe", "/T", "/F", "/PID", str(pid),
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        await asyncio.wait_for(stop.wait(), timeout=5)
        return True
    return False


def read_log_tail(log_path: str | Path | None, *, max_lines: int = 200, max_bytes: int = 32 * 1024) -> str:
    """Read the tail of a background task log file safely."""
    if not log_path:
        return ""
    path = Path(log_path)
    try:
        size = path.stat().st_size
        with path.open("rb") as handle:
            if size > max_bytes:
                handle.seek(size - max_bytes)
            data = handle.read(max_bytes)
    except OSError:
        return ""
    text = data.decode("utf-8", errors="replace")
    lines = text.splitlines()
    if max_lines > 0 and len(lines) > max_lines:
        lines = lines[-max_lines:]
    return "\n".join(lines)


async def start_background_shell(
    arguments: list[str],
    *,
    cwd: Path,
    environment: dict[str, str],
    log_path: Path,
) -> asyncio.subprocess.Process:
    """Launch a detached shell command whose stdio is redirected to log_path."""
    log_path.parent.mkdir(parents=True, exist_ok=True)
    process_options = (
        {"start_new_session": True} if os.name == "posix"
        else {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
    )
    with log_path.open("ab") as log_file:
        process = await asyncio.create_subprocess_exec(
            *arguments, cwd=cwd, env=environment, stdin=subprocess.DEVNULL,
            stdout=log_file, stderr=subprocess.STDOUT, **process_options,
        )
    return process


def windows_environment() -> dict[str, str]:
    names = {
        "PATH", "HOME", "USERPROFILE", "SYSTEMROOT", "WINDIR", "PROGRAMFILES", "PROGRAMFILES(X86)",
        "TMPDIR", "TMP", "TEMP", "LANG", "TERM", "LOCALAPPDATA", "APPDATA",
    }
    return {name: value for name, value in os.environ.items() if name.upper() in names}


async def wsl_path(path: Path, executable: str, environment: dict[str, str]) -> str:
    conversion = await run_shell(
        [executable, "--exec", "wslpath", "-a", "-u", str(path)],
        cwd=path, environment=environment, timeout=10,
    )
    linux_path = conversion["stdout"].strip()
    if conversion["exit_code"] != 0 or not linux_path.startswith("/"):
        raise RuntimeError("WSL could not convert the path")
    return linux_path


async def host_bash_path(path: Path) -> str:
    """Translate a host path for the configured Windows Bash, when needed."""
    if sys.platform != "win32" or os.getenv("MINI_DESKTOP_BASH_KIND", "git-bash") != "wsl":
        return path.as_posix()
    executable = os.getenv("MINI_DESKTOP_BASH_PATH") or "wsl.exe"
    return await wsl_path(path, executable, windows_environment())


async def windows_bash_arguments(path: Path, options: list[str], *, environment: dict[str, str],
                                 linux_path: str | None = None) -> list[str]:
    """Resolve Git Bash or WSL for a Windows host (MINI_DESKTOP_BASH_* configuration)."""
    configured_path = os.getenv("MINI_DESKTOP_BASH_PATH")
    kind = os.getenv("MINI_DESKTOP_BASH_KIND", "git-bash")
    if kind == "git-bash":
        candidates = [
            Path(os.environ[key]) / "Git" / "bin" / "bash.exe"
            for key in ("ProgramFiles", "ProgramFiles(x86)") if key in os.environ
        ]
        executable = configured_path or next((str(candidate) for candidate in candidates if candidate.is_file()), None)
        if not executable:
            raise RuntimeError("Git Bash was not found. Set MINI_DESKTOP_BASH_PATH or use WSL")
        return [executable, *options]
    if kind == "wsl":
        executable = configured_path or "wsl.exe"
        if linux_path is None:
            linux_path = await wsl_path(path, executable, environment)
        return [executable, "--cd", linux_path, "--exec", "/bin/bash", *options]
    raise ValueError("MINI_DESKTOP_BASH_KIND must be git-bash or wsl")
