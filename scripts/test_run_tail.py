"""Exercise physical log and JSONL records through the terminal registry."""
from io import BytesIO
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from ai_automate_contro.ai.terminal_tool_registry import call_ai_terminal_tool
from ai_automate_contro.ai.langgraph_tools import build_langchain_tools
from ai_automate_contro.debug.run_artifacts import tail_lines, read_jsonl_tail
from ai_automate_contro.support.logger import RunLogger
import probe_run_tail as probe


class RunTail(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.entry = self.root / "plan.json"
        self.entry.write_text('{"steps":[{"action":"extract"}]}', encoding="utf8")
        self.directory = self.root / "output/run"
        self.logger = RunLogger(self.directory, echo=False)

    def call(self, name, **kwargs):
        return call_ai_terminal_tool(name, self.root, dict(
            plan_path=str(self.entry), output_dir=str(self.directory), **kwargs))

    def test_explicit_run_versus_latest_candidate(self):
        other = self.root / "output/other"
        self.logger.log("INFO", "target")
        RunLogger(other, echo=False).log("INFO", "newer")
        events_only = self.root / "output/events-only"
        events_only.mkdir()
        (events_only / "events.jsonl").write_text('{"message":"events only"}', encoding="utf8")
        for i, path in enumerate((self.directory, other, events_only)):
            timestamp = 1700000000 + i * 60
            os.utime(path, (timestamp, timestamp))
        for name, key in [("read_run_events", "events"), ("read_run_log", "lines")]:
            with self.subTest(name=name):
                explicit = self.call(name)
                implicit = call_ai_terminal_tool(name, self.root, dict(plan_path=str(self.entry)))
                for result, directory, expected in [(explicit, self.directory, "target"), (implicit, other, "newer")]:
                    self.assertTrue(result["ok"])
                    self.assertEqual(Path(result["output_dir"]), directory)
                    self.assertEqual(Path(result["path"]).parent, directory)
                    record, = result[key]
                    if key == "events":
                        self.assertEqual(record["message"], expected)
                    else:
                        self.assertIn(expected, record)
        result = call_ai_terminal_tool("read_run_events", self.root,
                                       dict(plan_path=str(self.entry), output_dir=str(events_only)))
        self.assertEqual(result["events"], [{"message": "events only"}])

    def test_run_record_errors(self):
        args = dict(plan_path=str(self.entry))
        latest = "read_latest_run_state"
        analyze = "analyze_latest_run_failure"
        tools = {tool.name: tool for tool in build_langchain_tools(self.root)}
        self.assertEqual(call_ai_terminal_tool(latest, self.root, args),
                         dict(ok=True, output_dir="", state=None))
        self.logger.log("INFO", "started")
        self.assertEqual(call_ai_terminal_tool(latest, self.root, args),
                         dict(ok=True, output_dir=str(self.directory), state=None))
        clean = '{"status":"failed"}'
        files = [self.directory / name for name in ("state.json", "result.json")]
        for path in files:
            path.write_text(clean, encoding="utf8")
        for path in files:
            for tail in ('"status":"passed"', '"nested":{"id":1,"id":2}', '"extra":NaN',
                         '"extra":1e999', '"extra":"\\ud800"'):
                path.write_text(clean[:-1] + "," + tail + "}", encoding="utf8")
                for name in ([latest, analyze] if path == files[0] else [analyze]):
                    with self.subTest(file=path.name, name=name, tail=tail):
                        with self.assertRaises(ValueError) as caught:
                            call_ai_terminal_tool(name, self.root, args)
                        receipt = json.loads(tools[name].invoke(args))
                        self.assertEqual(receipt, dict(ok=False, error=str(caught.exception),
                                                       error_type=type(caught.exception).__name__))
                if tail == '"status":"passed"':
                    with self.assertRaisesRegex(ValueError, "重复字段"):
                        self.call("prepare_failure_debug_workspace")
                    self.assertFalse((self.entry.parent / "output/debug").exists())
            path.write_text(clean, encoding="utf8")
            self.assertEqual(call_ai_terminal_tool(latest, self.root, args)["state"], json.loads(clean))
            self.assertEqual(self.call(analyze)["status"], "failed")

    def test_failure_without_fallback(self):
        error = "查询\u0085数量\u2028错误\u2029甲"
        self.logger.log("ERROR", "step 1 failed", step=1, action="extract", error=error)
        command = {"message": error}
        (self.directory / "commands.jsonl").write_text(json.dumps(command, ensure_ascii=False), encoding="utf8")
        analysis = self.call("analyze_latest_run_failure", event_lines=1, log_lines=1)
        self.assertEqual(analysis["error"], error)
        self.assertEqual(analysis["failed_step"]["step"], 1)
        self.assertEqual(analysis["plan_context"]["failed_step"], {"action": "extract"})
        self.assertEqual(analysis["commands"], [command])
        self.assertIn(error, analysis["log_tail"][0])
        result = self.call("read_run_events")
        self.assertEqual(result["events"], analysis["recent_errors"])
        self.assertIs(result["has_earlier"], False)

    def test_physical_records(self):
        for data, expected in [(b"\nA", ["", "A"]), (b"A\n", ["A"]), (b"\n", [""]),
                               (b"A\r\n\r\n", ["A", ""]), (b"A\rB\r", ["A\rB\r"]),
                               (b"\xff\n\nX", ["\ufffd", "", "X"]),
                               (b"x\r\n" + b"a"*8191, ["x", "a"*8191]),
                               ("前\n中".encode() + b"x"*8191, ["前", "中"+"x"*8191])]:
            self.logger.log_path.write_bytes(data)
            for n in range(1, len(expected)+2):
                result = self.call("read_run_log", lines=n)
                self.assertEqual(result["lines"], expected[-n:])
                self.assertIs(result["has_earlier"], n < len(expected))

    def test_missing_empty_zero_and_limit(self):
        for name, path, key, default in [
            ("read_run_log", self.logger.log_path, "lines", 80),
            ("read_run_events", self.logger.events_path, "events", 40),
        ]:
            missing = self.call(name)
            self.assertFalse(missing["ok"])
            self.assertIsNone(missing["has_earlier"])
            self.assertEqual(missing["requested_lines"], default)
            path.touch()
            self.assertIs(self.call(name)["has_earlier"], False)
            path.write_bytes(b"1\n"*201)
            for count in (-1, 0, 201):
                result = self.call(name, lines=count)
                self.assertEqual(result["requested_lines"], count)
                self.assertEqual(result["max_lines"], 200)
                self.assertIs(result["has_earlier"], True)
                self.assertEqual(len(result[key]), 0 if count <= 0 else 200)

    def test_invalid_and_scalar(self):
        path = self.logger.events_path
        path.write_bytes(b"true\r\nbroken\n")
        self.assertEqual(self.call("read_run_events")["events"], [True, {"raw": "broken"}])
        self.assertEqual(read_jsonl_tail(path, 2), [{"value": True}, {"raw": "broken"}])

    def test_invalid_jsonl_preserves_each_record(self):
        bad = [
            '{"message":"value extracted","fields":{"value":"48","value":"49"}}',
            '{"n":NaN}', '{"n":Infinity}', '{"n":-Infinity}', '{"n":1e999}',
            '{"name":"\\ud800"}',
        ]
        lines = ['{"name":"正常"}', *bad, 'true']
        path = self.logger.events_path
        path.write_bytes(("\r\n".join(lines) + "\r\n").encode())
        expected = [{"name": "正常"}, *({"raw": line} for line in bad)]
        result = self.call("read_run_events")
        self.assertEqual(result["events"], [*expected, True])
        self.assertFalse(result["has_earlier"])
        json.dumps(result, ensure_ascii=False, allow_nan=False).encode()
        self.assertEqual(read_jsonl_tail(path, len(lines)), [*expected, {"value": True}])

    def test_recursion_error_is_local_to_record(self):
        # The nesting depth accepted by the JSON decoder varies across runtimes.
        path = self.logger.events_path
        path.write_bytes(b"[]\ntrue\n")
        with patch("ai_automate_contro.debug.run_artifacts.decode_evidence_json",
                   side_effect=[RecursionError(), True]):
            self.assertEqual(read_jsonl_tail(path, 2), [{"raw": "[]"}, {"value": True}])

    def test_duplicate_error_cannot_replace_failure(self):
        self.logger.log("ERROR", "step 1 failed", step=1, action="extract", error="original")
        bad = ('{"level":"ERROR","message":"step 2 failed",'
               '"fields":{"step":2,"action":"click","error":"one","error":"two"}}')
        with self.logger.events_path.open("ab") as stream:
            stream.write((bad + "\n").encode())
        command = '{"command":"stop","command":"resume"}'
        (self.directory / "commands.jsonl").write_bytes(command.encode())
        analysis = self.call("analyze_latest_run_failure")
        self.assertEqual(analysis["error"], "original")
        self.assertEqual(analysis["failed_step"]["step"], 1)
        self.assertEqual(analysis["plan_context"]["failed_step"], {"action": "extract"})
        self.assertEqual(analysis["commands"], [{"raw": command}])
        self.assertEqual(analysis["events_tail"][-1], {"raw": bad})
        self.assertEqual(analysis["recent_errors"], analysis["events_tail"][:1])

    def test_raw_event_in_next_request(self):
        bad = '{"message":"value extracted","fields":{"value":"甲","value":"乙"}}'
        self.logger.events_path.write_bytes(('true\n' + bad).encode())
        trial = probe.diagnosis.Diagnosis(self.root / "raw", self.entry, self.directory)
        args = dict(plan_path=str(self.entry), output_dir=str(self.directory), lines=1)
        model = probe.loop.ae.OfflineModel()
        actions = iter([("select_tool_groups", dict(groups=["evidence"])), (trial.reader, args), "done"])
        model.reply = lambda body: next(actions)
        with patch.object(probe.diagnosis.base.httpx.Client, "send", lambda c, r, **kw: model.send(r, **kw)):
            self.assertTrue(probe.diagnosis.run(trial, "temporary-test-key", False))
        receipt = model.requests[2]["messages"][-1]
        self.assertEqual(receipt["tool_call_id"], "call_2")
        result = json.loads(receipt["content"])
        self.assertTrue(result["has_earlier"])
        self.assertEqual(result["events"], [{"raw": bad}])

    def test_stop_at_boundary(self):
        class Reader(BytesIO):
            total = 0

            def read(self, size=-1):
                data = super().read(size)
                self.total += len(data)
                return data

        for end in (b"\nA", b"\r\nA\r\n"):
            stream = Reader(b"x"*1000000 + end)
            with patch.object(Path, "open", return_value=stream):
                self.assertEqual(tail_lines(self.logger.log_path, 1), ["A"])
            self.assertEqual(stream.total, 8192)

    def test_isolated_requests(self):
        self.logger.log("INFO", "first")
        self.logger.log("INFO", "last")
        for case in ("log", "baseline", "candidate"):
            cls = probe.LogTrial if case == "log" else probe.diagnosis.Diagnosis
            trial = cls(self.root / case, self.entry, self.directory)
            args = dict(plan_path=str(self.entry), output_dir=str(self.directory), lines=1)
            if case == "log":
                for name, options in [(probe.EVENTS, args), (trial.reader, dict(args, lines=2)),
                                      (trial.reader, dict(args, output_dir=str(self.root)))]:
                    with self.assertRaises(probe.live.ProbeError):
                        trial.allowed(name, options)
            model = probe.loop.ae.OfflineModel()
            actions = iter([("select_tool_groups", dict(groups=["evidence"])), (trial.reader, args), "done"])
            model.reply = lambda body: next(actions)
            with patch.object(probe.diagnosis.base.httpx.Client, "send", lambda c, r, **kw: model.send(r, **kw)):
                if case == "log":
                    self.assertTrue(probe.diagnosis.run(trial, "temporary-test-key", False))
                else:
                    self.assertTrue(probe.events(trial, "temporary-test-key", case == "candidate"))
            functions = {t["function"]["name"]: t["function"] for t in model.requests[1]["tools"]}
            self.assertEqual(set(functions), trial.permitted)
            self.assertEqual("has_earlier" in functions[trial.reader]["description"], case != "baseline")
            receipt = model.requests[2]["messages"][-1]
            self.assertEqual(receipt["tool_call_id"], "call_2")
            result = json.loads(receipt["content"])
            if case == "baseline":
                self.assertNotIn("has_earlier", result)
            else:
                self.assertIs(result["has_earlier"], True)


if __name__ == "__main__":
    unittest.main()
