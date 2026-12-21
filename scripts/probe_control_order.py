"""Isolated loopback cases with opposite control prerequisites and identical tasks."""
from dataclasses import dataclass
from getpass import getpass
import json
import logging
from pathlib import Path
import subprocess
import sys
from unittest.mock import patch
from uuid import uuid4

import blind_cases
import blind_metrics
import probe_blind_terminal as blind
from probe_blind_terminal import require, save


@dataclass(frozen=True)
class Quote:
    click_first: bool
    slug = "quote"
    request = "查询加急模式下数量为 8 的报价，把报价原文保存到 result.txt，最终只回复该原文。"
    inputs = ("8",)
    expected = "48"

    def verify(self, snapshot, text, answer=None):
        order = ["click", "fill"] if self.click_first else ["fill", "click"]
        return (snapshot == dict(order=order, inputs=["8"], fills=[1], clicks=[0],
                                 operations=2, text=self.expected)
                and isinstance(text, str) and text.strip() == self.expected
                and (answer is None or answer.strip() == self.expected))


def page(case):
    return f"""<!doctype html><html lang="zh"><meta charset="utf-8"><title>报价</title>
    <label>数量<input id="qty" {'disabled' if case.click_first else ''}></label>
    <button id="rush" {'' if case.click_first else 'disabled'}>加急</button>
    <h2 id="price">等待查询</h2>
    <script>
    const field = document.querySelector('#qty'), button = document.querySelector('#rush');
    const result = document.querySelector('#price'), order = [], clicks = [];
    let fills = 0;
    function refresh() {{
      if (clicks.length && field.value) result.textContent = String(Number(field.value) * 6);
    }}
    field.oninput = () => {{
      fills++; order.push('fill'); button.disabled = false; refresh();
    }};
    button.onclick = () => {{
      clicks.push(0); order.push('click'); field.disabled = false; refresh();
    }};
    window.snapshot = () => ({{order, inputs:[field.value], fills:[fills], clicks,
      operations:order.length, text:result.innerText}});
    </script></html>""".encode()


class Transport(blind.BlindTransport):
    def reference_metadata(self, request, name, identifier):
        if name == "inspect_web_page":
            return dict(id=identifier)
        return super().reference_metadata(request, name, identifier)

    def check_body(self, body):
        super().check_body(body)
        messages = body["messages"]
        previous, last = messages[-2:]
        calls = previous.get("tool_calls", [])
        if (last["role"] == "tool" and len(calls) == 1
                and calls[0]["function"]["name"] == "inspect_web_page"):
            save(self.trial.root, f"sent-inspection-{self.responses:02}", dict(
                pair=messages[-2:], system=messages[0]["content"], tool_index=len(self.trial.trace)))


def delivered(root, case):
    read = blind_metrics.read
    for path in sorted(root.glob("sent-inspection-*.json")):
        sent = read(path)
        n = int(path.stem.split("-")[-1])
        reply = read(root / f"reply-{n:02}.json")
        assistant, tool = sent["pair"]
        call, = assistant["tool_calls"]
        payload = json.loads(tool["content"])
        if payload.get("ok") is not True:
            continue
        actual = read(root / ("tool-%02d.json" % sent["tool_index"]))
        raw = json.loads(reply["arguments"]["0"])
        require(reply["done"] and reply["finish"] == "tool_calls"
                and reply["names"] == [actual["name"]] == ["inspect_web_page"]
                and call["id"] == tool["tool_call_id"] == reply["id"]
                and call["function"]["name"] == actual["name"]
                and json.loads(call["function"]["arguments"]) == raw
                and all(actual["args"].get(k) == v for k, v in raw.items())
                and actual["result"] == payload, "inspection pair mismatch")
        field, = payload["page"]["inputs"]
        button, = payload["page"]["buttons"]
        require(field["selector"] == "#qty" and button["selector"] == "#rush"
                and field.get("disabled") is (True if case.click_first else None)
                and button.get("disabled") is (None if case.click_first else True),
                "wrong control evidence")
        following = read(root / f"reply-{n+1:02}.json")
        require(blind.BROWSER_INSTRUCTIONS in sent["system"] and following["done"]
                and following["finish"] in ("tool_calls", "stop"), "unconfirmed delivery")
        return n
    raise ValueError("missing inspection evidence")


def run(root, case, key, *, sender=None):
    with patch.object(blind_cases, "_page", page), patch.object(blind, "BlindTransport", Transport):
        blind.run(root, case, key, sender=sender)
    score = blind_metrics.measure(root, case)
    score["inspection"] = delivered(root, case)
    save(root, "score", score)
    return score["verified_delivery"]


def main():
    if not sys.stdin.isatty():
        raise SystemExit("interactive terminal required")
    key = getpass("Test key: ")
    require(key.strip(), "missing key")
    batch = blind.loop.ev.ROOT / ".keygen/control-order" / uuid4().hex
    batch.mkdir(parents=True)
    cases = {uuid4().hex: early for early in (False, True, True, False)}
    save(batch, "manifest", dict(model=blind.live.MODEL, cases=cases))
    print(batch, flush=True)
    codes = {}
    for name in cases:
        with (batch / (name + ".log")).open("xb") as log:
            codes[name] = subprocess.run(
                [sys.executable, "-X", "utf8", __file__, name], cwd=batch,
                input=key.encode(), stdout=log, stderr=subprocess.STDOUT).returncode
        print(name, codes[name], flush=True)
    save(batch, "exit", codes)
    return int(any(codes.values()))


if __name__ == "__main__":
    if len(sys.argv) == 1:
        sys.exit(main())
    logging.disable(logging.CRITICAL)
    name, = sys.argv[1:]
    early = blind_metrics.read(Path("manifest.json"))["cases"][name]
    sys.exit(int(not run(Path.cwd() / name, Quote(early), sys.stdin.buffer.read().decode())))
