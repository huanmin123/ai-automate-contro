"""Verify native control state with Chromium and the registered inspection tool."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import probe_blind_terminal as blind
import probe_control_order as probe


class Controls(unittest.TestCase):
    def test_opposite_dependencies(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        for early in (False, True):
            with self.subTest(early=early):
                folder = root / str(int(early))
                model = blind.loop.ae.OfflineModel()
                case = probe.Quote(early)
                actions = self.responses(model, folder, early)
                model.reply = lambda body: next(actions)
                self.assertTrue(probe.run(folder, case, "fake-key",
                                          sender=lambda c, r, **kw: model.send(r, **kw)))
                observed, = probe.blind_metrics.read(folder / "observation.json")
                self.assertFalse(probe.Quote(not early).verify(observed, "48", "48"))
                self.assertFalse(case.verify(dict(observed, operations=3), "48", "48"))
                with self.assertRaisesRegex(ValueError, "wrong control evidence"):
                    probe.delivered(folder, probe.Quote(not early))
                sent, = folder.glob("sent-inspection-*.json")
                pair = probe.blind_metrics.read(sent)
                pair["pair"][1]["tool_call_id"] = "unrelated"
                sent.write_text(json.dumps(pair), encoding="utf8")
                with self.assertRaisesRegex(ValueError, "inspection pair mismatch"):
                    probe.delivered(folder, case)

    def responses(self, model, folder, early):
        task = model.requests[0]["messages"][-1]["content"]
        url = task.split()[1]
        entry = folder / "plans/report/plan.json"
        target = dict(plan_path=str(entry))
        yield "update_work_plan", dict(items=[dict(title="查询", status="in_progress")],
                                      goal=dict(objective="查询", acceptance=["交付报价"]))
        yield "select_tool_groups", dict(groups=["browser"])
        yield "inspect_web_page", dict(url=url, wait_ms=0)
        yield "select_tool_groups", dict(groups=["plan", "execution"])
        yield "create_plan_package", dict(package_path=str(entry.parent), name="report",
                                          automation_type="browser")
        fill = dict(action="element", type="fill", browser="main", selector="#qty", value="8",
                    description="填写数量")
        click = dict(action="element", type="click", browser="main", selector="#rush", description="选择加急")
        plan = dict(name="report", automation_type="browser", steps=[
            dict(action="open_browser", name="main", description="打开浏览器"),
            dict(action="navigate", type="goto", browser="main", url=url, description="访问报价页"),
            *([click, fill] if early else [fill, click]),
            dict(action="extract", type="text", browser="main", selector="#price",
                 output={"as": "price"}, description="提取报价"),
            dict(action="write", type="text", path="result.txt", value="{{price}}", description="写入报价")])
        yield "write_plan_package_file", dict(target, relative_path="plan.json", json_value=plan)
        yield "validate_plan", target
        yield "review_plan_quality", dict(target, user_request=task, evidence_summary=f"inspect_web_page {url}")
        yield "run_plan", target
        yield "select_tool_groups", dict(groups=["evidence"])
        yield "read_output_artifact", dict(target, relative_path="text/result.txt")
        yield "48"

    def test_native_state(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        page = root / "controls.html"
        page.write_text("""
            <form>
              <fieldset disabled><legend><input id="allowed"></legend>
                <input id="inherited"><button id="disabledButton">Go</button>
              </fieldset>
              <input disabled id="blocked"><textarea disabled id="notes"></textarea>
              <select disabled id="mode"><option>A</option></select>
              <input id="ordinary" readonly><button aria-disabled="true" id="aria">B</button>
              <input type="submit" disabled id="submit">
            </form>""", encoding="utf8")
        result = blind.base.registry.call_ai_terminal_tool(
            "inspect_web_page", root, dict(url=page.name, wait_ms=0))
        self.assertTrue(result["ok"], result)
        snapshot = result["page"]
        for group, expected in [
            (snapshot["inputs"], {"inherited", "blocked", "notes", "mode", "submit"}),
            (snapshot["buttons"], {"disabledButton", "submit"}),
            (snapshot["forms"][0]["controls"],
             {"inherited", "disabledButton", "blocked", "notes", "mode", "submit"}),
        ]:
            self.assertEqual({e["id"] for e in group if "disabled" in e}, expected)
            self.assertTrue(all(e["disabled"] is True for e in group if e["id"] in expected))
        self.assertTrue({"allowed", "ordinary", "aria"} <=
                        {e["id"] for e in snapshot["forms"][0]["controls"]})


if __name__ == "__main__":
    unittest.main()
