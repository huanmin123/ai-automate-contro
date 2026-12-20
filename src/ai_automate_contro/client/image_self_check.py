"""Exercise actual image decoding and preview navigation without a model."""

from __future__ import annotations

import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from typing import Any
from unittest.mock import Mock, patch

from PIL import Image, ImageGrab

from ai_automate_contro.ai import terminal_commands
from ai_automate_contro.ai.image_attachments import MAX_IMAGE_ATTACHMENTS, image_attachment_from_metadata
from ai_automate_contro.client import image_preview
from ai_automate_contro.client.backend import AITerminalBackend
from ai_automate_contro.client.events import ClientEvent
from ai_automate_contro.client.image_preview import ImagePreview
from ai_automate_contro.client.textual_app import AICTextualApp, Composer


async def check_images() -> dict[str, Any]:
    checks: dict[str, bool] = {}
    with TemporaryDirectory() as directory:
        root = Path(directory).resolve()
        paths = []
        for name, color in (("示例 [red].png", "red"), ("第二张.png", "blue")):
            source = root / name
            Image.new("RGB", (240, 120), color).save(source)
            paths.append(str(source))

        backend = AITerminalBackend(root, thread_id="test")
        app = AICTextualApp(backend, project_root=root)
        async with app.run_test(size=(48, 16)) as pilot:
            composer = app.query_one(Composer)
            composer.text = "草稿"
            with patch.object(ImageGrab, "grabclipboard", return_value=paths):
                await pilot.press("ctrl+v")
                await app.workers.wait_for_complete()
            await pilot.pause()
            files = (await backend.status_snapshot())["pending_image_files"]
            checks["cold_paste"] = (
                backend._terminal is None and len(files) == 2
                and "[图片 #1]" in composer.text and "[图片 #2]" in composer.text
            )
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
        checks.update(await _check_delayed_paste(root, files[0]))
        checks.update(await _check_staged_handoff(root, paths))
    return {"name": "textual_client_image_preview", "passed": all(checks.values()), "detail": checks}


async def _check_staged_handoff(root: Path, paths: list[str]) -> dict[str, bool]:
    """Exercise pre-init staging, retry, and the fork between Esc and the next turn."""
    checks: dict[str, bool] = {}
    # The CLI accepts an explicitly empty --thread. Its images must still
    # appear in the status consumed by F3 before the first send.
    unnamed = AITerminalBackend(root, thread_id="")
    with patch.object(ImageGrab, "grabclipboard", return_value=paths[:1]):
        register = await unnamed.prepare_clipboard_images(lambda: None)
        placeholders = register()
    snapshot = await unnamed.status_snapshot()
    checks["unnamed_preview"] = (
        placeholders == ["[图片 #1]"] and snapshot.get("pending_attachments") == 1
        and [item["original_path"] for item in snapshot.get("pending_image_files", [])] == paths[:1]
    )
    await unnamed.close()

    backend = AITerminalBackend(root, thread_id="draft")
    backend._needs_intervention_fork = True
    backend._last_stable_state = {"messages": []}
    with patch.object(ImageGrab, "grabclipboard", side_effect=[[path] for path in paths]):
        for number in (1, 2):
            commit = await backend.prepare_clipboard_images(lambda: None)
            checks[f"staged_{number}"] = commit() == [f"[图片 #{number}]"]
    staged = (await backend.status_snapshot())["pending_image_files"]
    with patch.object(ImageGrab, "grabclipboard", return_value=paths * 2):
        try:
            await backend.prepare_clipboard_images(lambda: None)
        except ValueError as error:
            checks["staged_capacity"] = (
                "最多只能附加" in str(error)
                and (await backend.status_snapshot())["pending_image_files"] == staged
            )
        else:
            checks["staged_capacity"] = False
    await backend._prepare_interrupted_terminal_for_next_turn()
    checks["staged_fork"] = (
        backend.thread_id == "draft-intervention-1"
        and [item["original_path"] for item in staged] == paths
        and all(Path(item["stored_path"]).parent.parent.name == backend.thread_id for item in staged)
    )

    # Keep the real terminal's registration logic, substituting only initialization
    # and graph state so this check requires no key or model.
    class LocalTerminal(terminal_commands.AITerminalCommandsMixin):
        def __init__(self):
            self._pending_attachments = []
            self._pending_attachment_placeholder_required = []
            self.graph = Mock()

        def _graph_config(self):
            return {}

        def close(self):
            pass

    terminal = LocalTerminal()
    with patch("ai_automate_contro.ai.terminal.AITerminal", side_effect=[RuntimeError("init failed"), terminal]):
        try:
            await asyncio.to_thread(backend._require_terminal)
        except RuntimeError as error:
            checks["staged_retry"] = (
                str(error) == "init failed" and backend._terminal is None
                and (await backend.status_snapshot())["pending_image_files"] == staged
            )
        else:
            checks["staged_retry"] = False
        for _ in range(2):
            await asyncio.to_thread(backend._require_terminal)
    checks["handoff_once"] = (
        [item.to_dict() for item in terminal._pending_attachments] == staged
        and terminal._pending_attachment_placeholder_required == [False, False]
        and not backend._staged_images and terminal.graph.update_state.call_count == 1
    )
    await backend.close()
    return checks


async def _check_delayed_paste(root: Path, metadata: dict[str, Any]) -> dict[str, bool]:
    """Pause only the clipboard read. Use production registration and UI guards."""
    attachment = image_attachment_from_metadata(metadata)
    checks: dict[str, bool] = {}

    class Terminal(terminal_commands.AITerminalCommandsMixin):
        def __init__(self):
            self.project_root = root
            self.thread_id = "test"
            self._pending_attachments = []
            self._pending_attachment_placeholder_required = []

        def client_status_snapshot(self):
            return {"thread_id": self.thread_id, "pending_attachments": len(self._pending_attachments)}

        def close(self):
            pass

    class Local(AITerminalBackend):
        async def stream(self, message):
            yield ClientEvent("assistant_delta", text="已收到")
            yield ClientEvent("assistant_done")

    backend = Local(root, thread_id="test")
    terminal = backend._terminal = Terminal()
    app = AICTextualApp(backend, project_root=root)
    async with app.run_test(size=(70, 20)) as pilot:
        composer = app.query_one(Composer)
        for action in ("edit", "cursor", "focus", "turn", "thread", "capacity", "valid"):
            started, release = Event(), Event()

            def read(*args, **kwargs):
                started.set()
                if not release.wait(5):
                    raise TimeoutError("clipboard self-check timed out")
                return [attachment]

            composer.load_text("原草稿")
            await pilot.pause()
            with patch.object(terminal_commands, "attach_clipboard_images", read):
                await pilot.press("ctrl+v")
                try:
                    assert await asyncio.to_thread(started.wait, 2), (action, app._transcript_records[-2:], composer.has_focus)
                    if action == "edit":
                        composer.load_text("新草稿")
                    elif action == "cursor":
                        composer.move_cursor((0, 1))
                    elif action == "focus":
                        await pilot.press("f1", "escape")
                    elif action == "turn":
                        await pilot.press("enter")
                        await pilot.pause()
                        composer.load_text("原草稿")
                        assert not app._busy and app._turn_sequence
                    elif action == "thread":
                        terminal.thread_id = "other"
                    elif action == "capacity":
                        terminal._pending_attachments.extend([attachment] * MAX_IMAGE_ATTACHMENTS)
                        terminal._pending_attachment_placeholder_required.extend([False] * MAX_IMAGE_ATTACHMENTS)
                    await pilot.pause()
                    draft = composer.text
                finally:
                    release.set()
                await app.workers.wait_for_complete()
                await pilot.pause()
            count = MAX_IMAGE_ATTACHMENTS if action == "capacity" else int(action == "valid")
            checks["late_" + action] = (
                len(terminal._pending_attachments) == count
                and len(terminal._pending_attachment_placeholder_required) == count
                and ("[图片 #1]" in composer.text if action == "valid" else composer.text == draft)
            )
            terminal.thread_id = "test"
            terminal._pending_attachments.clear()
            terminal._pending_attachment_placeholder_required.clear()
    return checks
