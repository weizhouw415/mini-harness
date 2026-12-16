import unittest
from pathlib import Path
from types import SimpleNamespace

from harness.core.context import build_messages
from harness.core.environment import execution_context


def row(identifier, environment, os_name=None, *, connected=True, run_id=None):
    caps = {"environment": environment, "bash": True, "computer": True}
    if os_name:
        caps["operating_system"] = os_name
    return {"worker_id": identifier, "capabilities": caps, "connected": connected, "run_id": run_id}


class ExecutionContextTest(unittest.TestCase):
    def test_routed_context_distinguishes_targets_and_hides_internal_labels(self):
        workers = [row("b", "cloud-browser", "macOS"), row("d", "macos-desktop", "macOS", run_id="other")]
        context = execution_context(workers, {"id": "run"}, {}, computer_use=True)
        self.assertEqual(context["bash_and_browser"]["status"], "connected")
        self.assertEqual(context["desktop"]["status"], "busy")
        self.assertEqual(context["bash_and_browser"]["operating_system"], "macOS")
        prompt = build_messages({"task": "test", "route_by_tool": True, "channel": "feishu"}, {}, [], [], [],
                                Path.cwd(), 10000, execution_context=context)[0]["content"]
        self.assertIn("Feishu", prompt)
        self.assertNotIn("cloud-browser", prompt)
        self.assertNotIn("macos-desktop", prompt)

    def test_bound_offline_and_old_worker_are_not_misrepresented(self):
        workers = [row("b", "cloud-browser"), row("other", "cloud-browser", "Linux")]
        context = execution_context(workers, {"id": "run"}, {"browser": SimpleNamespace(worker_id="b")},
                                    computer_use=False)
        self.assertEqual(context["bash_and_browser"]["operating_system"], "unknown")
        self.assertNotIn("desktop", context)
        workers[0]["connected"] = False
        context = execution_context(workers, {"id": "run"}, {"browser": SimpleNamespace(worker_id="b")},
                                    computer_use=True)
        self.assertEqual(context["bash_and_browser"]["status"], "not connected")

    def test_pinned_capabilities_do_not_expose_routing_label(self):
        prompt = build_messages({"task": "test"}, {"environment": "cloud-browser", "bash": True},
                                [], [], [], Path.cwd(), 10000)[0]["content"]
        self.assertNotIn("cloud-browser", prompt)
        self.assertIn('"operating_system": "unknown"', prompt)
