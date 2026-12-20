"""Exercise actual image decoding and preview navigation without a model."""

from __future__ import annotations

import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from typing import Any
from unittest.mock import patch

from PIL import Image

from ai_automate_contro.ai.image_attachments import attach_image_file
from ai_automate_contro.client import image_preview
from ai_automate_contro.client.backend import FakeAgentBackend
from ai_automate_contro.client.events import ClientEvent
from ai_automate_contro.client.image_preview import ImagePreview
from ai_automate_contro.client.textual_app import AICTextualApp, Composer


async def check_images() -> dict[str, Any]:
    checks: dict[str, bool] = {}
    with TemporaryDirectory() as directory:
        root = Path(directory)
        files = []
        for name, color in (("示例 [red].png", "red"), ("第二张.png", "blue")):
            source = root / name
            Image.new("RGB", (240, 120), color).save(source)
            files.append(attach_image_file(root, "test", source).to_dict())

        class Images(FakeAgentBackend):
            attached = False

            async def attach_clipboard_images(self) -> list[str]:
                self.attached = True
                return ["[图片 #1]", "[图片 #2]"]

            async def status_snapshot(self) -> dict[str, Any]:
                return {
                    "thread_id": "test",
                    "pending_attachments": len(files) if self.attached else 0,
                    "pending_image_files": files if self.attached else [],
                }

        backend = Images()
        app = AICTextualApp(backend, project_root=root)
        async with app.run_test(size=(48, 16)) as pilot:
            composer = app.query_one(Composer)
            composer.text = "草稿"
            await pilot.press("ctrl+v")
            await pilot.pause()
            composer.move_cursor((0, 1))
            draft = composer.text
            await pilot.press("f3")
            panel = app.screen

            async def painted(marker: str) -> bool:
                for _ in range(40):
                    if marker in str(panel.preview.content):
                        return True
                    await pilot.pause(0.025)
                return False

            checks["clipboard"] = isinstance(panel, ImagePreview) and await painted("▀")
            checks["metadata"] = "示例 [red].png" in str(panel.name_line.content) and "240×120" in str(panel.info.content)
            checks["red"] = panel.preview.content.spans[0].style.color.triplet.red == 255
            await pilot.press("right")
            checks["blue"] = panel.index == 1 and await painted("▀") and panel.preview.content.spans[0].style.color.triplet.blue == 255
            await pilot.resize_terminal(32, 10)
            await pilot.pause()
            checks["resize"] = await painted("▀") and len(str(panel.preview.content).splitlines()) <= panel.preview.size.height
            await pilot.press("left", "escape")
            checks["draft"] = composer.has_focus and composer.text == draft and composer.cursor_location == (0, 1)
            await app._handle_client_event(ClientEvent("error", text="发送失败"))
            await pilot.press("f3")
            panel = app.screen
            checks["retained"] = isinstance(panel, ImagePreview) and await painted("▀")
            await app._handle_client_event(ClientEvent("context_updated", data={"thread_id": "test", "pending_attachments": 0}))
            await pilot.press("f3")
            checks["sent"] = app.screen is app.default_screen and composer.has_focus

            await app._handle_client_event(ClientEvent("context_updated", data=await backend.status_snapshot()))
            started, release = Event(), Event()
            render = image_preview._thumbnail

            def slow(*args):
                started.set()
                release.wait(3)
                return render(*args)

            with patch.object(image_preview, "_thumbnail", slow):
                try:
                    await pilot.press("f3")
                    rendering = await asyncio.to_thread(started.wait, 1)
                    await pilot.press("escape")
                    checks["cancel"] = rendering and composer.has_focus and composer.text == draft
                finally:
                    release.set()

            invalid = {**files[0], "stored_path": str(root / "missing.png")}
            await app._handle_client_event(ClientEvent("context_updated", data={
                "thread_id": "test", "pending_attachments": 1, "pending_image_files": [invalid],
            }))
            await pilot.press("f3")
            panel = app.screen
            checks["missing"] = await painted("missing.png")
            await app._handle_client_event(ClientEvent("context_updated", data={"thread_id": "other"}))
            await pilot.pause()
            checks["switched"] = composer.has_focus and app.screen is app.default_screen and composer.text == draft
    return {"name": "textual_client_image_preview", "passed": all(checks.values()), "detail": checks}
