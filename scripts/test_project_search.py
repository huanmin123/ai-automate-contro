"""Exercise the terminal search boundary with real ripgrep output."""
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from ai_automate_contro.ai.file_search import grep_project_text_tool
from ai_automate_contro.ai.langgraph_tools import build_langchain_tools


class ProjectSearch(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()

    def search(self, text, *, limit=1, context=2):
        (self.root / "file.txt").write_text(text, encoding="utf8")
        return grep_project_text_tool(self.root, pattern="hit", max_matches=limit, context_lines=context)

    def test_search_wire_format(self):
        seen = []
        tools = {t.name: t for t in build_langchain_tools(
            self.root, after_tool_call=lambda name, args, result: seen.append(result))}
        expected = self.search("  中文\thit hit  \n", limit=1, context=0)
        grep = tools["grep_project_text"]
        content = grep.invoke(dict(pattern="hit", max_matches=1, context_lines=0))
        self.assertEqual(seen, [expected])
        self.assertEqual(content, json.dumps(expected, ensure_ascii=False, separators=(",", ":")))
        for tool, args, ok in (
            (grep, dict(pattern="hit", root_path="missing"), False),
            (grep, dict(pattern="(", literal=False), False),
            (tools["read_project_file_slice"], dict(path="file.txt"), True),
        ):
            with self.subTest(args=args):
                content = tool.invoke(args)
                self.assertIs(seen[-1]["ok"], ok)
                self.assertEqual(content, json.dumps(seen[-1], ensure_ascii=False, indent=2))

    def test_exact_limit(self):
        r = self.search("before\nhit hit\nafter\nlast\nextra")
        self.assertEqual(r["match_count"], 1)
        self.assertFalse(r["truncated"])
        self.assertEqual([m["text"] for m in r["matches"]], ["before", "hit hit", "after", "last"])
        self.assertEqual(len(r["matches"][1]["submatches"]), 2)

    def test_adjacent_extra_hit_does_not_hide_context(self):
        r = self.search("hit\nhit\nafter\nextra")
        self.assertTrue(r["truncated"])
        self.assertEqual([(m["type"], m["line"]) for m in r["matches"]],
                         [("match", 1), ("context", 3)])
        r = self.search("hit\nhit\nhit\nextra")
        self.assertEqual([m["line"] for m in r["matches"]], [1])

    def test_extra_match_does_not_add_its_own_context(self):
        r = self.search("hit\na\nb\nc\nd\nhit\ne")
        self.assertTrue(r["truncated"])
        self.assertEqual([m["line"] for m in r["matches"]], [1, 2, 3])

    def test_global_limit_across_files(self):
        text = "before\nhit\nafter"
        (self.root / "other.txt").write_text(text, encoding="utf8")
        r = self.search(text)
        self.assertTrue(r["truncated"])
        self.assertEqual(len({m["path"] for m in r["matches"]}), 1)
        self.assertEqual([m["line"] for m in r["matches"]], [1, 2, 3])
        r = self.search(text, limit=2)
        self.assertFalse(r["truncated"])
        self.assertEqual(r["match_count"], 2)
        self.assertEqual(len(r["matches"]), 6)

    def test_unicode_separators_remain_inside_lines(self):
        text = "hit\u0085甲\u2028乙\u2029尾"
        r = self.search(text + "\ncontext", limit=2)
        self.assertEqual([m["text"] for m in r["matches"]], [text, "context"])

    def test_no_context_and_clamped_limits(self):
        self.assertFalse(self.search("hit", context=0)["truncated"])
        self.assertTrue(self.search("hit\nhit", context=0, limit=0)["truncated"])
        r = self.search("hit\n" * 100 + "tail", limit=200)
        self.assertEqual(r["match_count"], 100)
        self.assertFalse(r["truncated"])
        self.assertEqual(r["matches"][-1]["text"], "tail")

    def test_no_hit_and_invalid_regex(self):
        r = self.search("empty")
        self.assertEqual(r["matches"], [])
        self.assertFalse(r["truncated"])
        with self.assertRaisesRegex(RuntimeError, "regex"):
            grep_project_text_tool(self.root, pattern="(", literal=False)


if __name__ == "__main__":
    unittest.main()
