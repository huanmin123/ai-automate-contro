"""Offline contract checks through the registry and real terminal requests."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, main

import test_terminal_requests as support
from ai_automate_contro.ai.terminal_tool_registry import call_ai_terminal_tool


NAME = "read_action_handbook"


class Handbook(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.actions = self.root / "handbook/actions"

    def write(self, relative, body):
        path = self.actions / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")
        return path

    def lookup(self, *actions, line="browser"):
        return call_ai_terminal_tool(NAME, self.root, dict(automation_type=line, actions=list(actions)))

    def test_line_and_missing_pages(self):
        self.write("common/io/write.md", "输出")
        self.write("browser/interaction/element.md", "定位")
        self.write("desktop/desktop_input.md", "桌面")
        self.write("desktop/locator_strategy.md", "辅助文档")
        pages = self.lookup("element", "write", "element", "desktop_input", "navigate")["pages"]
        self.assertEqual([p["action"] for p in pages], ["element", "write", "desktop_input", "navigate"])
        self.assertEqual(pages[0]["lines"], ["定位"])
        self.assertEqual(pages[1]["path"], "handbook/actions/common/io/write.md")
        self.assertEqual([p["ok"] for p in pages], [True, True, False, False])
        self.assertNotIn("桌面", str(pages))
        result = self.lookup("desktop_input", "write", "locator_strategy", line="desktop")
        self.assertEqual([p["ok"] for p in result["pages"]], [True, True, False])
        self.assertNotIn("辅助文档", str(result))

    def test_write_path_example_on_first_page(self):
        root = Path(__file__).resolve().parents[1]
        page, = call_ai_terminal_tool(NAME, root, dict(
            automation_type="browser", actions=["write"]))["pages"]
        text = "\n".join(page["lines"])
        self.assertIn("output/text/daily/note.txt", text)
        self.assertIn("回执的 `text/daily/note.txt`", text)
        self.assertIn("output/text/json/note.txt", text)

    def test_wait_and_actionability_on_first_page(self):
        result = call_ai_terminal_tool(NAME, Path(__file__).resolve().parents[1], dict(
            automation_type="browser", actions=["wait", "element"]))
        self.assertTrue(result["ok"])
        wait, element = ("\n".join(page["lines"]) for page in result["pages"])
        for state in ("attached", "detached", "visible", "hidden"):
            self.assertIn(f"`{state}`", wait)
        self.assertIn("`selector` 默认等到 `visible`", wait)
        self.assertIn("`element_state` 必须显式传 `state`", wait)
        self.assertIn("`different_from`", wait)
        for page in (wait, element):
            for term in ("enabled", "editable", "自动等待", "前置操作", "业务结果"):
                self.assertIn(term, page)
        self.assertIn("只读", element)
        self.assertIn("先监听", element)

    def test_browser_session_guidance_and_continuation(self):
        root = Path(__file__).resolve().parents[1]
        result = call_ai_terminal_tool(NAME, root, dict(
            automation_type="browser", actions=["open_browser", "close_browser"]))
        self.assertTrue(result["ok"])
        opened, closed = result["pages"]
        first = "\n".join(opened["lines"])
        for term in ("自动清理", "目标页", "观察回调", "post_run_inspection"):
            self.assertIn(term, first)
        self.assertIn("提前关闭", "\n".join(closed["lines"]))
        self.assertTrue(opened["truncated"])
        start = opened["next_line"]
        more = call_ai_terminal_tool("read_project_file_slice", root, dict(
            path=opened["path"], start_line=start, line_count=3))
        source = (root / opened["path"]).read_text(encoding="utf8").splitlines()
        self.assertEqual(opened["lines"][:start - 1] + [r["text"] for r in more["lines"]],
                         source[:start + 2])

    def test_ambiguity_and_outside_link(self):
        self.write("browser/one/element.md", "first")
        self.write("browser/two/element.md", "second")
        result = self.lookup("element")
        self.assertFalse(result["ok"])
        self.assertNotIn("lines", result["pages"][0])
        self.assertEqual(len(result["pages"][0]["candidates"]), 2)
        outside = self.write("desktop/desktop_input.md", "other line")
        (self.actions / "browser/navigate.md").symlink_to(outside)
        with self.assertRaises(ValueError):
            self.lookup("navigate")

    def test_schema(self):
        for names in [[], ["write"] * 9, ["../write"], ["write.md"], ["*"], ["write\n"]]:
            with self.subTest(names=names), self.assertRaises(ValueError):
                self.lookup(*names)
        with self.assertRaises(ValueError):
            self.lookup("write", line="../desktop")

    def test_line_and_byte_boundaries(self):
        for body, resume in [("行\n" * 60, None), ("行\n" * 61, 61), ("a" * 4096, None),
                             ("a" * 4095 + "中", 1), ("a" * 4096 + "\n中", 2)]:
            with self.subTest(size=len(body), resume=resume):
                self.write("common/io/write.md", body)
                page, = self.lookup("write")["pages"]
                self.assertEqual(page["next_line"], resume)
                self.assertEqual(page["truncated"], resume is not None)
                self.assertLessEqual(sum(len(line.encode()) for line in page["lines"]), 4096)
                self.assertLessEqual(len(page["lines"]), 60)
                self.assertNotIn("�", "".join(page["lines"]))


class Model(TestCase):
    setUp = support.TerminalRequests.setUp
    send = support.TerminalRequests.send
    terminal = support.TerminalRequests.terminal

    def test_model_request_and_tool_receipt(self):
        file = self.root / "handbook/actions/common/io/write.md"
        file.parent.mkdir(parents=True)
        file.write_text("测试原文", encoding="utf8")
        self.replies = [(NAME, dict(automation_type="browser", actions=["write"])), "done"]
        self.terminal().ask_once("查询 write 的文档")
        self.assertIn(NAME, self.sent[0]["messages"][0]["content"])
        tool, = [t["function"] for t in self.sent[0]["tools"] if t["function"]["name"] == NAME]
        self.assertEqual(tool["parameters"]["properties"]["actions"]["maxItems"], 8)
        receipt = json.loads(self.sent[1]["messages"][-1]["content"])
        self.assertEqual(receipt["pages"][0]["lines"], ["测试原文"])


if __name__ == "__main__":
    main()
