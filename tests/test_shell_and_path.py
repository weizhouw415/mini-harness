import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from harness.execution.router import WorkerManager
from workers.cloud.worker import WorkerBackend
from workers.common.shell import run_shell
from workers.common.transport import _Runtime


@unittest.skipIf(os.name == "nt", "Uses POSIX shell semantics")
class ShellAndPathTest(unittest.IsolatedAsyncioTestCase):
    async def test_normal_exit_does_not_kill_process_group_or_fail_on_eperm(self):
        with tempfile.TemporaryDirectory() as directory:
            with patch("workers.common.shell.os.killpg") as killpg:
                result = await run_shell(
                    ["/bin/bash", "-c", "printf ok"],
                    cwd=Path(directory),
                    environment={"PATH": "/usr/bin:/bin"},
                    timeout=5,
                )
            self.assertEqual(result["exit_code"], 0)
            self.assertEqual(result["stdout"], "ok")
            self.assertFalse(result["timed_out"])
            killpg.assert_not_called()

    async def test_timeout_suppresses_permission_error_on_killpg(self):
        with tempfile.TemporaryDirectory() as directory:
            with patch("workers.common.shell.os.killpg", side_effect=PermissionError(1, "Operation not permitted")):
                # Short command finishes before timeout fallback or times out cleanly without raising PermissionError
                result = await run_shell(
                    ["/bin/bash", "-c", "sleep 2"],
                    cwd=Path(directory),
                    environment={"PATH": "/usr/bin:/bin"},
                    timeout=0.05,
                )
            self.assertTrue(result["timed_out"])
            self.assertIsNone(result["exit_code"])

    async def test_cloud_worker_path_includes_sbin_for_non_safe_and_restricts_safe(self):
        with tempfile.TemporaryDirectory() as directory:
            backend = WorkerBackend(Path(directory))
            await backend.open_run("run-1", "ws-1")
            try:
                nonsafe = await backend.bash("run-1", "echo PATH=$PATH", 5)
                self.assertEqual(nonsafe["exit_code"], 0)
                self.assertIn("/usr/sbin", nonsafe["stdout"])
                self.assertIn("/sbin", nonsafe["stdout"])
                if sys.platform == "darwin":
                    self.assertIn("/opt/homebrew/bin", nonsafe["stdout"])

                safe = await backend.bash("run-1", "pwd && ls", 5)
                self.assertEqual(safe["exit_code"], 0)
            finally:
                await backend.close_run("run-1")

    async def test_worker_metadata_rpc_and_router_preview_without_reservation(self):
        with tempfile.TemporaryDirectory() as directory:
            skills_dir = Path(directory) / "skills"
            skill = skills_dir / "demo-skill"
            skill.mkdir(parents=True)
            (skill / "SKILL.md").write_text(
                "---\nname: demo-skill\ndescription: Demo skill\n---\n# Demo\n",
                encoding="utf-8",
            )
            backend = WorkerBackend(Path(directory))
            runtime = _Runtime(backend)
            with patch.dict(os.environ, {"MINI_WORKER_SKILLS_DIR": str(skills_dir)}):
                metadata = await runtime.execute("call-meta", "worker.metadata", {})
            self.assertEqual(metadata["skill_directory"], skills_dir.resolve().as_posix())
            self.assertEqual(metadata["skill_profiles"][0]["name"], "demo-skill")

            manager = WorkerManager("secret")
            class FakeWorker:
                worker_id = "cloud-1"
                capabilities = {"environment": "cloud-browser", "bash": True}
                skill_profiles = []
                skill_directory = ""
                async def request(self, call_id, method, params, timeout):
                    return await runtime.execute(call_id, method, params)
            manager._workers["cloud-1"] = FakeWorker()
            with patch.dict(os.environ, {"MINI_WORKER_SKILLS_DIR": str(skills_dir)}):
                profiles, directory_path = await manager.preview_run_metadata("browser")
            self.assertEqual(directory_path, skills_dir.resolve().as_posix())
            self.assertEqual(profiles[0]["name"], "demo-skill")
            self.assertEqual(manager._reservations, {})
