"""Compare short and automatically compressed offline terminal loops."""
from pathlib import Path
from uuid import uuid4

from langchain_core.messages import AIMessage, HumanMessage

from probe_terminal_loop import GOAL, Session, ae, check, ev, read, run
from ai_automate_contro.ai.terminal_tool_registry import AI_TERMINAL_TOOL_SPECS


SUMMARY = "离线历史摘要。请依据当前工作计划和运行记录继续。"


def check_pairs(messages):
    # This fixture issues exactly one call per assistant response.
    seen = set()
    expected = None
    for message in messages:
        if expected is not None:
            check(message["role"] == "tool" and message["tool_call_id"] == expected, expected)
            expected = None
        else:
            check(message["role"] != "tool", "orphan tool result")
            if message.get("tool_calls"):
                call, = message["tool_calls"]
                expected = call["id"]
                check(message["role"] == "assistant" and expected and expected not in seen, expected)
                seen.add(expected)
    check(expected is None, expected)


class ContextSession(Session):
    def __init__(self, root, *, long):
        super().__init__(root)
        self.long = long
        self.groups = ["plan", "execution"]
        self.seeded = self.summarized = False

    def ask(self, task, groups, actions, final=None):
        return super().ask(task, None if groups == self.groups else groups, actions, final)

    def reply(self, body):
        messages = body["messages"]
        number = len(self.model.requests)
        kind = "main" if body.get("tools") else "summary"
        ev._save(self.root, f"request-{number:02}-{kind}", body)
        if kind == "summary":
            prompt, = messages
            check(self.seeded and not self.summarized and self.pending and prompt["role"] == "user"
                  and "AI 终端上下文压缩器" in prompt["content"], "unexpected summary request")
            self.summarized = True
            return SUMMARY

        check_pairs(messages)
        names = [item["function"]["name"] for item in body["tools"]]
        expected = {name for name, spec in AI_TERMINAL_TOOL_SPECS.items()
                    if spec.model_discoverable and spec.group in ("core", *self.groups)}
        check(len(names) == len(expected) and set(names) == expected, (self.groups, names))
        check(messages[0]["role"] == "system", "missing system prompt")
        system = messages[0]["content"]
        if number > 1:
            for value in (GOAL["objective"], *GOAL["constraints"], *GOAL["acceptance"]):
                check(value in system, f"lost {value}")
        if self.pending:
            check(f"当前计划未决运行 run_id={self.pending} status=unknown" in system
                  and "禁止自动重试" in system, f"missing pending notice {self.pending}")
        else:
            check("当前计划未决运行 run_id=" not in system, "stale or premature pending notice")
        if self.seeded:
            check(self.summarized and SUMMARY in messages[1]["content"], "missing automatic summary")
        reply = super().reply(body)
        if isinstance(reply, tuple) and reply[0] == "select_tool_groups":
            self.groups = reply[1]["groups"]
        return reply

    def prepare_debug(self, args):
        if not self.long:
            return super().prepare_debug(args)
        agent = self.agent
        system, tools = agent.summary_middleware.request_inputs(agent._context_state())
        available = agent.context_budget.estimate(system, tools, []).available
        history = [HumanMessage(content="synthetic history " + "x" * int(4 * available * .7)),
                   AIMessage(content="end of synthetic history")]
        agent.graph.update_state(agent._graph_config(), {"messages": history})
        self.seeded = True
        prepared = super().prepare_debug(args)
        archive = Path(agent._context_state()["latest_compression_archive_dir"])
        manifest = read(archive / "manifest.json")
        check(manifest["reason"] == "auto" and manifest["thread_id"] == agent.thread_id
              and (archive / "summary.md").read_text(encoding="utf8") == SUMMARY, manifest)
        agent.close()
        self.agent = ae.terminal.AITerminal(self.root, thread_id=agent.thread_id)
        check(self.agent._context_state()["latest_compression_archive_dir"] == str(archive), archive)
        return prepared

    def exercise(self, url, state, entered, pages):
        super().exercise(url, state, entered, pages)
        check(self.summarized == self.long, "wrong compression path")


def main():
    batch = ev.ROOT / ".keygen/context-loop" / uuid4().hex
    for mode in ("short", "long"):
        run(ContextSession(batch / mode, long=mode == "long"))


if __name__ == "__main__":
    main()
