"""Offline Textual checks for draft navigation and image path completion."""

from __future__ import annotations

import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from typing import Any
from unittest.mock import patch

from ai_automate_contro.client.backend import FakeAgentBackend
from ai_automate_contro.client.events import ClientEvent
from ai_automate_contro.client.path_completion import ImagePathPanel
from ai_automate_contro.client.textual_app import AICTextualApp, Composer


async def check_paths() -> dict[str, Any]:
    checks: dict[str, bool] = {}
    with TemporaryDirectory(prefix="aic-path-") as tmp:
        root = Path(tmp)
        directory = root / "中文 目录"
        directory.mkdir()
        for name in ("一.png", "二.jpg", "日志.txt"):
            (directory / name).touch()
        app = AICTextualApp(FakeAgentBackend(), project_root=root)
        async with app.run_test(size=(40, 16)) as pilot:
            composer = app.query_one(Composer)

            async def complete(text: str) -> None:
                composer.load_text(text)
                await pilot.press("ctrl+end", "tab")
                for _ in range(40):
                    await pilot.pause(0.02)
                    if not isinstance(app.screen, ImagePathPanel) or app.screen.rows:
                        break

            composer.load_text("长行" * 30 + "\n结尾")
            await pilot.press("ctrl+end")
            checks["end"] = composer.cursor_location == (1, 2)
            await pilot.press("ctrl+home")
            checks["home"] = composer.cursor_location == (0, 0)
            await complete("/image 中")
            checks["directory"] = composer.text.replace("\\", "/") == "/image 中文 目录/"
            await complete("/image 中文 目录/")
            checks["images"] = isinstance(app.screen, ImagePathPanel) and app.screen.rows == ["一.png", "二.jpg"]
            await pilot.press("down", "enter")
            checks["choice"] = composer.text == "/image 中文 目录/二.jpg" and not app._queue
            await complete(f'/image "{directory.as_posix()}/一"')
            checks["absolute"] = composer.text == f'/image "{directory.as_posix()}/一.png"'
            await complete("/image 中文 目录/")
            await pilot.press("escape")
            checks["escape"] = composer.has_focus and composer.text == "/image 中文 目录/"
            await complete("/image 中文 目录/")
            await app._handle_client_event(ClientEvent("context_updated", data={"thread_id": "different"}))
            await pilot.pause()
            checks["thread"] = composer.has_focus and composer.text == "/image 中文 目录/"
            gate = Event()

            def delayed(root: Path, value: str) -> list[str]:
                gate.wait(timeout=2)
                return ["迟到.png"]

            with patch("ai_automate_contro.client.path_completion._image_candidates", delayed):
                composer.load_text("/image 迟")
                await pilot.press("ctrl+end", "tab", "escape")
                composer.load_text("新草稿")
                gate.set()
                await asyncio.sleep(0)
                await pilot.pause()
                checks["cancel"] = composer.has_focus and composer.text == "新草稿" and not app._transcript_records
    return {"name": "textual_client_path_completion", "passed": all(checks.values()), "detail": checks}
