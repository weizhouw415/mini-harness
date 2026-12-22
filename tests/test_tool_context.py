import unittest
from pathlib import Path

from harness.core.context import TOOLS, build_messages


class ToolContextTest(unittest.TestCase):
    def test_model_sees_only_bash_and_discovers_gui_through_cli(self):
        schemas = {tool["function"]["name"]: tool["function"]["parameters"] for tool in TOOLS}
        self.assertEqual(set(schemas), {"bash"})
        bash = schemas["bash"]
        self.assertEqual(bash["required"], ["command"])
        self.assertEqual(bash["properties"]["timeout"]["default"], 120)
        self.assertEqual(bash["properties"]["timeout"]["maximum"], 3600)
        self.assertFalse(bash["additionalProperties"])
        self.assertIn("harness computer", TOOLS[0]["function"]["description"])

    def test_system_prompt_contains_skill_profiles_only(self):
        profiles = [{"name": "csv", "description": "Process CSV", "path": "/skills/csv/SKILL.md"}]
        system = build_messages({"task": "Process a CSV file"}, {"bash": True}, profiles,
                                [], [], Path.cwd(), 10_000, skill_directory="/skills")[0]["content"]
        self.assertIn("## Tool Usage Policy", system)
        self.assertIn("Process CSV", system)
        self.assertIn("/skills/csv/SKILL.md", system)
        self.assertNotIn("harness skill", system)

    def test_system_prompt_is_stable_across_time_and_tool_errors(self):
        run = {"task": "Check status", "created_at": "2026-12-22T02:54:31+00:00"}
        first = build_messages(run, {"bash": True}, [], [], [], Path.cwd(), 10_000)
        events = [
            {
                "seq": 1,
                "type": "assistant",
                "data": {
                    "message": {"role": "assistant", "content": ""},
                    "calls": [{"call_id": "c1", "provider_id": "p1", "name": "bash", "arguments": {"command": "ls"}}],
                },
            },
            {
                "seq": 2,
                "type": "tool_result",
                "data": {"call_id": "c1", "result": {"error": "boom", "path": "a.txt"}},
            },
        ]
        second = build_messages(run, {"bash": True}, [], [], events, Path.cwd(), 10_000)
        self.assertEqual(first[0]["content"], second[0]["content"])
        self.assertNotIn("Current time for scheduling:", first[0]["content"])
        self.assertIn("Current time for scheduling: 2026-12-22 10:54", first[1]["content"])
        self.assertEqual(first[-1]["content"], "Check status")
        self.assertNotIn("Recent recorded workspace paths and errors:", second[0]["content"])
        compacted = build_messages(
            run, {"bash": True}, [], [], events, Path.cwd(), 10_000,
            working_checkpoint={"through_seq": 0, "state": {"goal": "x"}},
        )
        self.assertTrue(any("Recent recorded workspace paths and errors:" in str(m.get("content", ""))
                            for m in compacted[1:]))
