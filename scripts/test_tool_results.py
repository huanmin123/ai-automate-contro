"""Offline checks for model-only tool history folding and thread-scoped recall."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from langchain_core.messages import AIMessage, ToolMessage

from ai_automate_contro.ai.compression_recall import read_compression_archive_tool
from ai_automate_contro.ai.tool_results import fold_tool_results


THREAD = "中文/线程"
LOGGER = "ai_automate_contro.ai.tool_results"
RECALL = "read_compression_archive"
SEARCH = "grep_project_text"
ROWS = ["甲", "乙", "中😀" * 2300]
RESULT = {"ok": True, "matches": ROWS}


def encode(value):
    return json.dumps(value, ensure_ascii=False)


def tool(payload=RESULT, name=SEARCH, **kwargs):
    content = payload if isinstance(payload, str) else encode(payload)
    return ToolMessage(content=content, name=name, tool_call_id="call", id="msg", **kwargs)


class ToolResultsTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name) / "本地 #1"
        self.db = self.root / ".keygen" / "ai-tool-results.sqlite"

    def historical(self, message, thread=THREAD):
        messages = [message, AIMessage(content="继续")]
        return fold_tool_results(messages, project_root=self.root, thread_id=thread)[0]

    def read(self, result_id, thread=THREAD, **kwargs):
        return read_compression_archive_tool(
            self.root, thread_id=thread, mode="tool_result", result_id=result_id, **kwargs)

    def archive(self, thread=THREAD):
        folded = json.loads(self.historical(tool(), thread).content)
        return folded["_folded"]["arguments"]["result_id"]

    def test_view_preserves_original_messages_metadata_and_latest_batch(self):
        old = tool(artifact={"path": "原始文件"})
        messages = [old, AIMessage(content="继续"), tool(), tool()]
        before = deepcopy(messages)
        view = fold_tool_results(messages, project_root=self.root, thread_id=THREAD)
        self.assertEqual(messages, before)
        self.assertEqual(view[1:], before[1:])
        self.assertEqual(view[0].model_copy(update={"content": old.content}), old)
        compact = json.loads(view[0].content)
        self.assertEqual(compact["matches"], ROWS[:2])
        self.assertLess(len(view[0].content.encode()), len(old.content.encode()))
        raw = old.content.encode()
        self.assertEqual(compact["_folded"], {
            "tool": RECALL, "omitted": ["matches[2:]"], "original_bytes": len(raw),
            "arguments": {"mode": "tool_result", "result_id": sha256(raw).hexdigest(),
                          "offset": 0, "limit": 2048},
        })

    def test_utf8_threshold_and_file_preview(self):
        for size in (4095, 4096):
            base = {"ok": True, "lines": ["甲", "乙", "中" * 1300]}
            base["lines"][2] += "x" * (size - len(encode(base).encode()))
            message = tool(base, "read_project_file_slice")
            self.assertEqual(len(message.content.encode()), size)
            view = self.historical(message)
            if size == 4095:
                self.assertEqual(view, message)
                self.assertFalse(self.db.exists())
            else:
                payload = json.loads(view.content)
                self.assertEqual(payload["lines"], ROWS[:2])
                self.assertEqual(payload["_folded"]["omitted"], ["lines[2:]"])

    def test_ineligible_results_do_not_create_archive(self):
        for message in (
            tool(status="error"), tool(RESULT | {"ok": False, "error": "原始错误"}),
            tool(name="unknown"), tool(ROWS), tool(RESULT | {"_folded": {}}),
            tool({"ok": True, "matches": ["x" * 5000, "y", "z"]}),
            tool({"ok": True, "analysis": {"ok": False, "report": ROWS}},
                 "prepare_failure_debug_workspace"),
        ):
            self.assertEqual(self.historical(message), message)
        self.assertFalse(self.db.exists())

    def test_business_failure_retains_error_step_and_evidence(self):
        retained = {"ok": True, "status": "failed", "is_failure": True,
                    "error": "原始错误\n包含细节", "failed_step": {"step": 4},
                    "failure_screenshots": ["output/现场.png"], "output_dir": "output"}
        tails = {"log_tail": ROWS, "events_tail": [{"error": "失败"}], "report": "详情",
                 "variable_snapshots": [{"path": "output/run/failure-variables/step-004-wait.json",
                                         "step": 4, "action": "wait", "step_name": "",
                                         "variables": {"order": "ORD-1"}}]}
        analysis = retained | tails
        for name, payload, prefix in (
            ("analyze_latest_run_failure", analysis, ""),
            ("prepare_failure_debug_workspace", {"ok": True, "analysis": analysis}, "analysis."),
        ):
            folded = json.loads(self.historical(tool(payload, name)).content)
            marker = folded.pop("_folded")
            self.assertCountEqual(marker["omitted"], [prefix + key for key in tails])
            self.assertEqual(folded["analysis"] if prefix else folded, retained)
            offset, parts = 0, []
            while offset is not None:
                page = self.read(marker["arguments"]["result_id"], offset=offset)
                parts.append(page["text"])
                offset = page["next_offset"]
            self.assertEqual(json.loads("".join(parts)), payload)

    def test_unicode_pagination_and_exact_end(self):
        result_id = self.archive()
        raw = encode(RESULT)
        offset = 0
        parts = []
        while offset is not None:
            page = self.read(result_id, offset=offset)
            self.assertEqual(page["total_chars"], len(raw))
            self.assertEqual(page["text"], raw[offset:offset + 2048])
            parts.append(page["text"])
            offset += 2048
            offset = offset if offset < len(raw) else None
            self.assertEqual(page["next_offset"], offset)
        self.assertEqual("".join(parts), raw)
        for start in (len(raw) - 4096, len(raw)):
            page = self.read(result_id, offset=start, limit=4096)
            self.assertEqual(page["text"], raw[start:])
            self.assertIsNone(page["next_offset"])

    def test_thread_identity_arguments_and_no_path_lookup(self):
        with self.assertRaises(FileNotFoundError):
            self.read("0" * 64)
        self.assertFalse(self.db.exists())
        result_id = self.archive()
        for thread in ("中文_线程", THREAD + " ", ""):
            with self.assertRaises(ValueError):
                self.read(result_id, thread)
        for kwargs in ({"offset": -1}, {"offset": len(encode(RESULT)) + 1},
                       {"offset": False}, {"limit": 1.5}, {"limit": 0}, {"limit": 4097}):
            with self.assertRaises(ValueError):
                self.read(result_id, **kwargs)
        for invalid in ("", str(self.db), "../plan.json", result_id.upper(), "0" * 64):
            with self.assertRaises(ValueError):
                self.read(invalid, archive_path=self.db)
        self.assertEqual(self.read(result_id, archive_path=self.db, limit=1)["text"], "{")

    def test_historical_page_threshold_and_original_reference(self):
        result_id = self.archive()
        page = self.read(result_id, offset=100, limit=1000)
        raw = encode(page)
        for size in (4095, 4096):
            message = tool(raw + " " * (size - len(raw.encode())), RECALL)
            self.assertEqual(len(message.content.encode()), size)
            view = self.historical(message)
            if size == 4095:
                self.assertEqual(view, message)
                continue
            compact = json.loads(view.content)
            marker = compact.pop("_folded")
            self.assertEqual(marker["omitted"], ["text"])
            self.assertEqual(compact, {k: v for k, v in page.items() if k != "text"})
            self.assertEqual(marker["arguments"]["result_id"], result_id)
            self.assertEqual(read_compression_archive_tool(
                self.root, thread_id=THREAD, **marker["arguments"]), page)
        forged = tool(page | {"text": "假" * 2048}, RECALL)
        with self.assertLogs(LOGGER, level="WARNING"):
            self.assertEqual(self.historical(forged), forged)
        with closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM tool_results").fetchone(), (1,))

    def test_corrupt_archive_is_not_overwritten_or_referenced(self):
        result_id = self.archive()
        page = tool(self.read(result_id), RECALL)
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("UPDATE tool_results SET content='损坏'")
        for message in (tool(), page):
            with self.assertLogs(LOGGER, level="WARNING") as logs:
                self.assertEqual(self.historical(message), message)
            self.assertIn("校验失败", logs.output[0])
        with self.assertRaisesRegex(ValueError, "校验失败"):
            self.read(result_id)

    def test_write_failure_retains_original_and_diagnosis(self):
        self.root.mkdir()
        self.db.parent.write_text("占位", encoding="utf-8")
        with self.assertLogs(LOGGER, level="WARNING") as logs:
            self.assertEqual(self.historical(tool()), tool())
        self.assertIsInstance(logs.records[0].exc_info[1], OSError)

    def test_existing_reference_during_other_write(self):
        result_id = self.archive()
        with closing(sqlite3.connect(self.db)) as db:
            db.execute("BEGIN IMMEDIATE")
            self.assertEqual(self.archive(), result_id)

    def test_concurrent_idempotent_writes(self):
        threads = [THREAD, "中文_线程"] * 6
        with ThreadPoolExecutor(max_workers=4) as pool:
            ids = list(pool.map(self.archive, threads))
        raw = encode(RESULT)
        result_id = sha256(raw.encode()).hexdigest()
        self.assertEqual(set(ids), {result_id})
        with closing(sqlite3.connect(self.db)) as db:
            self.assertCountEqual(db.execute("SELECT thread_id, result_id, content FROM tool_results"),
                                  [(thread, result_id, raw) for thread in set(threads)])


if __name__ == "__main__":
    unittest.main()
