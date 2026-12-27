"""Run private Chromium sessions and page-scoped actions for authorized tabs."""

from __future__ import annotations

import asyncio
import contextlib
import os
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from workers.common.actions import GUI_ACTIONS, STATE_ACTIONS, point_fields, scroll_deltas, text_field
from workers.common.ui_state import STALE, Controls, label

if TYPE_CHECKING:
    from playwright.async_api import Browser, BrowserContext, Page, Playwright


BROWSER_ACTIONS = (*GUI_ACTIONS, *STATE_ACTIONS, "observe", "navigate", "press", "download", "upload")
VIEWPORT = {"width": 1280, "height": 720}
CLICK_OPTIONS = {"double_click": {"click_count": 2}, "right_click": {"button": "right"}}
EDITABLE_ROLES = {"textbox", "searchbox", "combobox", "spinbutton"}
CONTROL_ROLES = EDITABLE_ROLES | {
    "button", "checkbox", "link", "menuitem", "menuitemcheckbox", "menuitemradio", "option",
    "radio", "switch", "tab", "treeitem", "slider", "listbox",
}


class BrowserControls(Controls):
    """Invalidate references even on a reload to the very same URL."""

    _page: Page | None = None
    document = 0

    def bind(self, page: Page | None) -> None:
        if self._page is page:
            return
        if self._page is not None:
            self._page.remove_listener("framenavigated", self._navigated)
        self.reset()
        self._page = page
        if page is not None:
            page.on("framenavigated", self._navigated)

    def _navigated(self, frame) -> None:
        if self._page is not None and frame == self._page.main_frame:
            self.document += 1
            self.reset()


@dataclass
class BrowserSession:
    context: BrowserContext | None = None
    page: Page | None = None
    controls: BrowserControls = field(default_factory=lambda: BrowserControls("b"))


async def _accessible_rows(page: Page):
    # Never serialize the raw tree. Playwright includes *unmasked* input values
    # in text and frame URLs in baseURI. Only project explicit display fields.
    nodes = await page.aria_snapshot_json(mode="ai", timeout=5000)
    pending = [(node, 1) for node in reversed(nodes)]
    rows = [("RootWebArea", None)]
    while pending:
        node, depth = pending.pop()
        role = node["role"]
        editable = role in EDITABLE_ROLES
        name = node.get("name", "")
        if not name and not editable:
            name = node.get("text", "")
        target = None
        if (node.get("ref") and not node.get("disabled") and
                (role in CONTROL_ROLES or node.get("cursor") == "pointer")):
            target = (page, page.url, node["ref"], role, name)
        flags = [key for key in ("disabled", "checked", "selected", "expanded", "pressed", "required", "invalid")
                 if node.get(key) is True]
        if node.get("active"):
            flags.append("focused")
        if node.get("checked") == "mixed":
            flags.append("mixed")
        if role != "generic" or name or target:
            text = " ".join(filter(None, (role, label(name), *flags)))
            rows.append(("  " * min(depth, 32) + text, target))
            depth += 1
        if not editable:
            pending.extend((child, depth) for child in reversed(node.get("children", [])))
    return rows


async def _act_on_control(page: Page, target: tuple, action: dict) -> dict:
    original, url, ref, role, name = target
    if page is not original or page.url != url:
        raise ValueError(STALE)
    if action["action"] == "fill" and role not in EDITABLE_ROLES:
        raise ValueError("Choose an editable control from state")
    # A new element with the same name has a different Playwright ref. Recheck
    # identity, then hold that exact node through input even for duplicate names.
    if not any(current == target for _, current in await _accessible_rows(page)):
        raise ValueError(STALE)
    element = await page.get_by_ref(ref).element_handle(timeout=2000)
    try:
        result = {"ok": True, "control": f"{role} {label(name)}"}
        if action["action"] == "fill":
            value = text_field(action, "text", allow_empty=True, limit=4096)
            await element.fill(value, timeout=2000)
            try:
                result["value_matches"] = await element.evaluate(
                    "(el, expected) => (el.value ?? el.innerText) === expected", value)
            except Exception:
                result["observation_error"] = "Field could not be checked after filling."
        else:
            await element.click(timeout=2000)
        return result
    finally:
        with contextlib.suppress(Exception):
            await element.dispose()


class BrowserController:
    def __init__(self, executable_path: str | None, *, chromium_sandbox: bool):
        self.executable_path = executable_path
        self.chromium_sandbox = chromium_sandbox
        self._playwright: Playwright | None = None
        self._browser: Browser | None = None

    async def _get_page(self, session: BrowserSession) -> Page:
        if self._browser is None or not self._browser.is_connected():
            from playwright.async_api import async_playwright

            if self._playwright is None:
                self._playwright = await async_playwright().start()
            environment = {
                name: value for name, value in os.environ.items()
                if not name.upper().startswith(("HARNESS_", "MINI_"))
            }
            self._browser = await self._playwright.chromium.launch(
                headless=True, chromium_sandbox=self.chromium_sandbox,
                executable_path=self.executable_path, env=environment,
            )
        if session.context is None or session.context.browser is not self._browser:
            session.page = None
            session.context = await self._browser.new_context(
                viewport=VIEWPORT, accept_downloads=True, device_scale_factor=1,
            )
            session.context.set_default_timeout(15_000)
            session.context.set_default_navigation_timeout(25_000)
        if session.page is None or session.page.is_closed():
            session.page = await session.context.new_page()
        return session.page

    @staticmethod
    def _workspace_path(workspace: Path, path: str) -> Path:
        resolved = (workspace / path).resolve()
        if resolved == workspace or not resolved.is_relative_to(workspace):
            raise ValueError("File path must be inside the run workspace")
        return resolved

    @staticmethod
    async def _click(page: Page, action: dict) -> None:
        options = CLICK_OPTIONS.get(action["action"], {})
        if "selector" in action:
            await page.locator(text_field(action, "selector")).click(**options)
        else:
            await page.mouse.click(*point_fields(action), **options)

    @staticmethod
    async def _drag(page: Page, action: dict) -> None:
        start = point_fields(action)
        end = point_fields(action, "end_x", "end_y")
        await page.mouse.move(*start)
        await page.mouse.down()
        try:
            await page.mouse.move(*end, steps=10)
        finally:
            await page.mouse.up()

    async def _download(self, workspace: Path, page: Page, action: dict) -> dict:
        destination = self._workspace_path(workspace, text_field(action, "path")) if "path" in action else None
        async with page.expect_download() as download_event:
            await self._click(page, action)
        download = await download_event.value
        if destination is None:
            destination = self._workspace_path(workspace, Path(download.suggested_filename).name)
        destination.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(prefix=".download-", dir=destination.parent, delete=False) as file:
            temporary = Path(file.name)
        try:
            await download.save_as(temporary)
            temporary.replace(destination)
        finally:
            temporary.unlink(missing_ok=True)
        return {"path": destination.relative_to(workspace).as_posix(), "size": destination.stat().st_size}

    async def computer(self, session: BrowserSession, workspace: Path, action: dict) -> dict:
        if action.get("target", "browser") != "browser":
            raise ValueError("This browser only accepts browser computer actions")
        name = text_field(action, "action", limit=40)
        if name not in BROWSER_ACTIONS and name != "screen_info":
            raise ValueError(f"Unsupported browser action: {name}")
        if name == "screen_info":
            return {"target": "browser", **VIEWPORT}
        page = await self._get_page(session)
        if name in {"navigate", "download", "upload"}:
            session.controls.consume(action)
        else:
            return await self.page_action(page, session.controls, action)
        if name == "navigate":
            address = text_field(action, "url")
            url = urlsplit(address)
            if url.scheme not in {"http", "https"} or not url.hostname:
                raise ValueError("URL must use HTTP or HTTPS")
            response = await page.goto(address, wait_until="domcontentloaded")
            return {"url": page.url, "status": response.status if response else None}
        if name == "download":
            return await self._download(workspace, page, action)
        path = self._workspace_path(workspace, text_field(action, "path"))
        if not path.is_file():
            raise ValueError("Upload source must be a file in the run workspace")
        await page.locator(text_field(action, "selector")).set_input_files(path)
        return {"path": path.relative_to(workspace).as_posix(), "size": path.stat().st_size}

    @classmethod
    async def page_action(cls, page: Page, controls: BrowserControls, action: dict) -> dict:
        """Operate one already-selected page. No workspace or browser lifecycle access."""
        name = action["action"]
        target = controls.consume(action)
        if name == "state":
            controls.bind(page)
            url, document = page.url, controls.document
            rows = await _accessible_rows(page)
            title = await page.title()
            if page.url != url or document != controls.document:
                raise ValueError(STALE)
            return {"url": url, "title": title,
                    **controls.describe(rows, scope=(page, url, document), full=action.get("full", False))}
        if name in {"click_ref", "fill"}:
            return await _act_on_control(page, target, action)
        if name in {"screenshot", "observe", "screen_info"}:
            viewport = page.viewport_size or await page.evaluate("({width: innerWidth, height: innerHeight})")
            if name == "screen_info":
                return viewport
            return {
                "image": await page.screenshot(type="png", timeout=15_000, scale="css"),
                "mime_type": "image/png", "width": viewport["width"], "height": viewport["height"],
                "url": page.url, "title": await page.title(),
            }
        if name in {"click", "double_click", "right_click"}:
            await cls._click(page, action)
        elif name == "move":
            await page.mouse.move(*point_fields(action))
        elif name == "drag":
            await cls._drag(page, action)
        elif name == "type":
            value = text_field(action, "text", allow_empty=True, limit=100_000)
            if "selector" in action:
                await page.locator(text_field(action, "selector")).fill(value)
            else:
                await page.keyboard.insert_text(value)
        elif name == "scroll":
            dx, dy = scroll_deltas(action)
            if "x" in action or "y" in action:
                await page.mouse.move(*point_fields(action))
            await page.mouse.wheel(dx, dy)
        elif name in {"key", "press"}:
            key = text_field(action, "key", limit=80)
            if "selector" in action:
                await page.locator(text_field(action, "selector")).press(key)
            else:
                await page.keyboard.press(key)
        else:
            raise ValueError(f"Unsupported page action: {name}")
        return {"ok": True}

    async def frame(self, session: BrowserSession) -> dict:
        page = session.page
        if page is None or page.is_closed():
            return {}
        return {"image": await page.screenshot(type="jpeg", quality=75, timeout=3_000), "mime_type": "image/jpeg"}

    @staticmethod
    @contextlib.asynccontextmanager
    async def screencast(page: Page):
        from playwright.async_api import Error

        cdp = await page.context.new_cdp_session(page)
        frames: asyncio.Queue[str] = asyncio.Queue(maxsize=1)

        async def receive(frame: dict) -> None:
            if frames.full():
                frames.get_nowait()
            frames.put_nowait(frame["data"])
            with contextlib.suppress(Error):
                await cdp.send("Page.screencastFrameAck", {"sessionId": frame["sessionId"]})

        cdp.on("Page.screencastFrame", receive)
        try:
            await cdp.send("Page.startScreencast", {"format": "jpeg", "quality": 72, "maxWidth": 1280, "maxHeight": 720})
            yield frames
        finally:
            with contextlib.suppress(Error):
                await cdp.detach()

    @staticmethod
    async def close_session(session: BrowserSession) -> None:
        session.controls.bind(None)
        context, session.context = session.context, None
        session.page = None
        if context is not None:
            with contextlib.suppress(Exception):
                await context.close()

    async def close(self) -> None:
        try:
            browser, self._browser = self._browser, None
            if browser is not None:
                await browser.close()
        finally:
            playwright, self._playwright = self._playwright, None
            if playwright is not None:
                await playwright.stop()
