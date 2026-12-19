import json
import os
import signal
import stat
from pathlib import Path
from unittest.mock import call, patch

import pytest

from harness import local


def test_first_launch_initializes_runtime_and_reuses_credentials(tmp_path):
    root = tmp_path / ".mini-harness"
    data = root / "data"
    config = data / "local.env"
    with (
        patch.object(Path, "home", return_value=tmp_path),
        patch.dict(os.environ, {}, clear=True),
        patch.object(local.socket, "socket"),
        patch.object(local.signal, "signal"),
        patch.object(local, "_ensure_feishu_dependencies"),
        patch.object(local.subprocess, "Popen") as popen,
    ):
        popen.return_value.poll.return_value = 0
        popen.return_value.pid = 4321
        local.main(headless=True)
        contents = config.read_text(encoding="utf-8")
        credentials = dict(line.split("=", 1) for line in contents.splitlines())
        assert set(credentials) == {"HARNESS_API_TOKEN", "HARNESS_WORKER_SECRET"}
        assert all(len(value) >= 32 for value in credentials.values())
        assert len(set(credentials.values())) == 2
        if os.name == "posix":
            assert stat.S_IMODE(config.stat().st_mode) == 0o600
        for path in (data / "skills", root / "tmp", root / "workspaces", root / "browser-workspaces"):
            assert path.is_dir()

        server, *browsers = popen.call_args_list
        assert len(browsers) == 3
        for call in [server, *browsers]:
            assert call.kwargs["cwd"] == root
            assert call.kwargs["env"]["TMPDIR"] == str(root / "tmp")
            assert call.kwargs["env"]["PYTHONPYCACHEPREFIX"] == str(root / "cache" / "python")
        assert server.kwargs["env"]["HARNESS_API_TOKEN"] == credentials["HARNESS_API_TOKEN"]
        for call in browsers:
            env = call.kwargs["env"]
            assert env["MINI_WORKER_WORKSPACE_ROOT"] == str(root / "browser-workspaces")
            assert env["MINI_WORKER_SECRET"] == credentials["HARNESS_WORKER_SECRET"]
            assert "MINI_CLOUD_BROWSER_EXECUTABLE" not in env
            assert "HARNESS_API_TOKEN" not in env

        popen.reset_mock()
        with patch.dict(os.environ, {"HARNESS_API_TOKEN": "explicit-token"}):
            local.main(headless=True)
        assert config.read_text(encoding="utf-8") == contents
        assert popen.call_args_list[0].kwargs["env"]["HARNESS_API_TOKEN"] == "explicit-token"


def test_local_launch_enables_desktop_bash_by_default(tmp_path):
    with (
        patch.object(Path, "home", return_value=tmp_path),
        patch.dict(os.environ, {}, clear=True),
        patch.object(local.sys, "platform", "win32"),
        patch.object(local.socket, "socket"),
        patch.object(local.signal, "signal"),
        patch.object(local, "_ensure_feishu_dependencies"),
        patch.object(local.subprocess, "Popen") as popen,
    ):
        popen.return_value.poll.return_value = 0
        popen.return_value.pid = 4321
        local.main(headless=False)
        server, desktop, *browsers = popen.call_args_list
        assert len(browsers) == 3
        env = desktop.kwargs["env"]
        assert env["MINI_WORKER_ID"] == "desktop"
        assert env["MINI_DESKTOP_CONTROL"] == "1"
        assert env["MINI_DESKTOP_BASH"] == "1"

        # An explicit opt-out from the environment is preserved.
        popen.reset_mock()
        with patch.dict(os.environ, {"MINI_DESKTOP_BASH": "0"}):
            local.main(headless=False)
        assert popen.call_args_list[1].kwargs["env"]["MINI_DESKTOP_BASH"] == "0"


def _stale_pidfile(tmp_path, pids):
    data = tmp_path / ".mini-harness" / "data"
    data.mkdir(parents=True)
    (data / "local.pid").write_text(json.dumps(pids), encoding="utf-8")
    return data


def test_port_conflict_retires_recorded_stale_instance(tmp_path):
    data = _stale_pidfile(tmp_path, [999001, 999002])
    with (
        patch.object(Path, "home", return_value=tmp_path),
        patch.dict(os.environ, {}, clear=True),
        patch.object(local.sys, "platform", "linux"),
        patch.object(local, "_port_available", side_effect=[False, True, True, True]),
        patch.object(local, "_command_line", return_value="python -m harness.cli serve"),
        patch.object(local.os, "kill") as kill,
        patch.object(local.time, "sleep"),
        patch.object(local.signal, "signal"),
        patch.object(local, "_ensure_feishu_dependencies"),
        patch.object(local.subprocess, "Popen") as popen,
    ):
        popen.return_value.poll.return_value = 0
        popen.return_value.pid = 4321
        local.main(headless=True)
    assert kill.call_args_list == [call(999001, signal.SIGTERM), call(999002, signal.SIGTERM)]
    assert not (data / "local.pid").exists()


def test_port_conflict_uses_process_tree_kill_on_windows(tmp_path):
    data = _stale_pidfile(tmp_path, [999001, 999002])
    with (
        patch.object(Path, "home", return_value=tmp_path),
        patch.dict(os.environ, {}, clear=True),
        patch.object(local.sys, "platform", "win32"),
        patch.object(local, "_port_available", side_effect=[False, True, True, True]),
        patch.object(local, "_command_line", return_value="python -m harness.cli serve"),
        patch.object(local.subprocess, "run") as run,
        patch.object(local.time, "sleep"),
        patch.object(local.signal, "signal"),
        patch.object(local, "_ensure_feishu_dependencies"),
        patch.object(local.subprocess, "Popen") as popen,
    ):
        popen.return_value.poll.return_value = 0
        popen.return_value.pid = 4321
        local.main(headless=True)
    assert run.call_args_list == [
        call(["taskkill", "/F", "/T", "/PID", "999001"], capture_output=True),
        call(["taskkill", "/F", "/T", "/PID", "999002"], capture_output=True),
    ]
    assert not (data / "local.pid").exists()


def test_port_conflict_leaves_unrelated_processes_alone(tmp_path):
    _stale_pidfile(tmp_path, [999001])
    with (
        patch.object(Path, "home", return_value=tmp_path),
        patch.dict(os.environ, {}, clear=True),
        patch.object(local.sys, "platform", "linux"),
        patch.object(local, "_port_available", return_value=False),
        patch.object(local, "_command_line", return_value="/usr/bin/some-other-app"),
        patch.object(local.os, "kill") as kill,
        patch.object(local.time, "monotonic", side_effect=[0, 100, 0, 100]),
        patch.object(local.time, "sleep"),
        patch.object(local.signal, "signal"),
        patch.object(local, "_ensure_feishu_dependencies"),
        patch.object(local.subprocess, "Popen") as popen,
    ):
        with pytest.raises(SystemExit):
            local.main(headless=True)
    kill.assert_not_called()
    popen.assert_not_called()
