import json
import os
import re
import sys
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call, patch

from harness.core.agent import Agent
from harness.core.approval import decide_approval
from harness.core.context import build_messages
from harness.core.environment import execution_context
from harness.execution.computer_cli import parse_computer_command
from harness.memory.working import working_checkpoint
from workers.common.browser import BrowserController, BrowserSession
from workers.common.computer_cli import run_computer_cli
from workers.common.ui_state import Controls, MAX_DELTAS, MAX_STATE_CHARS
from workers.desktop import macos
from workers.desktop.worker import Run, WorkerBackend


class ControlCommandsTest(unittest.TestCase):
    def test_parser_and_approval(self):
        self.assertEqual(parse_computer_command("harness computer open-app '飞书' --state").action,
                         {"action": "open_app", "app": "飞书", "target": "desktop", "return_state": True})
        self.assertEqual(parse_computer_command("harness browser click --ref b1 --observe").action,
                         {"action": "click_ref", "ref": "b1", "target": "browser"})
        self.assertEqual(parse_computer_command("harness computer state --observe").action, {"action": "state"})
        action = parse_computer_command("harness computer fill --ref m2 '文档 a.pptx' --state").action
        self.assertEqual(action, {"action": "fill", "ref": "m2", "text": "文档 a.pptx", "return_state": True})
        caps = {"environment": "macos-desktop", "computer_cli": True, "computer": True,
                "computer_targets": {"desktop": ["fill", "state"]}}
        routed = Agent._route_computer(Agent._validate_computer(action), caps)
        self.assertEqual(routed["target"], "desktop")
        self.assertTrue(decide_approval("manual", "computer_use", routed, caps, trust_cloud_bash=False).needs_operator)
        self.assertFalse(decide_approval("auto", "computer_use", routed, caps, trust_cloud_bash=False).needs_operator)
        caps["computer_targets"]["desktop"].remove("state")
        with self.assertRaisesRegex(ValueError, "No action taken"):
            Agent._route_computer(action, caps)

    def test_invalid_combinations(self):
        for args in ("browser open-app Editor", "computer open-app /tmp/test.app", "computer open-app -- '-a'",
                     "computer open-app https://untrusted.test", "computer state --state", "browser click --ref xx",
                     "computer click 1 2 --ref m1", "browser click --selector p --ref b1", "computer fill hi",
                     "computer type test --ref m1", "computer click 1 2 --state --observe",
                     "computer click --ref m2; echo hi", "computer open-app Editor --target browser"):
            with self.subTest(args=args), self.assertRaises(ValueError):
                parse_computer_command("harness " + args)

    def test_only_supported_capabilities_are_advertised(self):
        worker = {"connected": True, "capabilities": {"environment": "macos-desktop", "computer": True,
                  "actions": ["state", "click_ref", "fill", "open_app"]}}
        env = execution_context([worker], {}, {}, computer_use=True)
        self.assertTrue(env["desktop"]["state_supported"])
        self.assertTrue(env["desktop"]["open_app_supported"])
        worker["capabilities"]["actions"] = ["click"]
        self.assertNotIn("state_supported", execution_context([worker], {}, {}, computer_use=True)["desktop"])

    def test_state_limit_and_reference_lifetime(self):
        controls = Controls("m")
        rows = [("X" * 120, object()) for _ in range(100)]
        first = controls.describe(rows)
        self.assertLessEqual(len(first["state"]), MAX_STATE_CHARS)
        self.assertLess(len(controls.targets), len(rows))
        self.assertFalse(first["unchanged"])
        self.assertTrue(first["state_partial"])
        self.assertNotIn("state_diff", controls.describe(rows))
        controls.describe([("Field", object())])
        with self.assertRaisesRegex(ValueError, "stale"):
            controls.consume({"action": "click_ref", "ref": "m1"})
        controls.describe([("Field", object())])
        controls.consume({"action": "click"})
        self.assertFalse(controls.targets)

    def test_incremental_references_move_and_expire_with_their_control(self):
        controls = Controls("c")
        rows = [("group " + "sample " * 12, None), ("  button Save", "save"), ("  button Close", "close")]
        first = controls.describe(rows, scope="one")
        self.assertIn("\n  [c1] button Save", first["state"])
        self.assertEqual(controls.consume({"action": "click_ref", "ref": "c1"}), "save")
        with self.assertRaisesRegex(ValueError, "stale"):
            controls.consume({"action": "click_ref", "ref": "c2"})
        changed = controls.describe([rows[0], rows[2], ("  button Print", "print")], scope="one")
        self.assertEqual(changed["state_base"], first["state_id"])
        self.assertIn("-  [c1] button Save", changed["state_diff"])
        self.assertIn("+  [c3] button Print", changed["state_diff"])
        self.assertNotIn("group", changed["state_diff"])
        self.assertEqual(set(controls.targets), {"c2", "c3"})
        other = controls.describe(rows, scope="two")
        self.assertNotIn("state_diff", other)
        self.assertNotIn("c2", controls.targets)
        for _ in range(MAX_DELTAS):
            same = controls.describe(rows, scope="two")
            self.assertTrue(same["unchanged"])
            self.assertEqual(same["state_diff"], "")
        self.assertNotIn("state_diff", controls.describe(rows, scope="two"))
        self.assertNotIn("state_diff", controls.describe(rows, scope="two", full=True))

    def test_delta_context_recovers_when_checkpoint_removes_baseline(self):
        controls = Controls("b")
        events = []
        for i in range(3):
            state = controls.describe([("group " + "fixed " * 14, None), (f"  status {i}", None)])
            call = {"call_id": str(i), "provider_id": str(i)}
            events.append({"seq": 2*i+1, "type": "assistant", "data": {
                "message": {"role": "assistant", "content": None}, "calls": [call]}})
            events.append({"seq": 2*i+2, "type": "tool_result", "data": {
                "tool": "browser_use", "call_id": str(i), "result": {**state, "stdout": "duplicate"}}})

        def visible(checkpoint=None):
            messages = build_messages({"id": "r", "task": "verify"}, {}, [], [], events, Path("."), 48_000,
                                      working_checkpoint=checkpoint)
            return [json.loads(m["content"]) for m in messages if m["role"] == "tool"]

        a, b, c = visible()
        self.assertEqual(a["state_id"], b["state_base"])
        self.assertEqual(b["state_id"], c["state_base"])
        self.assertNotIn("state", b)
        self.assertNotIn("duplicate", str([a, b, c]))
        b, c = visible({"through_seq": 2, "state": {}})
        self.assertIn("status 1", b["state"])
        self.assertNotIn("state_base", b)
        self.assertIn("+  status 2", c["state_diff"])
        self.assertEqual(b["state_id"], c["state_base"])
        self.assertIn("state_diff", events[3]["data"]["result"])


class NativeControlsTest(unittest.TestCase):
    def setUp(self):
        self.controls = Controls("m")
        self.fields = {
            "app": {"AXFrontmost": True, "AXFocusedWindow": "win", "AXFocusedUIElement": "edit"},
            "win": {"AXRole": "AXWindow", "AXTitle": "Test"},
            "edit": {"AXRole": "AXTextField", "AXValue": "original", "AXWindow": "win", "AXFocused": True},
            "secret": {"AXRole": "AXTextField", "AXSubrole": "AXSecureTextField", "AXValue": "hidden"},
            "disabled": {"AXRole": "AXButton", "AXTitle": "Cancel", "AXEnabled": False},
            "save": {"AXRole": "AXButton", "AXTitle": "Save", "AXWindow": "win"},
        }
        self.ax = Mock()
        self.ax.AXIsProcessTrusted.return_value = True
        self.ax.AXUIElementCreateApplication.return_value = "app"
        self.ax.AXUIElementCopyAttributeValue.side_effect = lambda obj, key, _: (0, self.fields[obj].get(key))
        self.ax.AXUIElementCopyMultipleAttributeValues.side_effect = lambda obj, keys, *_: (
            0, [self.fields[obj].get(key) for key in keys])
        self.ax.AXUIElementCopyAttributeValues.side_effect = lambda obj, *_: (
            0, ["edit", "secret", "disabled", "save", "win"] if obj == "win" else [])
        self.ax.AXUIElementCopyActionNames.side_effect = lambda obj, _: (0, ["AXPress"] if obj == "save" else [])
        self.ax.AXUIElementPerformAction.return_value = 0
        self.ax.AXUIElementSetAttributeValue.return_value = 0
        self.app = Mock()
        self.app.localizedName.return_value = "编辑器"
        self.app.bundleIdentifier.return_value = "org.example.Editor"
        self.app.activationPolicy.return_value = 0
        self.app.processIdentifier.return_value = 42
        self.workspace = Mock()
        self.workspace.frontmostApplication.return_value = self.app
        self.workspace.runningApplications.return_value = [self.app]
        kit = SimpleNamespace(NSWorkspace=SimpleNamespace(sharedWorkspace=lambda: self.workspace))
        self.enterContext(patch.dict(sys.modules, AppKit=kit, ApplicationServices=self.ax))

    def execute(self, name="state", **args):
        action = {"action": name, **args}
        return macos.accessibility(self.controls, action, self.controls.consume(action))

    def test_foreground_window_and_app_activation(self):
        self.assertEqual(macos.application({"action": "apps"})["apps"][0]["app"], "编辑器")
        macos.application({"action": "open_app", "app": "org.example.Editor"})
        self.ax.AXUIElementSetAttributeValue.assert_not_called()
        self.workspace.launchApplication_.assert_not_called()
        self.ax.AXIsProcessTrusted.return_value = False
        macos.application({"action": "open_app", "app": "org.example.Editor"})
        self.app.activateWithOptions_.assert_called_once_with(0)
        with self.assertRaises(PermissionError):
            self.execute()

    def test_activates_only_target_pid_and_checks_live_focus(self):
        self.app.isActive.return_value = True  # stale AppKit flag
        self.fields["app"]["AXFrontmost"] = False

        def activate(obj, key, value):
            self.fields[obj][key] = value
            return 0

        self.ax.AXUIElementSetAttributeValue.side_effect = activate
        self.assertTrue(macos.application({"action": "open_app", "app": "编辑器"})["ok"])
        self.ax.AXUIElementSetAttributeValue.assert_called_once_with("app", "AXFrontmost", True)
        self.ax.AXUIElementCreateApplication.assert_called_with(42)
        self.app.activateWithOptions_.assert_not_called()

    def test_stale_workspace_cannot_confirm_focus_or_click(self):
        self.execute()
        self.fields["app"]["AXFrontmost"] = False
        with self.assertRaisesRegex(ValueError, "still in front"):
            self.execute("click_ref", ref="m2")
        self.ax.AXUIElementPerformAction.assert_not_called()
        with patch.object(macos.time, "monotonic", side_effect=[0, 4]):
            with self.assertRaisesRegex(RuntimeError, "focus was not confirmed.*org.example.Editor"):
                macos.application({"action": "open_app", "app": "编辑器"})

    def test_helper_cannot_supply_post_activation_tree(self):
        self.app.bundleIdentifier.return_value = "org.example.Editor.helper"
        with self.assertRaisesRegex(ValueError, "Focus changed.*helper"):
            self.execute(expected_bundle_id="org.example.Editor")
        self.ax.AXUIElementCopyMultipleAttributeValues.assert_not_called()

    def test_activation_waits_for_requested_app_and_never_accepts_another_window(self):
        other = Mock()
        self.workspace.frontmostApplication.side_effect = [other, self.app]
        with patch.object(macos.time, "sleep") as wait:
            result = macos.application({"action": "open_app", "app": "编辑器"})
        wait.assert_called_once()
        self.assertEqual(result["bundle_id"], "org.example.Editor")
        self.workspace.frontmostApplication.side_effect = None
        self.workspace.frontmostApplication.return_value = other
        with patch.object(macos.time, "monotonic", side_effect=[0, 4]), self.assertRaisesRegex(RuntimeError, "focus"):
            macos.application({"action": "open_app", "app": "编辑器"})

    def test_press_fill_and_redaction(self):
        state = self.execute()
        self.assertEqual(state["window"], "Test")
        self.assertIn("[m1] AXTextField original fill focused", state["state"])
        self.assertIn("[m2] AXButton Save click", state["state"])
        self.assertIn("Cancel disabled", state["state"])
        self.assertNotIn("hidden", state["state"])
        self.assertNotIn(call("secret", "AXValue", None), self.ax.AXUIElementCopyAttributeValue.call_args_list)
        self.execute("fill", ref="m1", text="路径/演示文稿.pptx")
        self.ax.AXUIElementSetAttributeValue.assert_called_once_with("edit", "AXValue", "路径/演示文稿.pptx")
        with self.assertRaisesRegex(ValueError, "stale"):
            self.execute("click_ref", ref="m2")
        self.execute()
        self.execute("click_ref", ref="m2")
        self.ax.AXUIElementPerformAction.assert_called_once_with("save", "AXPress")

    def test_macos_edit_keeps_id_and_reports_value_change_in_place(self):
        before = self.execute()
        self.assertIn("AXWindow Test\n  [m1]", before["state"])
        self.fields["edit"]["AXValue"] = "edited"
        after = self.execute()
        self.assertIn("+  [m1] AXTextField edited", after["state_diff"])
        self.assertIn("-  [m1] AXTextField original", after["state_diff"])
        self.assertNotIn("hidden", str(after))
        self.assertNotIn("state_diff", self.execute(full=True))

    def test_reject_changed_button_or_window(self):
        self.execute()
        self.fields["save"]["AXTitle"] = "Publish"
        with self.assertRaisesRegex(ValueError, "stale"):
            self.execute("click_ref", ref="m2")
        self.execute()
        self.fields["app"]["AXFocusedWindow"] = "other"
        with self.assertRaisesRegex(ValueError, "stale"):
            self.execute("click_ref", ref="m3")
        self.ax.AXUIElementPerformAction.assert_not_called()

    def test_unicode_events_without_posting_to_the_desktop(self):
        quartz = Mock()
        check = Mock()
        with patch.dict(sys.modules, Quartz=quartz):
            macos.type_text("飞书📄1234567文件", check)
        self.assertEqual(check.call_count, 2)
        self.assertEqual([args.args[1:] for args in quartz.CGEventKeyboardSetUnicodeString.call_args_list],
                         [(11, "飞书📄1234567")] * 2 + [(2, "文件")] * 2)
        self.assertEqual(quartz.CGEventPost.call_count, 4)


class ObservationTest(unittest.IsolatedAsyncioTestCase):
    async def test_activation_refresh_runs_on_event_loop_while_ax_thread_waits(self):
        worker = WorkerBackend(Path("."))
        worker._actions = ("open_app", "state")
        main = threading.get_ident()
        refreshed = threading.Event()
        entered = threading.Event()

        def refresh():
            self.assertEqual(threading.get_ident(), main)
            if entered.is_set():
                refreshed.set()

        def execute(run, name, action):
            self.assertNotEqual(threading.get_ident(), main)
            entered.set()
            self.assertTrue(refreshed.wait(timeout=2))
            return {"ok": True}

        with patch.object(worker, "_computer", execute), patch.object(macos, "refresh_workspace", side_effect=refresh):
            self.assertTrue((await worker._execute_computer(Run(Path(".")), {"action": "open_app"}))["ok"])

    async def test_open_app_binds_post_action_observation_to_same_bundle(self):
        execute = AsyncMock(side_effect=[{"ok": True, "bundle_id": "org.test.App"}, ValueError("Focus changed")])
        result = await run_computer_cli(Path("."), {"action": "open_app", "app": "App", "return_state": True},
                                        execute, observe=False, output=None)
        self.assertEqual(execute.await_args.args[0], {"action": "state", "expected_bundle_id": "org.test.App"})
        self.assertEqual(result["observation_error"], "Focus changed")
        self.assertNotIn("state", result)
        self.assertEqual(execute.await_count, 2)

    async def test_observation_failure_does_not_retry_input(self):
        execute = AsyncMock(side_effect=[{"ok": True}, RuntimeError("missing permission")])
        action = {"action": "key", "target": "desktop", "key": "Return", "return_state": True}
        result = await run_computer_cli(Path("."), action, execute, observe=False, output=None)
        self.assertEqual(result, {"ok": True, "observation_error": "missing permission"})
        self.assertEqual(execute.await_args_list, [
            call({"action": "key", "key": "Return", "target": "desktop"}),
            call({"action": "state", "target": "desktop"}),
        ])
        self.assertTrue(action["return_state"])

    async def test_gui_budget_and_checkpoint_preserve_the_prior_user_request(self):
        events = []
        for n in range(30):
            message = {"role": "assistant", "content": None, "tool_calls": [{"id": str(n)}]}
            data = {"message": message, "calls": [{"call_id": str(n), "provider_id": str(n)}]}
            events.append({"seq": 2*n+1, "type": "assistant", "data": data})
            text = f"unique-{n}-" + "x"*4000
            result = {"ok": True, "state": text, "stdout": json.dumps({"state": text})}
            events.append({"seq": 2*n+2, "type": "tool_result", "data": {
                "tool": "computer_use", "call_id": str(n), "result": result}})
        run = {"id": "now", "task": "已经打开了"}
        messages = build_messages(run, {}, [], [], events, Path("."), 48_000)
        self.assertNotIn("unique-0-", str(messages))
        self.assertEqual(str(messages).count("unique-29-"), 1)
        self.assertIn("unique-0-", str(events))
        model = AsyncMock()
        model.complete.return_value = {"content": json.dumps(
            dict(goal="send", constraints=[], completed=[], pending=[], paths=[], current_issue=""))}
        store = Mock()
        await working_checkpoint(run, events, 48_000, model, store)
        model.complete.assert_not_called()
        await working_checkpoint(run, events, 0, model, store, previous=[{"task": "把 PPT 发给我自己"}])
        source = json.loads(model.complete.await_args.args[0][1]["content"])
        self.assertEqual(source["earlier_user_requests"], ["把 PPT 发给我自己"])

    async def test_private_chromium_ref_fill_and_click(self):
        executable = os.getenv("MINI_CLOUD_BROWSER_EXECUTABLE")
        if not executable:
            self.skipTest("Set MINI_CLOUD_BROWSER_EXECUTABLE to run the local Chromium fixture")
        controller = BrowserController(executable, chromium_sandbox=False)
        self.addAsyncCleanup(controller.close)
        session = BrowserSession()
        page = await controller._get_page(session)
        await page.set_content("""
            <input aria-label="姓名"><input type="password" value="private-test-value">
            <button onclick="this.textContent='已保存'">保存</button>
            <button>重复</button><button onclick="this.textContent='第二个'">重复</button>
        """)

        async def execute(action):
            return await controller.computer(session, Path("."), action)

        async def cli(command):
            parsed = parse_computer_command("harness browser " + command)
            return await run_computer_cli(Path("."), parsed.action, execute, observe=parsed.observe, output=None)

        state = await cli("state --observe")
        self.assertIn("image", state)
        self.assertRegex(state["state"], r"RootWebArea[^\n]*\n  \[b")
        self.assertNotIn("••", state["state"])
        self.assertEqual((await cli("state"))["state_diff"], "")
        self.assertNotIn("state_diff", await cli("state --full"))
        self.assertNotIn("private-test-value", state["state"])
        duplicates = re.findall(r"\[(b\d+)\] button 重复", state["state"])
        self.assertEqual(len(set(duplicates)), 2)
        state = await cli(f"click --ref {duplicates[1]} --state")
        self.assertIn(f"[{duplicates[0]}] button 重复", state["state"])
        self.assertIn("第二个", state["state"])
        self.assertNotIn("private-test-value", str(state))
        field = re.search(r"\[(b\d+)\] textbox 姓名", state["state"])[1]
        state = await cli(f"fill --ref {field} '小明' --state")
        self.assertTrue(state["value_matches"])
        self.assertNotIn("小明", str(state))
        self.assertEqual(await page.locator("input").first.input_value(), "小明")
        button = re.search(r"\[(b\d+)\] button 保存", state["state"])[1]
        await page.get_by_role("button", name="保存").evaluate("button => button.outerHTML=button.outerHTML")
        with self.assertRaisesRegex(ValueError, "stale"):
            await cli(f"click --ref {button}")
        state = await cli("state")
        button = re.search(r"\[(b\d+)\] button 保存", state["state"])[1]
        result = await cli(f"click --ref {button} --state")
        self.assertIn("已保存", result["state"])
        await page.reload()
        self.assertNotIn("state_diff", await cli("state"))
