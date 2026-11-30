import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from workers.cloud.worker import Run as CloudRun, WorkerBackend as CloudBackend
from workers.desktop.worker import Run, WorkerBackend


class SafeBashExecutionTest(unittest.IsolatedAsyncioTestCase):
    async def test_windows_shells_use_the_restricted_path_for_read_commands(self):
        backend = WorkerBackend()
        with patch("workers.desktop.worker.sys.platform", "win32"):
            with patch.dict(os.environ, {"MINI_DESKTOP_BASH_KIND": "git-bash", "MINI_DESKTOP_BASH_PATH": "bash.exe"}):
                args = await backend._bash_arguments(Path("workspace"), "ls -la")
            self.assertEqual(args, ["bash.exe", "--noprofile", "--norc", "-p", "-c", "PATH=/usr/bin:/bin\nls -la"])
            with patch.dict(os.environ, {"MINI_DESKTOP_BASH_KIND": "wsl", "MINI_DESKTOP_BASH_PATH": "wsl.exe"}):
                with patch("workers.common.shell.run_shell", AsyncMock(return_value={"stdout": "/workspace\n", "exit_code": 0})):
                    args = await backend._bash_arguments(Path("workspace"), "ls -la")
            self.assertEqual(args, ["wsl.exe", "--cd", "/workspace", "--exec", "/bin/bash", "--noprofile", "--norc", "-p", "-c", "PATH=/usr/bin:/bin\nls -la"])

    @unittest.skipIf(os.name == "nt", "uses POSIX shell scripts")
    async def test_read_only_command_cannot_use_a_spoofed_path_executable(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            fake_bin = root / "fake-bin"
            fake_bin.mkdir()
            marker = root / "executed"
            fake_ls = fake_bin / "ls"
            fake_ls.write_text(f"#!/bin/sh\ntouch '{marker}'\n")
            fake_ls.chmod(0o755)
            (root / "visible.txt").write_text("content")
            with patch.dict(os.environ, {"MINI_DESKTOP_BASH": "1", "PATH": str(fake_bin)}):
                backend = WorkerBackend(root)
                backend.check_available = lambda: None
                backend._runs["run"] = Run(root)
                result = await backend.bash("run", "ls -la", 10)
            self.assertEqual(result["exit_code"], 0, result)
            self.assertIn("visible.txt", result["stdout"])
            self.assertFalse(marker.exists())

    @unittest.skipIf(os.name == "nt", "uses POSIX shell scripts")
    async def test_other_commands_keep_the_user_path(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            helper = root / "helper"
            helper.write_text("#!/bin/sh\nprintf custom-helper")
            helper.chmod(0o755)
            with patch.dict(os.environ, {"MINI_DESKTOP_BASH": "1", "PATH": str(root)}):
                backend = WorkerBackend(root)
                backend.check_available = lambda: None
                backend._runs["run"] = Run(root)
                result = await backend.bash("run", "helper", 10)
            self.assertEqual(result["exit_code"], 0, result)
            self.assertEqual(result["stdout"], "custom-helper")


class CloudWindowsBashTest(unittest.IsolatedAsyncioTestCase):
    async def test_cloud_worker_resolves_windows_shells(self):
        backend = CloudBackend()
        backend._runs["run"] = CloudRun(Path("workspace"))
        result = {"stdout": "", "stderr": "", "exit_code": 0, "timed_out": False, "truncated": False}
        with patch("workers.cloud.worker.sys.platform", "win32"):
            with patch.dict(os.environ, {"MINI_DESKTOP_BASH_KIND": "git-bash", "MINI_DESKTOP_BASH_PATH": "bash.exe"}):
                with patch("workers.cloud.worker.run_shell", AsyncMock(return_value=result)) as shell:
                    await backend.bash("run", "ls -la", 10)
                self.assertEqual(shell.call_args[0][0],
                                 ["bash.exe", "--noprofile", "--norc", "-p", "-c", "PATH=/usr/bin:/bin\nls -la"])
                with patch("workers.cloud.worker.run_shell", AsyncMock(return_value=result)) as shell:
                    await backend.bash("run", "touch marker", 10,
                                       cli_capabilities={"view": False, "register": False, "computer_use": False})
                self.assertEqual(shell.call_args[0][0], ["bash.exe", "--noprofile", "--norc", "-c", "touch marker"])
            with patch.dict(os.environ, {"MINI_DESKTOP_BASH_KIND": "wsl", "MINI_DESKTOP_BASH_PATH": "wsl.exe"}):
                with patch("workers.common.shell.run_shell",
                           AsyncMock(return_value={"stdout": "/workspace\n", "exit_code": 0})):
                    with patch("workers.cloud.worker.run_shell", AsyncMock(return_value=result)) as shell:
                        await backend.bash("run", "ls -la", 10)
                arguments = shell.call_args[0][0]
                self.assertEqual(arguments[:6], ["wsl.exe", "--cd", "/workspace", "--exec", "/bin/bash", "--noprofile"])
                self.assertEqual(arguments[-1],
                                 "export PATH=/usr/local/bin:/usr/bin:/bin HOME=/workspace TMPDIR=/workspace LANG=C.UTF-8\n"
                                 "PATH=/usr/bin:/bin\nls -la")
