"""Exercise failure binding and candidate-only repair over local MCP stdio."""

import asyncio
from contextlib import asynccontextmanager
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

ROOT = Path(__file__).resolve().parents[1]


sys.path.insert(0, str(ROOT / "src"))

from ai_automate_contro.app.agent_repair import _check_desktop_target, _check_reports


class DesktopEvidence(unittest.TestCase):
    def test_window_hint_and_ambiguity(self):
        state = Path(self.enterContext(TemporaryDirectory())) / "state.json"
        diagnosis = dict(desktop_state=str(state), target="window")
        windows = [dict(score=89, window=dict(title="Order " + name, process_name="editor"))
                   for name in ("A", "B")]
        state.write_text(json.dumps(dict(diagnostics=dict(window=dict(near_matches=windows)))), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "唯一"):
            _check_desktop_target(diagnosis, "order")
        state.write_text(json.dumps(dict(diagnostics=dict(window=dict(near_matches=windows[:1])))), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "不匹配"):
            _check_desktop_target(diagnosis, "delete")
        _check_desktop_target(diagnosis, "order")


class ReportEvidence(unittest.TestCase):
    def test_failure_variables_ref_must_belong_to_run(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        entry = root / "plans/order/plan.json"
        entry.parent.mkdir(parents=True)
        entry.write_text("{}", encoding="utf-8")
        run = entry.parent / "output/run"
        run.mkdir(parents=True)
        report = dict(status="failed", plan_path=str(entry), output_dir=str(run), error="boom")
        (run / "state.json").write_text(json.dumps(report), encoding="utf-8")
        outside = root / "outside.json"
        outside.write_text("{}", encoding="utf-8")
        (run / "result.json").write_text(json.dumps(dict(report, failure_variables=[str(outside)])), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "现场引用不属于本次运行"):
            _check_reports(entry, run, "boom")
        snapshot = run / "failure-variables" / "step-003-wait.json"
        snapshot.parent.mkdir()
        snapshot.write_text(json.dumps(dict(step=3, action="wait", step_name="下单", variables={"order": "ORD-1"})),
                             encoding="utf-8")
        (run / "result.json").write_text(json.dumps(dict(report, failure_variables=[str(snapshot)])), encoding="utf-8")
        _check_reports(entry, run, "boom")


class AgentRepair(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.original = self.fixture("locator", dict(action="wait", type="selector", selector="#old"))
        self.business = self.fixture("business", dict(action="assert", type="text", selector="#save",
                                                      expected="Approved", mode="equals"))

    def fixture(self, name, step):
        path = self.root / "plans" / name / "plan.json"
        path.parent.mkdir(parents=True)
        steps = [
            dict(action="open_browser", name="site", timeout_ms=900),
            dict(action="navigate", browser="site", type="goto", url="data:text/html,<button id='save'>Save</button>"),
            dict(step, browser="site", page="main"),
        ]
        path.write_text(json.dumps(dict(name=name, automation_type="browser", steps=steps)), encoding="utf-8")
        return path

    @asynccontextmanager
    async def session(self):
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        args = [str(ROOT / "cplan.py"), "mcp-library", "--file", str(self.original), "--file", str(self.business)]
        server = StdioServerParameters(command=sys.executable, args=args, cwd=self.root,
                                       env={"AI_AUTOMATE_PROJECT_ROOT": str(self.root)})
        async with asyncio.timeout(60), stdio_client(server) as streams, ClientSession(*streams) as session:
            await session.initialize()
            yield session

    async def call(self, session, tool, request_id, plan_id="p1", *, rejected=False, **args):
        reply = await session.call_tool(tool, dict(request_id=request_id, plan_id=plan_id, **args))
        self.assertEqual(reply.isError, rejected or tool == "plan_run", reply)
        data = reply.structuredContent
        self.assertEqual(data["request_id"], request_id)
        if not rejected:
            self.assertEqual(data["status"], "failed" if tool == "plan_run" else "passed", data)
        return data

    async def test_old_failure_and_candidate_only(self):
        before = self.original.read_bytes()
        async with self.session() as session:
            old = await self.call(session, "plan_run", "old", variables={})
            newer = await self.call(session, "plan_run", "new", variables={})
            self.assertNotEqual(old["output_dir"], newer["output_dir"])
            for name, plan, run in (("cross", "p2", "old"), ("unknown", "p3", "old"), ("missing", "p1", "none")):
                await self.call(session, "plan_diagnose", name, plan, run_request_id=run, rejected=True)
                await self.call(session, "plan_repair", name + "-fix", plan, run_request_id=run,
                                user_hint="save", rejected=True)
            info = await self.call(session, "plan_diagnose", "inspect", run_request_id="old")
            self.assertEqual(info["output_dir"], old["output_dir"])
            self.assertEqual(info["error"], old["error"])
            self.assertEqual(info["failed_step"]["step"], 3)
            self.assertEqual(info["diagnosis"]["kind"], "locator")
            await self.call(session, "plan_repair", "empty", run_request_id="old", user_hint="", rejected=True)
            args = dict(run_request_id="old", user_hint="save")
            fix = await self.call(session, "plan_repair", "fix", **args)
            self.assertIs(fix["validated"], True)
            self.assertIs(fix["replayed"], False)
            workspace = Path(fix["workspace"]).resolve()
            self.assertTrue(workspace.is_relative_to(self.original.parent / "output/debug"))
            candidate = workspace / "injected-plan/plan.json"
            self.assertEqual(json.loads(candidate.read_bytes())["steps"][2]["selector"], "#save")
            patch = Path(fix["patch_path"]).read_text(encoding="utf-8")
            self.assertIn("#old", patch)
            self.assertIn("#save", patch)
            self.assertFalse((candidate.parent / "output").exists())
            self.assertEqual(fix["output_dir"], old["output_dir"])
            repeated = await self.call(session, "plan_repair", "duplicate", rejected=True, **args)
            self.assertTrue(repeated["duplicate"])
            self.assertEqual(self.original.read_bytes(), before)

    async def test_ambiguous_or_unrelated_target(self):
        for index, (html, hint, reason) in enumerate((
            ("<button name=save>Save</button><button name=save>Save</button>", "save", "未唯一"),
            ("<button id=first name=save aria-label=Save>Save</button><button name=save>Save</button>",
             "save", "未唯一"),
            ("<button id=save>Save</button><div id=save></div>", "save", "未唯一"),
            ("<input id=email name=email placeholder=email autocomplete=email>", "delete", "不匹配"),
        )):
            run_id = f"case-{index}"
            with self.subTest(html=html):
                plan = json.loads(self.original.read_bytes())
                plan["steps"][1]["url"] = "data:text/html," + html
                self.original.write_text(json.dumps(plan), encoding="utf-8")
                async with self.session() as session:
                    await self.call(session, "plan_run", run_id, variables={})
                    rejected = await self.call(session, "plan_repair", "fix", run_request_id=run_id,
                                               user_hint=hint, rejected=True)
                    self.assertIn(reason, rejected["error"])
                    self.assertFalse((self.original.parent / "output/debug").exists())

    async def test_business_assertion_preserved(self):
        before = self.business.read_bytes()
        async with self.session() as session:
            await self.call(session, "plan_run", "business", "p2", variables={})
            info = await self.call(session, "plan_diagnose", "inspect", "p2", run_request_id="business")
            self.assertEqual(info["diagnosis"]["kind"], "business_mismatch", info)
            await self.call(session, "plan_repair", "fix", "p2", run_request_id="business",
                            user_hint="save", rejected=True)
            self.assertEqual(self.business.read_bytes(), before)

    async def test_changed_plan_and_scene(self):
        async with self.session() as session:
            failure = await self.call(session, "plan_run", "run", variables={})
            output = Path(failure["output_dir"])
            html, = (output / "failure-html").glob("*.html")
            for name, path, content in (
                ("plan", self.original, self.original.read_bytes() + b" "),
                ("package", self.original.parent / "extra.txt", b"new"),
                ("add", output / "extra.txt", b"new"),
                ("edit", html, b"<button>Changed</button>"),
                ("remove", html, None),
            ):
                before = path.read_bytes() if path.exists() else None
                if content is None:
                    path.unlink()
                else:
                    path.write_bytes(content)
                await self.call(session, "plan_diagnose", name, run_request_id="run", rejected=True)
                await self.call(session, "plan_repair", name + "-fix", run_request_id="run",
                                user_hint="save", rejected=True)
                if before is None:
                    path.unlink()
                else:
                    path.write_bytes(before)
                await self.call(session, "plan_diagnose", name + "-restored", run_request_id="run")


if __name__ == "__main__":
    unittest.main()
