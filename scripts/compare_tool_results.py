"""Offline paired HTTP measurements for lossless history folding."""
from contextlib import closing, nullcontext
from hashlib import sha256
import json
from pathlib import Path
from tempfile import mkdtemp
from time import perf_counter
import traceback
from unittest.mock import patch

import test_terminal_requests as support
from ai_automate_contro.ai.compression_recall import read_compression_archive_tool
from ai_automate_contro.ai.tool_results import fold_tool_results


TOOLS = ("grep_project_text", "validate_plan", "read_compression_archive")
LINES = [f"seed {i:02} " + "中文证据🌐" * 40 for i in range(30)]


def original_view(messages, **kwargs):
    fold_tool_results(messages, **kwargs)
    return messages


def results(body):
    return [m["content"] for m in body["messages"] if m["role"] == "tool"]


class Comparison(support.TerminalRequests):
    def send(self, request, **kwargs):
        self.sizes.append(len(request.content))
        if len(self.sent) == 2:
            _, raw = results(json.loads(request.content))
            self.args = dict(mode="tool_result", result_id=sha256(raw.encode()).hexdigest(), offset=0, limit=2048)
            self.replies.extend([(TOOLS[2], dict(self.args, thread_id="forged")), "done"])
        return super().send(request, **kwargs)

    def prepare(self):
        self.setUp()
        (self.root / "seed.txt").write_text("\n".join(LINES), encoding="utf8")

    def measure(self, folded, report):
        self.sent = []
        self.sizes = report["request_body_bytes"] = []
        self.replies = [support.work_plan("校验并回读搜索原文", *TOOLS),
                        (TOOLS[0], dict(pattern="seed", root_path="seed.txt")),
                        (TOOLS[1], dict(plan_path=str(self.plan_path)))]
        events = report["events"] = []

        def record(event):
            if event.kind in ("tool_started", "tool_finished"):
                events.append(dict(kind=event.kind, **event.data))

        view = nullcontext() if folded else patch("ai_automate_contro.ai.terminal.fold_tool_results", original_view)
        # Keep issued references in the full schema comparison, paired across arms.
        def paired_token(size):
            self.assertEqual(size, 4)
            report["issued"] += 1
            return report["issued"].to_bytes(size, "big").hex()

        report["issued"] = 0
        tokens = patch("ai_automate_contro.ai.plan_reference.token_hex", side_effect=paired_token)
        with closing(support.AITerminal(self.root, thread_id="offline")) as agent, view, tokens:
            start = perf_counter()
            try:
                answer = agent.ask_once("查找 seed，校验计划并回读搜索原文。", event_sink=record)
            finally:
                report.update(seconds=perf_counter() - start, total_body_bytes=sum(self.sizes))
            self.assertEqual(answer["assistant_message"], "done")
            self.assertFalse(self.replies)
            graph = [m.content for m in agent._current_messages() if m.type == "tool"]
        self.assertEqual(len(self.sent), 5)
        self.assertEqual({b["model"] for b in self.sent}, {"test-model"})
        self.assertEqual([(e["tool_name"], e["kind"]) for e in events],
                         [(name, kind) for name in TOOLS for kind in ("tool_started", "tool_finished")])
        self.assertEqual([e["ok"] for e in events[1::2]], [True] * 3)
        self.assertEqual(events[4]["arguments"]["thread_id"], "offline")
        self.assertEqual(events[5]["arguments"]["thread_id"], "offline")
        self.assertEqual([results(b)[-1] for b in self.sent[1:]], graph)
        plan = graph.pop(0)
        self.assertEqual(json.loads(plan)["goal"]["status"], "active")
        raw, validation, page = map(json.loads, graph)
        self.assertEqual([m["text"] for m in raw["matches"]], LINES)
        self.assertEqual(events[1]["result"], raw)
        self.assertEqual(events[5]["result"], page)
        self.assertEqual(validation["errors"], [])
        for i in (2, 3):
            _, old, *others = results(self.sent[i + 1])
            self.assertEqual(others, graph[1:i])
            if folded:
                compact = json.loads(old)
                ref = report["reference"] = compact.pop("_folded")
                self.assertEqual(ref["tool"], TOOLS[2])
                self.assertEqual(ref["arguments"], self.args)
                self.assertEqual(compact, dict(raw, matches=raw["matches"][:2]))
                self.args = ref["arguments"]
            else:
                self.assertEqual(old, graph[0])

        with closing(support.AITerminal(self.root, thread_id="offline")) as reopened:
            self.assertEqual([m.content for m in reopened._current_messages() if m.type == "tool"], [plan, *graph])
            pieces = []
            for offset in range(0, len(graph[0]), self.args["limit"]):
                chunk = read_compression_archive_tool(self.root, thread_id=reopened.thread_id,
                                                      **dict(self.args, offset=offset))
                if offset == 0:
                    self.assertEqual(chunk, page)
                end = offset + self.args["limit"]
                self.assertEqual(chunk["next_offset"], end if end < len(graph[0]) else None)
                self.assertEqual(chunk["total_chars"], len(graph[0]))
                pieces.append(chunk["text"])
            self.assertEqual("".join(pieces), graph[0])
            report.update(pages=len(pieces), result_id=self.args["result_id"])
            with self.assertRaisesRegex(ValueError, "当前线程没有该工具结果"):
                read_compression_archive_tool(self.root, thread_id="forged", **self.args)

        return graph, [b["tools"] for b in self.sent]


def compare():
    root = Path(__file__).resolve().parents[1] / ".keygen"
    root.mkdir(exist_ok=True)
    target = Path(mkdtemp(prefix="tool-results-", dir=root)) / "report.json"
    print(target, flush=True)
    pairs = []
    report = dict(offline=True, model="test-model", manual_interventions=0,
                  false_positives=None, false_negatives=None, applicability="无异常检测任务", pairs=pairs)
    for i in range(3):
        case = Comparison()
        pair = dict(index=i + 1, passed=False, original={}, folded={})
        pairs.append(pair)
        try:
            case.prepare()
            before, after = pair["original"], pair["folded"]
            original = case.measure(False, before)
            # Preserve identical absolute paths in grep output while isolating both databases.
            (case.root / ".keygen").rename(case.root / "control-state")
            folded = case.measure(True, after)
            case.assertGreater(before["issued"], 0)
            case.assertEqual(before["issued"], after["issued"])
            case.assertEqual(original, folded)
            case.assertEqual(before["events"], after["events"])
            case.assertEqual(before["request_body_bytes"][:3], after["request_body_bytes"][:3])
            case.assertLess(after["total_body_bytes"], before["total_body_bytes"])
            pair["passed"] = True
            print(i + 1, before["total_body_bytes"], after["total_body_bytes"], flush=True)
        except Exception:
            pair["error"] = traceback.format_exc()
            print(pair["error"], flush=True)
        finally:
            case.doCleanups()
        report.update(first_pass=pairs[0]["passed"], consecutive_passes=all(p["passed"] for p in pairs))
        target.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf8")
    return int(not report["consecutive_passes"])


if __name__ == "__main__":
    raise SystemExit(compare())
