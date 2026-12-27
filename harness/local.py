"""Start the local server and its desktop and cloud browser workers."""
from __future__ import annotations

import json
import os
import re
import secrets
import signal
import socket
import subprocess
import sys
import tempfile
import time
import tomllib
from importlib.metadata import requires
from importlib.util import find_spec
from pathlib import Path

from harness.config import data_directory, runtime_home


_LOCAL_CREDENTIALS = ("HARNESS_API_TOKEN", "HARNESS_WORKER_SECRET")
_EMBEDDING_SETTINGS = ("HARNESS_MEMORY_EMBEDDING_BASE_URL", "HARNESS_MEMORY_EMBEDDING_MODEL",
                       "HARNESS_MEMORY_EMBEDDING_API_KEY")


def _load_local_config(config: Path, env: dict[str, str]) -> None:
    try:
        contents = config.read_text(encoding="utf-8")
    except FileNotFoundError:
        # Publish a complete private file without replacing another start's credentials.
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=config.parent,
                                         prefix=".local-env-", delete=False) as file:
            pending = Path(file.name)
            try:
                for key in _LOCAL_CREDENTIALS:
                    file.write(f"{key}={secrets.token_urlsafe(32)}\n")
                file.close()
                try:
                    config.hardlink_to(pending)
                except FileExistsError:
                    pass
            finally:
                pending.unlink(missing_ok=True)
        contents = config.read_text(encoding="utf-8")

    for line in contents.splitlines():
        key, separator, value = line.partition("=")
        if not separator:
            continue
        if key in _LOCAL_CREDENTIALS and not env.get(key):
            env[key] = value
        elif key == "MINI_DESKTOP_BASH" or key in _EMBEDDING_SETTINGS:
            env.setdefault(key, value)
    if not all(env.get(key) for key in _LOCAL_CREDENTIALS):
        raise SystemExit(f"Set HARNESS_API_TOKEN and HARNESS_WORKER_SECRET, or add them to {config}.")


def _worker_environment(env: dict[str, str]) -> dict[str, str]:
    worker = {key: value for key, value in env.items() if key not in _EMBEDDING_SETTINGS}
    worker["MINI_WORKER_SKILLS_DIR"] = env["HARNESS_SKILLS_DIR"]
    worker["MINI_WORKER_SECRET"] = worker.pop("HARNESS_WORKER_SECRET")
    worker.pop("HARNESS_API_TOKEN", None)
    return worker


def _ensure_dependencies(env: dict[str, str], modules: dict[str, str], label: str):
    missing = {distribution for module, distribution in modules.items() if find_spec(module) is None}
    if not missing:
        return

    project_file = Path(__file__).resolve().parents[1] / "pyproject.toml"
    # A checkout can contain newer requirements than its editable install metadata.
    if project_file.is_file():
        with project_file.open("rb") as project:
            entries = tomllib.load(project)["project"]["dependencies"]
    else:
        entries = requires("mini-harness") or []
    requirements = {}
    for entry in entries:
        requirement = entry.partition(";")[0].strip()
        name = re.split(r"[^\w.-]", requirement, maxsplit=1)[0].lower()
        if name in missing:
            requirements[name] = requirement
    if requirements.keys() != missing:
        raise SystemExit("Mini Harness package metadata is out of date. Reinstall Mini Harness and try again.")

    print(f"Installing {label} dependencies…", flush=True)
    try:
        subprocess.run([sys.executable, "-m", "pip", "--disable-pip-version-check", "--no-input",
                        "install", *requirements.values()], check=True, env=env)
    except subprocess.CalledProcessError as error:
        raise SystemExit(f"Could not install {label} dependencies. Check your Python environment and package index.") from error


def _ensure_feishu_dependencies(env: dict[str, str]):
    _ensure_dependencies(env, {"lark_channel": "lark-channel-sdk", "lark_oapi": "lark-oapi", "qrcode": "qrcode"}, "Feishu")


def _ensure_schedule_dependencies(env: dict[str, str]):
    _ensure_dependencies(env, {"croniter": "croniter", "tzdata": "tzdata"}, "schedule")


_HARNESS_COMMAND = re.compile(r"harness\.cli (local|serve)|workers\.(desktop|cloud)")


def _port_available() -> bool:
    with socket.socket() as probe:
        if sys.platform != "win32":
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            probe.bind(("127.0.0.1", 8000))
        except OSError:
            return False
    return True


def _command_line(pid: int) -> str:
    if sys.platform == "win32":
        query = f"(Get-CimInstance Win32_Process -Filter 'ProcessId={pid}').CommandLine"
        result = subprocess.run(["powershell", "-NoProfile", "-Command", query],
                                capture_output=True, text=True)
    else:
        result = subprocess.run(["ps", "-p", str(pid), "-o", "args="], capture_output=True, text=True)
    return result.stdout


def _retire_stale_instance(pidfile: Path) -> None:
    """Stop a previous instance recorded in the pidfile that still holds the port.

    Process-tree stops (Task Scheduler on Windows, crashed parents elsewhere)
    can leave the server and workers behind; only PIDs we recorded ourselves
    are touched, and only while their command line still matches mini-harness.
    """
    try:
        pids = json.loads(pidfile.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return
    if not isinstance(pids, list) or not all(type(pid) is int for pid in pids):
        return
    for pid in pids:
        if pid == os.getpid() or not _HARNESS_COMMAND.search(_command_line(pid)):
            continue  # Dead, or the PID now belongs to an unrelated process.
        if sys.platform == "win32":
            # /T walks real parentage, reaching children that escape job objects.
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)], capture_output=True)
        else:
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                pass
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and not _port_available():
        time.sleep(0.25)
    if not _port_available() and sys.platform != "win32":
        for pid in pids:
            if not _HARNESS_COMMAND.search(_command_line(pid)):
                continue
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and not _port_available():
            time.sleep(0.25)


def _write_pidfile(pidfile: Path, pids: list[int]) -> None:
    pending = pidfile.with_name(pidfile.name + ".tmp")
    pending.write_text(json.dumps(pids), encoding="utf-8")
    pending.replace(pidfile)


def _remove_pidfile(pidfile: Path) -> None:
    try:
        pids = json.loads(pidfile.read_text(encoding="utf-8"))
        if pids[0] == os.getpid():
            pidfile.unlink()
    except (FileNotFoundError, ValueError, IndexError, TypeError):
        pass


def _chrome_executable(env: dict[str, str]) -> str | None:
    if sys.platform == "darwin":
        candidates = [Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")]
    elif sys.platform == "win32":
        candidates = [Path(env[key]) / "Google" / "Chrome" / "Application" / "chrome.exe"
                      for key in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA") if env.get(key)]
    else:
        candidates = []
    return next((str(path) for path in candidates if path.is_file()), None)


def main(*, headless: bool = False):
    root = runtime_home().resolve()
    data_dir = data_directory().resolve()
    env = os.environ.copy()
    pidfile = data_dir / "local.pid"
    if not _port_available():
        _retire_stale_instance(pidfile)
        if not _port_available():
            raise SystemExit("Port 8000 is unavailable. Stop the existing local server first.")

    skills_dir = Path(env.get("HARNESS_SKILLS_DIR") or data_dir / "skills").expanduser().resolve()
    workspace_override = env.get("MINI_WORKER_WORKSPACE_ROOT")
    desktop_workspace = Path(workspace_override or root / "workspaces").expanduser().resolve()
    browser_workspace = Path(workspace_override or root / "browser-workspaces").expanduser().resolve()
    temporary = root / "tmp"
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    for directory in (data_dir, skills_dir, desktop_workspace, browser_workspace, temporary):
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    env.update(HARNESS_DATA_DIR=str(data_dir), HARNESS_SKILLS_DIR=str(skills_dir),
               TMPDIR=str(temporary), TMP=str(temporary), TEMP=str(temporary))
    env.setdefault("PYTHONPYCACHEPREFIX", str(root / "cache" / "python"))
    env.setdefault("PIP_CACHE_DIR", str(root / "cache" / "pip"))
    env.setdefault("PLAYWRIGHT_BROWSERS_PATH", str(root / "cache" / "playwright"))
    for key in ("MINI_DESKTOP_PAUSE_FILE", "MINI_CLOUD_BROWSER_EXECUTABLE", "PLAYWRIGHT_BROWSERS_PATH"):
        if env.get(key) and not (key == "PLAYWRIGHT_BROWSERS_PATH" and env[key] == "0"):
            env[key] = str(Path(env[key]).expanduser().resolve())
    # Preserve source and existing import paths when the children change directories.
    checkout = Path(__file__).resolve().parents[1]
    if (checkout / "pyproject.toml").is_file():
        python_paths = (env["PYTHONPATH"].split(os.pathsep) if "PYTHONPATH" in env else [])
        env["PYTHONPATH"] = os.pathsep.join([str(checkout), *(str(Path(path).resolve()) for path in python_paths)])
    _load_local_config(data_dir / "local.env", env)
    _ensure_feishu_dependencies(env)
    _ensure_schedule_dependencies(env)
    _ensure_dependencies(env, {"jwt": "pyjwt", "cryptography": "pyjwt", "filelock": "filelock"}, "ChatGPT")

    desktop = not headless and sys.platform in {"darwin", "win32"}
    worker_env = _worker_environment(env)
    browser_env = worker_env.copy()
    browser_env["MINI_WORKER_WORKSPACE_ROOT"] = str(browser_workspace)
    if desktop:
        browser_env.setdefault("MINI_CLOUD_CHROMIUM_SANDBOX", "1")
    children = []
    stopping = False

    def stop(_signum, _frame):
        nonlocal stopping
        stopping = True
        for child in children:
            if child.poll() is None:
                child.terminate()

    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, stop)

    try:
        children.append(subprocess.Popen([sys.executable, "-m", "harness.cli", "serve"], cwd=root, env=env))
        if desktop:
            desktop_env = {**worker_env, "MINI_WORKER_ID": "desktop", "MINI_DESKTOP_CONTROL": "1",
                           "MINI_WORKER_WORKSPACE_ROOT": str(desktop_workspace)}
            # Starting the local service authorizes desktop Bash; an explicit setting still wins.
            desktop_env.setdefault("MINI_DESKTOP_BASH", "1")
            children.append(subprocess.Popen([sys.executable, "-m", "workers.desktop"], cwd=root, env=desktop_env))
        for worker_id in ("cloud", "cloud-2", "cloud-3"):
            children.append(subprocess.Popen(
                [sys.executable, "-m", "workers.cloud"], cwd=root, env={**browser_env, "MINI_WORKER_ID": worker_id},
            ))
        _write_pidfile(pidfile, [os.getpid(), *(child.pid for child in children)])
        print("Mini Harness is starting at http://127.0.0.1:8000/ (Ctrl+C to stop)", flush=True)
        while not stopping:
            for child in children:
                if child.poll() is not None:
                    print(f"Process {child.pid} exited with status {child.returncode}.", file=sys.stderr)
                    return child.returncode or 1
            time.sleep(0.5)
        return 0
    finally:
        stop(None, None)
        for child in children:
            try:
                child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()
        _remove_pidfile(pidfile)


if __name__ == "__main__":
    raise SystemExit(main())
