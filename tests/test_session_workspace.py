import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from harness.execution.router import WorkerManager, WorkerUnavailable
from harness.storage.sqlite import RunStore
from workers.common.transport import _Runtime
from workers.cloud.worker import WorkerBackend


class SessionWorkspaceTest(unittest.IsolatedAsyncioTestCase):
    async def test_files_persist_across_runs_and_worker_restart_with_session_affinity(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            store = RunStore(root / "data")
            backend = WorkerBackend(root / "workspaces")
            runtime = _Runtime(backend)
            manager = WorkerManager("secret", workspace_worker=store.workspace_worker,
                                    bind_workspace_worker=store.bind_workspace_worker)

            async def request(call_id, method, params, timeout):
                return await runtime.execute(call_id, method, params)

            worker = SimpleNamespace(worker_id="cloud-1", capabilities=backend.capabilities(), request=request)
            manager._workers[worker.worker_id] = worker
            manager._known_workers[worker.worker_id] = worker.capabilities
            first = store.create("first", None, None)
            await manager.acquire_target("browser", first["id"], first["workspace_id"], on_reserved=lambda _: None)
            result = await manager.bash("cloud-1", first["id"], "write", "printf hello > result.txt", 5)
            self.assertEqual(result["exit_code"], 0)
            await manager.release("cloud-1", first["id"])
            store.transition(first["id"], {"queued"}, "completed")
            await backend.close()

            # A new backend process and manager use the persisted workspace and owner.
            backend = WorkerBackend(root / "workspaces")
            runtime = _Runtime(backend)
            manager = WorkerManager("secret", workspace_worker=store.workspace_worker,
                                    bind_workspace_worker=store.bind_workspace_worker)
            worker.capabilities = backend.capabilities()
            manager._workers[worker.worker_id] = worker
            manager._known_workers[worker.worker_id] = worker.capabilities
            second = store.create("second", first["session_id"], None)
            self.assertEqual(first["workspace_id"], second["workspace_id"])
            await manager.acquire_target("browser", second["id"], second["workspace_id"], on_reserved=lambda _: None)
            result = await manager.bash("cloud-1", second["id"], "read", "cat result.txt", 5)
            self.assertEqual(result["stdout"], "hello")
            await manager.release("cloud-1", second["id"])
            store.transition(second["id"], {"queued"}, "completed")

            third = store.create("new session", None, None)
            self.assertNotEqual(third["workspace_id"], second["workspace_id"])
            await manager.acquire_target("browser", third["id"], third["workspace_id"], on_reserved=lambda _: None)
            result = await manager.bash("cloud-1", third["id"], "check", "test ! -e result.txt", 5)
            self.assertEqual(result["exit_code"], 0)
            await manager.release("cloud-1", third["id"])

            manager._workers.clear()
            with self.assertRaisesRegex(WorkerUnavailable, "cloud-1.*offline"):
                await manager.acquire_target("browser", "fourth", second["workspace_id"], on_reserved=lambda _: None)
            with self.assertRaisesRegex(WorkerUnavailable, "requested worker"):
                await manager.acquire("cloud-2", "fourth", second["workspace_id"])

    async def test_missing_existing_workspace_does_not_silently_create_empty_one(self):
        with tempfile.TemporaryDirectory() as temporary:
            backend = WorkerBackend(Path(temporary))
            with self.assertRaisesRegex(ValueError, "workspace is unavailable"):
                await backend.open_run("run", "existing", must_exist=True)
            self.assertFalse((Path(temporary) / "existing").exists())


if __name__ == "__main__":
    unittest.main()
