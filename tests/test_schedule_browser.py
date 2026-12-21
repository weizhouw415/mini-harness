"""Exercise schedule management in a real browser when Chromium is available."""

import asyncio
import json
import os
import shutil
import socket
import sys
from pathlib import Path

import pytest
import uvicorn

from harness.api.server import create_app
from harness.config import Settings
from tests.test_capability_runs import RecordingWorker
from tests.test_schedules import CommandModel


class BrowserTestWorkers(RecordingWorker):
    def list_workers(self):
        return []


@pytest.mark.asyncio
async def test_schedule_web_workflow(tmp_path):
    playwright_module = pytest.importorskip("playwright.async_api")
    executable = os.getenv("MINI_CLOUD_BROWSER_EXECUTABLE") or shutil.which("chromium")
    async with playwright_module.async_playwright() as playwright:
        if not executable and not Path(playwright.chromium.executable_path).is_file():
            pytest.skip("Chromium is unavailable")
        try:
            listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            listener.bind(("127.0.0.1", 0))
            listener.listen()
        except PermissionError:
            pytest.skip("Loopback sockets are disabled")
        app = create_app(Settings(data_dir=tmp_path, api_token="token", model="fixture", llm_api_key="fixture"), local_ui=True,
                         worker_manager=BrowserTestWorkers(), llm=CommandModel("harness schedule list"))
        server = uvicorn.Server(uvicorn.Config(app, log_level="error", lifespan="on"))
        task = asyncio.create_task(server.serve(sockets=[listener]))
        browser = None
        try:
            async with asyncio.timeout(10):
                while not server.started:
                    await asyncio.sleep(0.05)
            browser = await playwright.chromium.launch(executable_path=executable, headless=True)
            page = await browser.new_page(viewport={"width": 1280, "height": 850})
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            await page.goto(f"http://127.0.0.1:{listener.getsockname()[1]}/")
            configured = await page.evaluate("""async () => {
              const response = await fetch('/v1/settings/feishu', {method: 'PUT',
                headers: {'Content-Type': 'application/json', 'X-Harness-UI': '1'},
                body: JSON.stringify({enabled: false, app_id: 'cli_ui_test', app_secret: 'fixture',
                                      allowed_open_ids: ['ou_ui_test']})});
              return response.status;
            }""")
            assert configured == 200
            await page.locator("#open-schedules").click()
            await page.get_by_role("button", name="新建任务").click()
            await page.locator("#schedule-name").fill("每日巡检")
            await page.locator("#schedule-task").fill("检查服务状态")
            await page.locator("#schedule-delivery").select_option("feishu")
            assert await page.locator("#schedule-recipient").input_value() == "ou_ui_test"
            await page.get_by_role("button", name="预览时间").click()
            await page.get_by_text("未来执行时间").wait_for()
            await page.locator("#schedule-form").get_by_role("button", name="保存").click()
            await page.get_by_text("每日巡检 · 已启用").wait_for()
            await page.get_by_text("每天 09:00 · Asia/Shanghai").wait_for()
            await page.get_by_text("发送到飞书 · ou_ui_test").wait_for()
            process = await asyncio.create_subprocess_exec(
                sys.executable, "-m", "harness.cli", "--url", f"http://127.0.0.1:{listener.getsockname()[1]}",
                "schedule", "list", env={**os.environ, "HARNESS_API_TOKEN": "token"}, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=10)
            assert process.returncode == 0, stderr.decode()
            assert json.loads(stdout)[0]["name"] == "每日巡检"
            if screenshot := os.getenv("SCHEDULE_SCREENSHOT"):
                await page.screenshot(path=screenshot)
            await page.set_viewport_size({"width": 390, "height": 844})
            assert (await page.locator("#schedule-dialog").bounding_box())["width"] <= 390
            if screenshot:
                await page.screenshot(path=screenshot.replace(".png", "-mobile.png"))
            await page.set_viewport_size({"width": 1280, "height": 850})
            await page.get_by_role("button", name="暂停", exact=True).click()
            await page.get_by_text("每日巡检 · 已暂停").wait_for()
            await page.get_by_role("button", name="恢复", exact=True).click()
            await page.get_by_text("每日巡检 · 已启用").wait_for()
            await page.get_by_role("button", name="编辑", exact=True).click()
            await page.locator("#schedule-name").fill("每日巡检更新")
            await page.locator("#schedule-form").get_by_role("button", name="保存").click()
            await page.get_by_text("每日巡检更新 · 已启用").wait_for()
            await page.get_by_role("button", name="立即执行").click()
            await page.get_by_role("button", name="查看记录").click()
            await page.get_by_text("手动执行").wait_for()
            await page.get_by_role("button", name="打开对话").click()
            assert not await page.locator("#schedule-dialog").is_visible()
            assert not errors
        finally:
            if browser:
                await browser.close()
            server.should_exit = True
            await task
            listener.close()
