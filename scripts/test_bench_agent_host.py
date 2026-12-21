"""Offline checks for the single-page host probe."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import bench_agent_host as probe


class HostProbe(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory())).resolve()

    def test_stale_artifact_is_not_delivery(self):
        probe.save(self.folder / "table.json", probe.EXPECTED)
        with self.assertRaises(FileNotFoundError):
            probe.verify(self.folder, "B")
        probe.save(self.folder / "script.json", "script")
        probe.verify(self.folder, "B")

    def test_real_plan_missing_write_and_order(self):
        probe.save(self.folder / "group.json", "C")
        probe.execute(self.folder, "plan")
        root = self.folder / "fixture/output"
        table = root / "json/table.json"
        table.write_text(json.dumps(probe.EXPECTED[::-1]), encoding="utf8")
        with self.assertRaisesRegex(ValueError, "ordered"):
            probe.verify(self.folder, "C")
        table.write_text(json.dumps(probe.EXPECTED), encoding="utf8")
        writes = root / "agent-host/write_receipts.json"
        writes.write_text('{"items": [], "truncated": false}', encoding="utf8")
        with self.assertRaisesRegex(ValueError, "receipt"):
            probe.verify(self.folder, "C")

    def test_merged_commands_do_not_count_as_three_calls(self):
        probe.save(self.folder / "group.json", "A")
        probe.save(self.folder / "check.json", dict(host="codex", group="A", artifact_ok=True,
                                                    exit_code=0, seconds=1))
        for step in probe.STEPS["A"]:
            probe.save(self.folder / (step + ".json"), step)
        probe.save(self.folder / "table.json", probe.EXPECTED)
        commands = [f'python "{Path(probe.__file__).resolve()}" step {step}' for step in probe.STEPS["A"]]
        for calls, passed in ((commands, True), (["; ".join(commands)], False)):
            items = [dict(type="command_execution", exit_code=0, status="completed", command=cmd)
                     for cmd in calls]
            items.append(dict(type="agent_message", phase="final_answer", text="DONE"))
            events = [dict(type="item.completed", item=i) for i in items]
            events.append(dict(type="turn.completed", usage=dict(input_tokens=20, cached_input_tokens=10,
                                                                 output_tokens=3)))
            (self.folder / "stdout.log").write_text("\n".join(map(json.dumps, events)), encoding="utf8")
            result = probe.audit(self.folder)
            self.assertEqual(result["passed"], passed)
            self.assertEqual(result["total"], 23)


if __name__ == "__main__":
    unittest.main()
