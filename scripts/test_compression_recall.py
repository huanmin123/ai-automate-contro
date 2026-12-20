"""Offline regression tests for threads sharing a compression directory."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from ai_automate_contro.ai.compression_recall import read_compression_archive_tool
from ai_automate_contro.ai.langgraph_tools import build_langchain_tools
from ai_automate_contro.ai.session_compression import session_root


MODES = ("summary", "messages", "manifest", "search")
FILES = ("summary.md", "messages.jsonl", "manifest.json")
LOGGER = "ai_automate_contro.ai.compression_recall"


class CompressionRecallTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()

    def archive(self, thread, name, body):
        path = session_root(self.root, thread) / "compressions" / name
        path.mkdir(parents=True)
        (path / "summary.md").write_text(body, encoding="utf8")
        for filename, payload in (
            ("manifest.json", {"thread_id": thread, "reason": body}),
            ("messages.jsonl", {"type": "human", "data": {"content": body}}),
        ):
            (path / filename).write_text(json.dumps(payload, ensure_ascii=False), encoding="utf8")
        return path

    def read(self, mode, path="", thread="甲", **kwargs):
        return read_compression_archive_tool(
            self.root, mode=mode, thread_id=thread, archive_path=path, pattern="正文", **kwargs,
        )

    def test_list_filters_before_limit_and_preview(self):
        latest = self.archive("甲", "02", "正文甲新")
        foreign = self.archive("乙", "04", "正文乙")
        old = self.archive("甲", "01", "正文甲旧")
        default = self.archive("default", "03", "正文默认")
        self.assertEqual(latest.parent, foreign.parent)
        self.assertEqual(latest.parent, default.parent)
        for thread, limit, expected in (
            ("甲", 1, [latest]), ("甲", 20, [latest, old]), ("乙", 1, [foreign]), ("default", 1, [default]),
        ):
            with self.subTest(thread=thread, limit=limit):
                result = self.read("list", thread=thread, max_archives=limit)
                self.assertEqual(result["thread_id"], thread)
                self.assertEqual(result["archive_count"], len(expected))
                self.assertEqual([entry["archive_dir"] for entry in result["archives"]], list(map(str, expected)))
                for entry, path in zip(result["archives"], expected):
                    self.assertEqual(entry["summary_preview"], (path / "summary.md").read_text(encoding="utf8"))

    def test_latest_and_explicit_archive_contents(self):
        latest = self.archive("甲", "02", "正文甲新")
        old = self.archive("甲", "01", "正文甲旧")
        self.archive("乙", "03", "正文乙")
        for mode in MODES:
            for path in ("", old, *(old / name for name in FILES)):
                with self.subTest(mode=mode, path=path):
                    result = self.read(mode, path)
                    body = "正文甲旧" if path else "正文甲新"
                    self.assertEqual(result["thread_id"], "甲")
                    self.assertEqual(result["archive_dir"], str(old if path else latest))
                    self.assertNotIn("正文乙", str(result))
                    if mode == "summary":
                        self.assertEqual(result["lines"][0]["text"], body)
                    elif mode == "messages":
                        self.assertEqual(result["messages"][0]["content"], body)
                    elif mode == "manifest":
                        self.assertEqual(result["manifest"], {"thread_id": "甲", "reason": body})
                    else:
                        self.assertCountEqual([match["file"] for match in result["matches"]], FILES)
                        for match in result["matches"]:
                            self.assertIn(body, match["text"])

    def test_foreign_archive_and_files_rejected(self):
        self.archive("甲", "01", "正文甲")
        for owner in ("乙", "default", "other"):
            foreign = self.archive(owner, owner, "正文不可见")
            if owner == "other":
                # A matching owner must not bypass the directory boundary.
                (foreign / "manifest.json").write_text(json.dumps({"thread_id": "甲"}), encoding="utf8")
            for mode in MODES:
                for path in (foreign, *(foreign / name for name in FILES)):
                    with self.subTest(mode=mode, path=path):
                        with self.assertRaises(ValueError) as error:
                            self.read(mode, path)
                        self.assertNotIn("正文不可见", str(error.exception))

    def test_no_directory_or_only_foreign_archives(self):
        for state in ("missing", "foreign"):
            if state == "foreign":
                self.archive("乙", "01", "正文乙")
            with self.subTest(state=state):
                self.assertEqual(self.read("list")["archives"], [])
                for mode in MODES:
                    with self.assertRaises(FileNotFoundError):
                        self.read(mode)

    def test_invalid_manifest_scan_warns_and_explicit_read_preserves_error(self):
        good = self.archive("甲", "01", "正文甲")
        cases = (
            (None, FileNotFoundError),
            (b'{"reason":"hidden",', json.JSONDecodeError),
            (b'\xffhidden', UnicodeDecodeError),
            (b'["hidden"]', ValueError),
            (b'{"reason":"hidden"}', ValueError),
            (b'{"thread_id":" "}', ValueError),
            (b'{"thread_id":123}', ValueError),
        )
        for index, (raw, error) in enumerate(cases, 2):
            bad = self.archive("乙", f"{index:02}", "正文不可见")
            manifest = bad / "manifest.json"
            if raw is None:
                manifest.unlink()
            else:
                manifest.write_bytes(raw)
            for mode in MODES:
                with self.subTest(index=index, mode=mode), self.assertRaises(error):
                    self.read(mode, bad)
        for mode in ("list", *MODES):
            with self.subTest(mode=mode), self.assertLogs(LOGGER, level="WARNING") as logs:
                result = self.read(mode, max_archives=1)
                entry = result["archives"][0] if mode == "list" else result
                self.assertEqual(entry["archive_dir"], str(good))
                self.assertEqual(len(logs.records), len(cases))
                for record in logs.records:
                    self.assertEqual(record.levelname, "WARNING")
                for text in ("hidden", "正文不可见"):
                    self.assertNotIn(text, str(logs.output))
                    self.assertNotIn(text, str(result))

    def test_langchain_uses_current_thread_over_model_argument(self):
        own = self.archive("甲", "01", "正文甲")
        foreign = self.archive("乙", "02", "正文乙")
        tools = build_langchain_tools(self.root, thread_id_provider=lambda: "甲")
        recall = next(tool for tool in tools if tool.name == "read_compression_archive")
        arguments = {"mode": "summary", "thread_id": "乙"}
        result = json.loads(recall.invoke(arguments))
        self.assertEqual(result["thread_id"], "甲")
        self.assertEqual(result["archive_dir"], str(own))
        denied = json.loads(recall.invoke({**arguments, "archive_path": str(foreign)}))
        self.assertFalse(denied["ok"])
        self.assertEqual(denied["error_type"], "ValueError")
        self.assertNotIn("正文乙", str(denied))


if __name__ == "__main__":
    unittest.main()
