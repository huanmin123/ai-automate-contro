"""Run one isolated blind case with feedback after literal pipe misses."""
import json
from unittest.mock import patch

import probe_blind_terminal as blind


SEARCH = "grep_project_text"
HINT = ("本次按固定文本查找，竖线也按原文匹配。若要匹配多个备选词，"
        "可用 literal=false 和正则表达式，注意转义词中的正则特殊字符。")


def feedback(raw):
    result = json.loads(raw)
    if (result.get("ok") is True and result.get("executed") is not False
            and result.get("literal") is True and result["match_count"] == 0
            and "|" in result["pattern"] and "hint" not in result):
        return json.dumps(dict(result, hint=HINT), ensure_ascii=False)
    return raw


class SearchTrial(blind.Trial):
    def invoke(self, name, handler, /, **args):
        if name == SEARCH:
            return super().invoke(name, lambda **kw: feedback(handler(**kw)), **args)
        return super().invoke(name, handler, **args)


class SearchTransport(blind.BlindTransport):
    recorded = 0

    def reference_metadata(self, request, name, identifier):
        if name == SEARCH:
            return dict(id=identifier)
        return super().reference_metadata(request, name, identifier)

    def check_body(self, body):
        super().check_body(body)
        trace = self.trial.trace
        start, self.recorded = self.recorded, len(trace)
        if not any(t["name"] == SEARCH for t in trace[start:]):
            return
        messages = body["messages"]
        index = len(messages)
        while index and messages[index - 1]["role"] == "tool":
            index -= 1
        blind.save(self.trial.root, f"search-out-{self.responses + 1:02}", dict(
            first=start + 1, last=len(trace), messages=messages[max(0, index - 1):]))


def run(root, case, key, *, sender=None):
    # Each case owns its process, including the terminal's existing patches.
    with patch.object(blind, "Trial", SearchTrial), patch.object(blind, "BlindTransport", SearchTransport):
        return blind.run(root, case, key, sender=sender)
