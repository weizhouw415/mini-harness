"""Exercise document editing against an isolated local server when Chromium is available."""

import asyncio
import os
import shutil
import socket
from pathlib import Path

import pytest
import uvicorn

from harness.api.server import create_app
from harness.config import Settings


@pytest.mark.asyncio
async def test_memory_document_editor(tmp_path):
    chromium = pytest.importorskip("playwright.async_api")
    expect = chromium.expect
    executable = os.getenv("MINI_CLOUD_BROWSER_EXECUTABLE") or shutil.which("chromium")
    async with chromium.async_playwright() as playwright:
        if not executable and not Path(playwright.chromium.executable_path).is_file():
            pytest.skip("Chromium is unavailable")
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
        except PermissionError:
            listener.close()
            pytest.skip("Loopback sockets are disabled")
        settings = Settings(data_dir=tmp_path, api_token="token", worker_secret="secret", model="fixture",
                            llm_api_key="fixture")
        app = create_app(settings, local_ui=True)
        workspace = tmp_path / "workspace"
        (workspace / "memory").mkdir(exist_ok=True)
        (workspace / "memory/2026-04-18.md").write_text("今日记录", encoding="utf-8")
        server = uvicorn.Server(uvicorn.Config(app, log_level="error", lifespan="off"))
        task = asyncio.create_task(server.serve(sockets=[listener]))
        browser = None
        try:
            async with asyncio.timeout(10):
                while not server.started:
                    await asyncio.sleep(0.05)
            browser = await playwright.chromium.launch(executable_path=executable, headless=True)
            page = await browser.new_page()
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.on("dialog", lambda dialog: dialog.accept())
            await page.goto(f"http://127.0.0.1:{listener.getsockname()[1]}/")
            await page.locator("#settings").click()
            await page.locator("#tab-memory").click()
            await page.locator("#open-memory-documents").click()
            files = page.locator("#memory-document-name")
            versions = page.locator("#memory-document-version")
            editor = page.locator("#memory-document-content")
            save = page.locator("#memory-document-save")
            await files.select_option("USER.md")
            await expect(editor).to_be_editable()
            original = await editor.input_value()
            await editor.fill("字" * 22000)
            await expect(save).to_be_disabled()
            await editor.fill("密码：example")
            await save.click()
            await expect(page.locator("#memory-document-status")).to_contain_text("密码或密钥")
            await editor.fill("## 用户画像\n\n- 喜欢简洁回答")
            await page.locator("#memory-document-preview").click()
            await expect(page.locator("#memory-document-rendered li")).to_have_text("喜欢简洁回答")
            await save.click()
            await expect(versions).to_have_value("2")
            await versions.select_option("1")
            await expect(editor).to_have_value(original)
            await expect(editor).not_to_be_editable()
            await save.click()
            await expect(versions).to_have_value("3")
            await editor.fill("新内容")
            await save.click()
            await expect(versions).to_have_value("4")
            await page.locator("#memory-document-reset").click()
            await expect(editor).to_have_value(original)
            await editor.fill("我的草稿")
            (workspace / "USER.md").write_text("外部更新", encoding="utf-8")
            await save.click()
            await expect(page.locator("#memory-document-status")).to_contain_text("其他位置更新")
            await expect(editor).to_have_value("我的草稿")
            await page.locator("#memory-document-refresh").click()
            await expect(editor).to_have_value("外部更新")
            await files.select_option("memory/2026-04-18.md")
            await expect(editor).to_have_value("今日记录")
            await page.set_viewport_size({"width": 390, "height": 844})
            dialog = page.locator("#memory-documents")
            assert await dialog.evaluate("node => node.scrollWidth <= node.clientWidth")
            await page.keyboard.press("Escape")
            await expect(dialog).not_to_be_visible()
            await expect(page.locator("#model-dialog")).to_be_visible()
            assert not errors
        finally:
            if browser:
                await browser.close()
            server.should_exit = True
            await task
            listener.close()
