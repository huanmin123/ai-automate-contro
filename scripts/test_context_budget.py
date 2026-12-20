"""Exercise terminal budget checks through the real graph with offline SSE responses."""
from base64 import b64decode
import json
from pathlib import Path
import unittest

import test_terminal_requests as support
from langchain_core.messages import AIMessage, HumanMessage
from openai import InternalServerError

from ai_automate_contro.ai.compression_recall import read_compression_archive_tool
from ai_automate_contro.ai.image_attachments import IMAGE_ATTACHMENTS_METADATA_KEY
from ai_automate_contro.ai.session_store import session_index_path


PNG = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="


class ContextBudgetIntegration(unittest.TestCase):
    setUp = support.TerminalRequests.setUp
    send = support.TerminalRequests.send

    def request_order(self):
        return ["main" if body.get("tools") else "summary" for body in self.sent]

    def terminal(self, window=32_000):
        path = self.root / "plans/config.json"
        config = json.loads(path.read_text(encoding="utf8"))
        config["ai_services"]["default"].update(
            context_window_tokens=window, max_output_tokens=2048, max_retries=0,
        )
        path.write_text(json.dumps(config), encoding="utf8")
        return support.TerminalRequests.terminal(self)

    def seed(self, agent, fraction=.7):
        # Scale ASCII history to the available capacity as tool schemas evolve.
        system, tools = agent.summary_middleware.request_inputs(agent._context_state())
        available = agent.context_budget.estimate(system, tools, []).available
        self.assertGreater(available, 2000)
        history = [
            HumanMessage(content="seed " + "x" * int(4 * available * fraction)),
            AIMessage(content="old answer", usage_metadata=dict(
                input_tokens=90_000, output_tokens=10, total_tokens=90_010,
            )),
        ]
        agent.graph.update_state(agent._graph_config(), {"messages": history})
        return agent._current_messages()

    def attach(self, agent):
        path = self.root / "pixel.png"
        path.write_bytes(b64decode(PNG))
        agent.do_image(str(path))
        self.assertEqual(len(agent._pending_attachments), 1)

    def assert_image_preserved(self, agent):
        message = agent._current_messages()[-1]
        attachment, = message.additional_kwargs[IMAGE_ATTACHMENTS_METADATA_KEY]
        self.assertEqual(Path(attachment["stored_path"]).read_bytes(), b64decode(PNG))

    def last(self, agent):
        return agent.client_status_snapshot()["context_window"]["last_request"]

    def archives(self):
        return read_compression_archive_tool(self.root, thread_id="offline", mode="list")["archives"]

    def recall(self):
        return read_compression_archive_tool(self.root, thread_id="offline")

    def test_fixed_cost_exceeds_window(self):
        agent = self.terminal(window=3000)
        self.attach(agent)
        with self.assertRaisesRegex(ValueError, "上下文"):
            agent.ask_once("check")
        self.assert_image_preserved(agent)
        self.assertEqual(self.sent, [])
        self.assertIsNone(self.last(agent))

    def test_last_request_is_per_instance_and_thread_and_survives_rejection(self):
        agent = self.terminal()
        self.assertIsNone(self.last(agent))
        self.replies = ["first", "second"]
        self.attach(agent)
        agent.ask_once("describe")
        first = self.last(agent)
        self.assertEqual(first["image_tokens"], 1024)
        self.assertEqual(first["reserved_tokens"], 2048)
        for key in ("system_tokens", "tool_tokens", "history_tokens"):
            self.assertGreater(first[key], 0)
        self.assertEqual(first["total_tokens"], sum(first[key] for key in (
            "system_tokens", "tool_tokens", "history_tokens", "image_tokens", "reserved_tokens",
        )))
        self.assertIn("data:image/png;base64," + PNG, json.dumps(self.sent[0]))
        agent.do_new("other")
        self.assertIsNone(self.last(agent))
        agent.ask_once("other question")
        self.assertEqual(self.last(agent)["image_tokens"], 0)
        agent.do_resume("offline")
        self.assertEqual(self.last(agent), first)
        self.attach(agent)
        with self.assertRaisesRegex(ValueError, "上下文"):
            agent.ask_once("y" * 180_000)
        self.assert_image_preserved(agent)
        self.assertEqual(self.last(agent), first)
        self.assertIsNone(self.last(self.terminal()))
        self.assertEqual(len(self.sent), 2)

    def test_prior_usage_does_not_force_summary(self):
        agent = self.terminal()
        history = self.seed(agent, .05)
        self.replies = ["answer"]
        agent.ask_once("next")
        self.assertEqual(self.request_order(), ["main"])
        self.assertEqual(agent._current_messages()[:2], history)
        self.assertEqual(self.archives(), [])

    def test_latest_turn_above_trigger_fits_without_a_cut(self):
        agent = self.terminal()
        self.replies = ["answer"]
        agent.ask_once("a" * 48_000)
        last = self.last(agent)
        self.assertGreater(last["history_tokens"], last["auto_compress_trigger_tokens"])
        self.assertEqual(self.request_order(), ["main"])
        self.assertEqual(self.archives(), [])

    def compress(self, agent, summary):
        history = self.seed(agent)
        self.replies = [summary, "done"]
        self.assertEqual(agent.ask_once("next")["assistant_message"], "done")
        self.assertIn("seed", self.sent[-2]["messages"][-1]["content"])
        main = self.sent[-1]["messages"]
        self.assertEqual(main[-1]["content"], "next")
        self.assertIn(summary, main[1]["content"])
        self.assertNotIn(history[-2].content, json.dumps(main))
        self.assertLessEqual(self.last(agent)["total_tokens"], agent.context_budget.context_window_tokens)
        archive = self.recall()
        self.assertEqual(archive["lines"], [{"line": 1, "text": summary}])
        directory = Path(archive["archive_dir"])
        checkpoint = agent.graph.get_state(agent._graph_config()).values
        index = json.loads(session_index_path(self.root).read_text(encoding="utf8"))
        session, = index["sessions"]
        self.assertEqual(main[0]["role"], "system")
        for key, path in (("archive_dir", directory), ("messages_path", directory / "messages.jsonl"),
                          ("summary_path", directory / "summary.md")):
            field = "latest_compression_" + key
            self.assertIn(f"{field}: {path}", main[0]["content"])
            self.assertEqual(checkpoint[field], str(path))
            self.assertEqual(session["context_state"][field], str(path))
        lines = (directory / "messages.jsonl").read_text(encoding="utf8").splitlines()
        self.assertEqual([json.loads(line)["data"]["content"] for line in lines],
                         [m.content for m in history] + ["next"])
        return directory

    def test_reopen_then_compress_again(self):
        agent = self.terminal()
        first = self.compress(agent, "summary one")
        agent.close()
        reopened = self.terminal()
        self.assertIsNone(self.last(reopened))
        second = self.compress(reopened, "summary two")
        self.assertNotEqual(first, second)
        self.assertNotIn(str(first), self.sent[-1]["messages"][0]["content"])
        self.assertEqual((first / "summary.md").read_text(encoding="utf8"), "summary one")
        self.assertEqual(len(self.archives()), 2)
        self.assertEqual(self.request_order(), ["summary", "main"] * 2)

    def test_summary_transport_failure(self):
        agent = self.terminal()
        history = self.seed(agent)
        self.replies = [503]
        with self.assertRaisesRegex(InternalServerError, "busy"):
            agent.ask_once("next")
        self.assertEqual(self.request_order(), ["summary"])
        self.assertEqual(agent._current_messages()[:-1], history)
        self.assertIsNone(self.last(agent))
        self.assertEqual(self.archives(), [])

    def test_blank_summary(self):
        agent = self.terminal()
        history = self.seed(agent)
        self.replies = ["   "]
        with self.assertRaisesRegex(ValueError, "摘要"):
            agent.ask_once("next")
        self.assertEqual(self.request_order(), ["summary"])
        self.assertEqual(agent._current_messages()[:-1], history)
        self.assertEqual(self.archives(), [])

    def test_summary_prompt_exceeds_window(self):
        agent = self.terminal()
        history = self.seed(agent)
        agent.summary_middleware.summary_prompt = "x" * 160_000 + "{messages}"
        with self.assertRaisesRegex(ValueError, "上下文"):
            agent.ask_once("next")
        self.assertEqual(self.sent, [])
        self.assertEqual(agent._current_messages()[:-1], history)
        self.assertEqual(self.archives(), [])

    def test_unhelpful_summary_falls_back_without_changing_default_archive(self):
        agent = self.terminal()
        self.compress(agent, "accepted")
        previous = self.recall()
        history = self.seed(agent)
        self.replies = ["s" * (len(history[-2].content) + 4000), "original"]
        with self.assertLogs("ai_automate_contro.ai.session_compression", level="WARNING"):
            self.assertEqual(agent.ask_once("next")["assistant_message"], "original")
        self.assertEqual(self.request_order(), ["summary", "main"] * 2)
        self.assertEqual(agent._current_messages()[:-2], history)
        self.assertIn(history[-2].content, [m["content"] for m in self.sent[-1]["messages"]])
        self.assertEqual(self.recall(), previous)
        self.assertEqual(len(self.archives()), 1)

    def test_smaller_but_oversize_candidate_never_replaces_or_sends(self):
        agent = self.terminal()
        self.compress(agent, "accepted")
        previous = self.recall()
        last = self.last(agent)
        self.seed(agent)
        history = self.seed(agent)
        self.attach(agent)
        self.replies = ["s" * int(len(history[-2].content) * 1.7)]
        with self.assertLogs("ai_automate_contro.ai.session_compression", level="WARNING"):
            with self.assertRaisesRegex(ValueError, "上下文"):
                agent.ask_once("next")
        self.assertEqual(self.request_order(), ["summary", "main", "summary"])
        self.assertEqual(agent._current_messages()[:-1], history)
        self.assert_image_preserved(agent)
        self.assertEqual(self.last(agent), last)
        self.assertEqual(self.recall(), previous)
        self.assertEqual(len(self.archives()), 1)


if __name__ == "__main__":
    unittest.main()
