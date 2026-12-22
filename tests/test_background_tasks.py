import asyncio
import json
import os
import tempfile
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest

from harness.api.server import create_app
from harness.config import Settings
from harness.tasks.commands import is_task_command, run_task_command
from workers.cloud.worker import WorkerBackend
from workers.common.shell import pid_alive
from workers.common.transport import _Runtime


@pytest.mark.skipif(os.name == "nt", reason="Uses POSIX shell")
@pytest.mark.asyncio
async def test_background_task_lifecycle_logs_kill_and_assets(tmp_path):
    app = create_app(Settings(data_dir=tmp_path, api_token="token", worker_secret="secret"))
    backend = WorkerBackend(tmp_path / "worker")
    runtime = _Runtime(backend)
    await runtime.execute("open", "run.open", {"run_id": "run-1", "workspace_id": "ws-1"})

    async def fake_task_rpc(worker_id, method, params):
        return await runtime.execute("rpc-" + method, method, params)

    app.state.tasks.workers = type("W", (), {"task_rpc": staticmethod(fake_task_rpc)})()
    try:
        # Quick command completes within wait_seconds
        quick = await runtime.execute("t-quick", "task.start", {
            "run_id": "run-1", "task_id": "bg-quick", "command": "printf hello-fast",
            "wait_seconds": 5, "daemon": False,
        })
        assert quick["status"] == "exited"
        assert quick["exit_code"] == 0
        assert "hello-fast" in quick["stdout"]

        # Daemon task detaches immediately and stays alive across reconcile_on_startup
        daemon = await runtime.execute("t-daemon", "task.start", {
            "run_id": "run-1", "task_id": "bg-daemon", "command": "echo boot-ok; sleep 30",
            "wait_seconds": 0, "daemon": True,
        })
        assert daemon["status"] == "running"
        assert pid_alive(daemon["pid"])
        parent_run = app.state.store.create("start service", None, None, "auto")
        app.state.tasks.record(
            task_id="bg-daemon", session_id=parent_run["session_id"], run_id=parent_run["id"],
            worker_id="cloud", command="echo boot-ok; sleep 30",
            pid=daemon["pid"], log_path=daemon["log_path"], is_daemon=True, status="running",
        )
        await app.state.tasks.reconcile_on_startup()
        assert app.state.tasks.get("bg-daemon")["status"] == "running"

        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver",
            headers={"Authorization": "Bearer token"},
        ) as client:
            assert (await client.get("/ui/tasks.js")).status_code == 200
            assert (await client.get("/ui/tasks.css")).status_code == 200
            items = (await client.get("/v1/tasks")).raise_for_status().json()
            assert len(items) == 1
            assert items[0]["id"] == "bg-daemon"
            assert items[0]["is_daemon"] is True

            await asyncio.sleep(0.2)
            logs = (await client.get("/v1/tasks/bg-daemon/logs?tail=50")).raise_for_status().json()
            assert "boot-ok" in logs["output"]

            # CLI command works without approval
            assert is_task_command("harness task list")
            cli_res = await run_task_command(app.state.tasks, "harness task status bg-daemon")
            assert cli_res["exit_code"] == 0
            assert json.loads(cli_res["stdout"])["id"] == "bg-daemon"

            killed = (await client.post("/v1/tasks/bg-daemon/kill")).raise_for_status().json()
            assert killed["status"] == "killed"
    finally:
        await runtime.execute("close", "run.close", {"run_id": "run-1"})


@pytest.mark.skipif(os.name == "nt", reason="Uses POSIX shell")
@pytest.mark.asyncio
async def test_non_daemon_completion_wakes_agent(tmp_path):
    woken = []

    class FakeAgent:
        def schedule(self, run_id):
            woken.append(run_id)
        async def stop(self):
            pass

    app = create_app(Settings(data_dir=tmp_path, api_token="token", worker_secret="secret"))
    app.state.tasks.agent = FakeAgent()
    backend = WorkerBackend(tmp_path / "worker")
    runtime = _Runtime(backend)
    await runtime.execute("open", "run.open", {"run_id": "run-2", "workspace_id": "ws-2"})

    async def fake_task_rpc(worker_id, method, params):
        return await runtime.execute("rpc-" + method, method, params)

    app.state.tasks.workers = type("W", (), {"task_rpc": staticmethod(fake_task_rpc)})()
    try:
        started = await runtime.execute("t-slow", "task.start", {
            "run_id": "run-2", "task_id": "bg-slow", "command": "sleep 0.2; echo all-done",
            "wait_seconds": 0, "daemon": False,
        })
        assert started["status"] == "running"
        parent_run = app.state.store.create("run build", None, None, "auto")
        app.state.store.transition(parent_run["id"], {"queued"}, "completed", output="Started in background")
        app.state.tasks.record(
            task_id="bg-slow", session_id=parent_run["session_id"], run_id=parent_run["id"],
            worker_id="cloud", command="sleep 0.2; echo all-done",
            pid=started["pid"], log_path=started["log_path"], is_daemon=False, status="running",
        )
        await asyncio.sleep(0.5)
        finished = await app.state.tasks.poll_once()
        assert finished == 1
        task = app.state.tasks.get("bg-slow")
        assert task["status"] == "completed"
        assert task["exit_code"] == 0
        assert task["notified"] is True
        assert len(woken) == 1
        followup = app.state.store.get(woken[0])
        assert followup["session_id"] == parent_run["session_id"]
        assert "all-done" in followup["task"]
    finally:
        await runtime.execute("close", "run.close", {"run_id": "run-2"})
