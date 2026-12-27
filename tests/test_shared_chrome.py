import asyncio
import json
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from harness.core.agent import Agent
from harness.execution.computer_cli import parse_computer_command
from workers.common.actions import CHROME_ACTIONS
from workers.desktop.chrome import SharedChrome
from workers.desktop.worker import WorkerBackend


def command(text):
    return parse_computer_command("harness chrome " + text)


class SharedChromeTest(unittest.IsolatedAsyncioTestCase):
    async def test_routed_agent_returns_compact_stdout_and_recoverable_trace(self):
        agent = SimpleNamespace(workers=Mock(computer_cli=AsyncMock(return_value={
            "state": "large full snapshot", "state_base": "a", "state_id": "b", "state_diff": "",
        })))
        agent._arguments = lambda _: {"command": "harness chrome use 3 --state", "timeout": 120}
        agent._validate_computer = Agent._validate_computer
        event = Agent._dispatch_event(agent, {"call_id": "op", "name": "bash"}, None, {},
                                      {"computer_use": True}, route_by_tool=True)
        self.assertEqual(event["tool"], "computer_use")
        self.assertEqual(event["arguments"], {"action": "chrome_use", "target": "desktop",
                                              "tab": 3, "return_state": True})
        result = await Agent._computer_cli(agent, "desktop", "run", event, {"computer_cli": True})
        self.assertEqual(result["state"], "large full snapshot")
        self.assertEqual(json.loads(result["stdout"]), {"state_base": "a", "state_id": "b", "state_diff": ""})

    def test_scoped_cli_and_approval_routing(self):
        caps = {"computer": True, "computer_cli": True, "computer_targets": {"desktop": list(CHROME_ACTIONS)}}
        for text in ("connect", "disconnect", "tabs", "use 2 --state", "click --ref c42 --state",
                     "fill --ref c1 '小明'", "state --full", "screen-info", "key Tab --observe"):
            action = Agent._route_computer(Agent._validate_computer(command(text).action), caps)
            self.assertEqual(action["target"], "desktop")
            self.assertTrue(action["action"].startswith("chrome_"))
        for bad in ("connect http://localhost", "tabs --state", "connect --target browser", "use -1",
                    "use 0", "type x --full", "click --ref b1", "click --selector body", "apps",
                    "connect --observe", "navigate https://example.org", "upload --selector input data",
                    "disconnect; echo nope", "screenshot --output file.png"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                command(bad)
        caps["computer_targets"]["desktop"] = ["state", "click"]
        with self.assertRaisesRegex(ValueError, "No action taken"):
            Agent._route_computer(command("click 1 2 --state").action, caps)
        with self.assertRaisesRegex(ValueError, "unavailable"):
            Agent._route_computer(command("connect").action, caps)
        with self.assertRaisesRegex(ValueError, "disabled"):
            Agent._dispatch_event(SimpleNamespace(_arguments=lambda _: {"command": "harness chrome connect"}),
                                  {"call_id": "c", "name": "bash"}, None, caps, {"computer_use": False})

    async def test_consent_failure_cleanup_and_scope(self):
        driver = Mock(stop=AsyncMock())
        connect = driver.chromium.connect_over_cdp = AsyncMock()
        fake = SimpleNamespace(async_playwright=lambda: SimpleNamespace(start=AsyncMock(return_value=driver)))
        self.enterContext(patch.dict(sys.modules, {"playwright.async_api": fake}))
        self.enterContext(patch.dict(os.environ, MINI_CHROME_PROFILE="Profile 2"))
        shared = SharedChrome()
        self.addAsyncCleanup(shared.disconnect)
        connect.side_effect = RuntimeError("denied ws://private-address")
        with self.assertRaisesRegex(RuntimeError, "did not connect") as exc:
            await shared.execute(command("connect").action)
        self.assertNotIn("private-address", str(exc.exception))
        self.assertEqual(connect.await_args.args, ("extension://chrome/Profile 2",))
        self.assertNotIn("x-playwright-extension-token", connect.await_args.kwargs["headers"])
        driver.stop.assert_awaited_once()
        connect.side_effect = asyncio.CancelledError
        with self.assertRaises(asyncio.CancelledError):
            await shared.execute(command("connect").action)
        self.assertEqual(driver.stop.await_count, 2)
        connect.side_effect = None
        pages = [Mock(url=url, is_closed=Mock(return_value=False), title=AsyncMock(return_value="Hello"))
                 for url in ("chrome://settings", "file:///tmp/a", "https://test.invalid/?s=private")]
        browser = Mock(contexts=[SimpleNamespace(pages=pages)], close=AsyncMock())
        connect.return_value = browser
        tabs = await shared.execute(command("connect").action)
        self.assertEqual(tabs["selected_tab"], 1)
        self.assertEqual(tabs["tabs"], [{"id": 1, "title": "Hello", "origin": "https://test.invalid"}])
        pages[-1].url = "chrome://settings"
        with self.assertRaisesRegex(ValueError, "No selected"):
            await shared.execute(command("state").action)
        await shared.disconnect()
        browser.close.assert_awaited_once()
        for page in pages:
            page.close.assert_not_called()

    async def test_two_existing_tabs_with_real_chromium_and_isolated_profile(self):
        executable = os.getenv("MINI_CLOUD_BROWSER_EXECUTABLE")
        if not executable:
            self.skipTest("Set MINI_CLOUD_BROWSER_EXECUTABLE to run the local Chromium fixture")
        from playwright.async_api import BrowserType, async_playwright

        # Owner and Mini Harness use independent drivers. Only replace the
        # extension handshake with a connection to this disposable test profile.
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        owner = await self.enterAsyncContext(async_playwright())
        profile = root / "profile"
        context = await owner.chromium.launch_persistent_context(
            profile, executable_path=executable, headless=True, args=["--remote-debugging-port=0"])
        self.addAsyncCleanup(context.close)
        port = int((profile / "DevToolsActivePort").read_text().splitlines()[0])
        template = """<title>{}</title><main><h1>Test form</h1><input aria-label="Name">
            <button onclick="this.textContent='Done'">Save</button></main>"""
        await context.route("**/*", lambda route: route.fulfill(
            content_type="text/html", body=template.format(route.request.url.split("/")[-1].split("?")[0])))
        first, second = context.pages[0], await context.new_page()
        await first.goto("https://fixture.invalid/one?test=private")
        await second.goto("https://fixture.invalid/two")
        original = BrowserType.connect_over_cdp

        async def attach(driver, endpoint, **options):
            self.assertEqual(endpoint, "extension://chrome")
            self.assertTrue(options["no_defaults"])
            self.assertEqual(options["headers"]["x-playwright-extension-close-tabs-on-disconnect"], "false")
            return await original(driver, f"http://127.0.0.1:{port}", no_defaults=True)

        self.enterContext(patch.object(BrowserType, "connect_over_cdp", attach))
        self.enterContext(patch.dict(os.environ, MINI_DESKTOP_CONTROL="1", MINI_CHROME_PROFILE="Default",
                                     MINI_DESKTOP_PAUSE_FILE=str(root / "pause")))
        self.enterContext(patch.object(WorkerBackend, "environment", "macos-desktop"))
        worker = WorkerBackend(root / "workspaces")
        self.addAsyncCleanup(worker.close)
        await worker.open_run("test", "test")

        async def run(text):
            parsed = command(text)
            routed = Agent._route_computer(Agent._validate_computer(parsed.action), worker.capabilities())
            return await worker.computer_cli("test", routed, observe=parsed.observe, output=None)

        with self.assertRaisesRegex(ValueError, "not shared"):
            await run("state")
        listing = await run("connect")
        tabs = {t["title"]: t["id"] for t in listing["tabs"]}
        self.assertEqual(set(tabs), {"one", "two"})
        self.assertNotIn("private", str(listing))
        self.assertIsNone(listing["selected_tab"])
        with self.assertRaisesRegex(ValueError, "No selected"):
            await run("state")
        third = await context.new_page()
        await third.goto("https://fixture.invalid/three")
        self.assertEqual(len((await run("tabs"))["tabs"]), 2)
        state = await run(f"use {tabs['one']} --state")
        self.assertNotIn("private", str(state))
        field = re.search(r"\[(c\d+)\] textbox Name", state["state"])[1]
        result = await run(f"fill --ref {field} '小明' --state")
        self.assertTrue(result["value_matches"])
        self.assertEqual(await first.locator("input").input_value(), "小明")
        self.assertEqual(await second.locator("input").input_value(), "")
        self.assertEqual((await run("state"))["state_diff"], "")
        self.assertIn("image", await run("state --observe"))
        other = await run(f"use {tabs['two']} --state")
        self.assertNotIn("state_diff", other)
        with self.assertRaisesRegex(ValueError, "stale"):
            await run(f"fill --ref {field} 'wrong'")
        button = re.search(r"\[(c\d+)\] button Save", (await run("state"))["state"])[1]
        self.assertIn("Done", (await run(f"click --ref {button} --state"))["state"])
        await second.close()
        self.assertIsNone((await run("tabs"))["selected_tab"])
        with self.assertRaisesRegex(ValueError, "No selected"):
            await run("key Enter")
        worker.pause()
        with self.assertRaises(PermissionError):
            await run("tabs")
        await run("disconnect")
        worker.resume()
        self.assertEqual(await first.locator("input").input_value(), "小明")
        self.assertFalse(third.is_closed())
        await run("connect")
        await worker.close_run("test")
        self.assertEqual(await first.title(), "one")
        self.assertEqual(await third.title(), "three")
