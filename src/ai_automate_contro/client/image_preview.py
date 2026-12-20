"""Read-only preview of images already attached to the pending message."""

from __future__ import annotations

import asyncio
from typing import Any

from rich.color import Color
from rich.style import Style
from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.screen import ModalScreen
from textual.widgets import Static


def _thumbnail(path: str, columns: int, rows: int) -> tuple[Text, str]:
    # Keep Pillow and file I/O off both the startup path and the UI thread.
    from PIL import Image, ImageOps

    with Image.open(path) as source:
        dimensions = f"{source.width}×{source.height}"
        size = (columns, 2 * rows)
        if source.getexif().get(274) in {5, 6, 7, 8}:
            size = size[::-1]
        source.thumbnail(size)
        image = ImageOps.exif_transpose(source).convert("RGBA")
    background = Image.new("RGB", image.size, "#101214")
    background.paste(image, mask=image.getchannel("A"))
    pixels = background.load()
    preview = Text(no_wrap=True)
    for y in range(0, image.height, 2):
        if y:
            preview.append("\n")
        for x in range(image.width):
            top = pixels[x, y]
            bottom = pixels[x, y + 1] if y + 1 < image.height else (16, 18, 20)
            preview.append("▀", Style.from_color(Color.from_rgb(*top), Color.from_rgb(*bottom)))
    return preview, dimensions


class ImagePreview(ModalScreen[None]):
    DEFAULT_CSS = """
    ImagePreview { padding: 0 1; background: #101214; }
    ImagePreview Static { height: 1; text-wrap: nowrap; text-overflow: ellipsis; color: #a7afba; }
    ImagePreview .name { color: #e7e2d8; }
    ImagePreview .preview {
        height: 1fr;
        content-align: center middle;
        text-wrap: wrap;
        color: #ffb4ab;
    }
    """
    BINDINGS = [
        Binding("escape", "dismiss", "返回", priority=True),
        ("left", "step(-1)", "上一张"),
        ("right", "step(1)", "下一张"),
    ]

    def __init__(self, files: list[dict[str, Any]]) -> None:
        super().__init__()
        self.files = files
        self.index = 0
        self.name_line = Static(classes="name", markup=False)
        self.info = Static(markup=False)
        self.preview = Static(classes="preview", markup=False)

    def compose(self) -> ComposeResult:
        yield self.name_line
        yield self.info
        yield self.preview
        yield Static("Esc 返回  ← → 切换图片" if len(self.files) > 1 else "Esc 返回")

    def on_resize(self) -> None:
        self.call_after_refresh(self._show_image)

    def action_step(self, offset: int) -> None:
        if len(self.files) > 1:
            self.index = (self.index + offset) % len(self.files)
            self._show_image()

    def _show_image(self) -> None:
        if not self.is_current:
            return
        file = self.files[self.index]
        self.name_line.update(f"{self.index + 1}/{len(self.files)}  {file['file_name']}")
        self.info.update(f"{file['mime_type']}  ·  {file['size_bytes']:,} B")
        self.preview.update("载入中…")
        self.run_worker(self._load, exclusive=True, group="thumbnail")

    async def _load(self) -> None:
        file = self.files[self.index]
        columns = min(96, max(1, self.preview.size.width))
        rows = min(32, max(1, self.preview.size.height))
        try:
            image, dimensions = await asyncio.to_thread(_thumbnail, file["stored_path"], columns, rows)
        except Exception as error:
            self.preview.update(f"无法预览图片\n{error}")
            return
        self.info.update(f"{dimensions}  ·  {file['mime_type']}  ·  {file['size_bytes']:,} B")
        self.preview.update(image)
