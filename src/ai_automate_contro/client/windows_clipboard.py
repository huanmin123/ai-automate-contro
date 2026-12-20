"""Access the local Windows clipboard only for interactive, non-SSH clients."""

from __future__ import annotations

import os
import sys

from textual.app import App


def enabled(app: App) -> bool:
    return (
        sys.platform == "win32"
        and app.is_running
        and not app.is_headless
        and not any(os.getenv(key) for key in ("SSH_CLIENT", "SSH_CONNECTION", "SSH_TTY"))
    )


def sequence() -> int:
    from ctypes import windll

    return windll.user32.GetClipboardSequenceNumber()


def check_sequence(expected: int | None) -> None:
    if expected is not None and sequence() != expected:
        raise RuntimeError("剪贴板内容已变化，请重新粘贴。")


def read_text() -> str | None:
    """Leave images and file drops to Pillow, even when text is also present."""
    from ctypes import windll

    import pyperclip

    user32 = windll.user32
    cf_dib, cf_unicode_text, cf_hdrop = 8, 13, 15
    if not user32.IsClipboardFormatAvailable(cf_unicode_text):
        return None
    if any(user32.IsClipboardFormatAvailable(fmt) for fmt in (cf_dib, cf_hdrop, user32.RegisterClipboardFormatW("PNG"))):
        return None
    return pyperclip.paste()


def write_text(text: str) -> None:
    import pyperclip

    pyperclip.copy(text)
