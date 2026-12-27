"""Share explicitly selected Chrome tabs for the lifetime of one desktop run."""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
from importlib.metadata import PackageNotFoundError, version
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from workers.common.actions import CHROME_ACTIONS, integer_field
from workers.common.browser import BrowserController, BrowserControls
from workers.common.ui_state import label

if TYPE_CHECKING:
    from playwright.async_api import Browser, Page, Playwright

EXTENSION = "https://chromewebstore.google.com/detail/playwright-extension/mmlmfjhmonkocbjadbfplnigmagldckm"


def supported() -> bool:
    try:
        return tuple(map(int, version("playwright").split(".")[:2])) >= (1, 66)
    except (PackageNotFoundError, ValueError):
        return False


def _origin(page: Page) -> str | None:
    if page.is_closed():
        return None
    url = urlsplit(page.url)
    if url.scheme in {"http", "https"} and url.hostname and not (url.username or url.password):
        return f"{url.scheme}://{url.netloc}"
    return None


class SharedChrome:
    def __init__(self):
        self._driver: Playwright | None = None
        self._browser: Browser | None = None
        self._tabs: dict[int, Page] = {}
        self._serial = 0
        self._selected: int | None = None
        self._controls = BrowserControls("c")

    async def disconnect(self) -> None:
        self._tabs.clear()
        self._selected = None
        self._controls.bind(None)
        browser, self._browser = self._browser, None
        driver, self._driver = self._driver, None
        # For a connected browser close() disconnects the transport. Do not
        # close any context or page owned by the user.
        try:
            if browser is not None:
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(browser.close(), 5)
        finally:
            if driver is not None:
                with contextlib.suppress(Exception):
                    await driver.stop()

    async def _connect(self) -> dict:
        from playwright.async_api import async_playwright

        if self._browser and self._browser.is_connected():
            return await self._list()
        await self.disconnect()
        profile = os.getenv("MINI_CHROME_PROFILE", "Default")
        if not re.fullmatch(r"Default|Profile [0-9]+", profile):
            raise ValueError("MINI_CHROME_PROFILE must be Default or Profile N.")
        endpoint = "extension://chrome" + (f"/{profile}" if profile != "Default" else "")
        try:
            self._driver = await async_playwright().start()
            self._browser = await self._driver.chromium.connect_over_cdp(
                endpoint, timeout=90_000, no_defaults=True,
                headers={"x-playwright-extension-client-name": "Mini Harness",
                         "x-playwright-extension-close-tabs-on-disconnect": "false",
                         "x-playwright-extension-tab-group": "false"},
            )
            # Freeze the original selection. Never adopt popups or later tabs.
            for context in self._browser.contexts:
                for page in context.pages:
                    if _origin(page):
                        self._serial += 1
                        self._tabs[self._serial] = page
            if len(self._tabs) == 1:
                self._selected = next(iter(self._tabs))
            listing = await self._list()
            if listing["tabs"]:
                return listing
        except asyncio.CancelledError:
            await self.disconnect()
            raise
        except Exception as error:
            await self.disconnect()
            # Do not forward Playwright logs, local profile paths or transport URLs.
            if "Extension not found" in str(error):
                raise RuntimeError(f"Install Playwright Extension in Chrome ({profile}): {EXTENSION}") from None
            raise RuntimeError("Chrome sharing did not connect. Check Playwright Extension and ask the user "
                               "to select tabs in Chrome. Do not retry automatically.") from None
        await self.disconnect()
        raise ValueError("No shared HTTP(S) tabs. Ask the user to share a web page in Chrome.")

    def _prune(self) -> None:
        self._tabs = {key: page for key, page in self._tabs.items() if _origin(page)}
        if self._selected not in self._tabs:
            self._selected = None
            self._controls.bind(None)

    async def _list(self) -> dict:
        self._prune()
        tabs = []
        for key, page in self._tabs.items():
            try:
                title = label(await page.title())
            except Exception:
                title = ""
            if origin := _origin(page):
                tabs.append({"id": key, "origin": origin, "title": title})
        self._prune()
        return {"ok": True, "tabs": tabs, "selected_tab": self._selected}

    async def execute(self, action: dict) -> dict:
        if action["action"] not in CHROME_ACTIONS or {"url", "path", "selector", "output"} & action.keys():
            raise ValueError("Unsupported shared Chrome operation.")
        name = action["action"].removeprefix("chrome_")
        if name == "disconnect":
            await self.disconnect()
            return {"ok": True, "connected": False}
        if name == "connect":
            return await self._connect()
        if not self._browser or not self._browser.is_connected():
            await self.disconnect()
            raise ValueError("Chrome is not shared. Use harness chrome connect with the user's permission.")
        if name == "tabs":
            return await self._list()
        self._prune()
        if name == "use":
            key = integer_field(action, "tab")
            if key not in self._tabs:
                raise ValueError("Tab unavailable. Check harness chrome tabs and select a shared tab ID.")
            if self._selected != key:
                self._controls.bind(None)
                self._selected = key
            return {"ok": True, "selected_tab": key}
        if self._selected is None:
            raise ValueError("No selected tab. Check harness chrome tabs and use harness chrome use ID.")
        page = self._tabs[self._selected]
        try:
            result = await BrowserController.page_action(page, self._controls, {**action, "action": name})
        except ValueError:
            raise
        except Exception:
            raise RuntimeError("Could not confirm the shared tab operation. Inspect tabs and state before "
                               "retrying. Use a screenshot if controls are unavailable.") from None
        if "url" in result:
            result.pop("url")
            result["origin"] = _origin(page)
            result["title"] = label(result["title"])
        return {"selected_tab": self._selected, **result}
