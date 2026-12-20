"""Offline checks for long paste, edit history and submission."""

from __future__ import annotations

from typing import Any

from textual.events import Paste

from ai_automate_contro.client.backend import FakeAgentBackend
from ai_automate_contro.client.textual_app import AICTextualApp, Composer


async def check_paste() -> dict[str, Any]:
    from ai_automate_contro.client.self_check import _wait_until_idle

    checks: dict[str, bool] = {}
    app = AICTextualApp(FakeAgentBackend(response="ok"))
    raw = "\n".join(f"第{n}行日志" for n in range(120))
    async with app.run_test(size=(48, 16)) as pilot:
        composer = app.query_one(Composer)

        async def paste(text: str) -> None:
            composer.post_message(Paste(text))
            await pilot.pause()

        height = app.query_one("#transcript").region.height
        await paste(raw)
        label = composer.text
        checks["compact"] = (
            "120 行" in label and "F2" in label and composer.size.height == 1
            and app.query_one("#transcript").region.height >= height
        )
        await paste(raw)
        checks["duplicates"] = composer.expanded_text == raw * 2
        await pilot.press("backspace")
        checks["delete"] = composer.text == label and composer.expanded_text == raw
        await pilot.press("ctrl+z")
        checks["undo"] = composer.expanded_text == raw * 2
        await pilot.press("ctrl+y")
        checks["redo"] = composer.expanded_text == raw
        await pilot.press("ctrl+x")
        checks["cut_last_line"] = not composer.text and app.clipboard == raw
        await pilot.press("ctrl+z")
        checks["undo_cut"] = composer.expanded_text == raw
        await paste(label)
        checks["literal"] = composer.expanded_text == raw + label
        composer.move_cursor((0, 0))
        await paste("前缀\n")
        checks["move"] = composer.expanded_text == "前缀\n" + raw + label
        await pilot.press("f2")
        checks["expand"] = composer.text == "前缀\n" + raw + label
        composer.text = label
        checks["reset"] = composer.expanded_text == label
        composer.clear()
        for short in ("x" * 1000, "\n".join("行" for _ in range(10)), "/reject " + raw):
            await paste(short)
            checks[f"literal_{len(short)}"] = composer.text == short
            composer.clear()
        await paste("x" * 1001)
        checks["long_line"] = "1001 字符" in composer.text and composer.expanded_text == "x" * 1001
        composer.clear()
        await paste(raw)
        await pilot.press("enter")
        await _wait_until_idle(app, pilot)
        checks["submitted"] = ("user", raw) in app._transcript_records
        await pilot.press("up")
        checks["history"] = composer.text == raw
        composer.clear()
        app._busy = True
        await paste(raw)
        await pilot.press("enter")
        checks["queued"] = list(app._queue) == [raw] and not composer.text
        app._busy = False
    return {"name": "textual_client_folded_paste", "passed": all(checks.values()), "detail": checks}
