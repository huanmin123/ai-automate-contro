"""Recheck each run artifact independently of the model's final answer."""
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from ai_automate_contro.ai.acceptance import BrowserAcceptance


class Evidence(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.plan = self.root / "plan.json"
        self.plan.write_text('{"automation_type":"browser","steps":[]}', encoding="utf8")
        self.contract = self.root / "contract.json"
        self.spec = dict(plan_path=str(self.plan), session="test", page="main",
                         url="http://localhost/", checks=[dict(selector="#sum", text="100")])
        self.contract.write_text(json.dumps(self.spec), encoding="utf8")

    def prepare(self):
        case = BrowserAcceptance(self.contract, "核实金额", "thread", "turn")
        case.observed = dict(url=self.spec["url"], checks=[dict(count=1, visible=True, text="100")])
        run_id = uuid4().hex
        directory = self.root / "output" / ("test-" + run_id)
        directory.mkdir(parents=True)
        result = dict(plan_path=str(self.plan), status="passed", run_name="test", output_dir=str(directory))
        for name in ("result.json", "state.json"):
            (directory / name).write_text(json.dumps(result), encoding="utf8")
        return case, directory, dict(ok=True, run_id=run_id, result=result)

    def test_frozen_conditions_and_independent_turn(self):
        case, directory, payload = self.prepare()
        self.spec["checks"][0]["text"] = "101"
        self.contract.write_text(json.dumps(self.spec), encoding="utf8")
        snapshot = case.record(payload)
        self.assertEqual(snapshot["verdict"], "passed")
        report = json.loads((directory / "acceptance.json").read_bytes())
        self.assertEqual(report["conditions"]["checks"][0]["text"], "100")
        self.assertEqual(report["turn_id"], "turn")
        self.assertEqual(report["scope"], "run")
        self.assertEqual(case.finish(False)["scope"], "turn")
        self.assertEqual(case.finish(True)["verdict"], "blocked")
        other, _, new_payload = self.prepare()
        self.assertEqual(other.finish(False)["verdict"], "insufficient_evidence")
        self.assertEqual(other.record(new_payload)["verdict"], "product_defect")
        self.assertNotEqual(case.identity["conditions_sha256"], other.identity["conditions_sha256"])

    def test_change_after_observation(self):
        for name in ("acceptance.json", "state.json", "result.json", "plan.json"):
            with self.subTest(name=name):
                case, directory, payload = self.prepare()
                self.assertEqual(case.record(payload)["verdict"], "passed")
                if name == "plan.json":
                    self.plan.write_text('{"automation_type":"browser","name":"changed","steps":[]}', encoding="utf8")
                elif name == "result.json":
                    (directory / name).unlink()
                else:
                    (directory / name).write_text("{}", encoding="utf8")
                self.assertEqual(case.finish(False)["verdict"], "insufficient_evidence")

    def test_stale_or_damaged_evidence(self):
        for name in ("acceptance.json", "state.json", "result.json", "run_id"):
            with self.subTest(name=name):
                case, directory, payload = self.prepare()
                if name == "run_id":
                    payload["run_id"] = uuid4().hex
                else:
                    (directory / name).write_text("{}", encoding="utf8")
                self.assertEqual(case.record(payload)["verdict"], "insufficient_evidence")
                self.assertEqual(case.finish(False)["verdict"], "insufficient_evidence")
                if name == "acceptance.json":
                    self.assertEqual((directory / name).read_bytes(), b"{}")

    def test_write_error_does_not_replace_execution_error(self):
        case, directory, payload = self.prepare()
        (directory / "acceptance.json").mkdir()
        failure = dict(ok=False, error="original", run_id=payload["run_id"],
                       latest_state=dict(output_dir=str(directory)))
        snapshot = case.record(failure)
        self.assertEqual(snapshot["verdict"], "automation_error")
        self.assertIn("original", snapshot["reason"])
        self.assertIn("acceptance.json", snapshot["reason"])


if __name__ == "__main__":
    unittest.main()
