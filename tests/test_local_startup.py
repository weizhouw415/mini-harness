import os
import stat
from pathlib import Path
from unittest.mock import patch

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
