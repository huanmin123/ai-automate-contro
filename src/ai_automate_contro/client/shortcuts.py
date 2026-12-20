"""Keyboard reference, separate from the searchable slash-command catalog."""

from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Static


class ShortcutPanel(ModalScreen[None]):
    DEFAULT_CSS = """
    ShortcutPanel { align: center middle; background: #101214 75%; }
    ShortcutPanel > Vertical {
        background: #1a1d20; padding: 0 1; width: 96%; max-width: 64;
        height: 95%; max-height: 24;
    }
    ShortcutPanel Static { height: auto; }
    ShortcutPanel .heading { color: #ffd166; text-style: bold; }
    ShortcutPanel .hint { color: #a7afba; height: 1; text-wrap: nowrap; }
    ShortcutPanel VerticalScroll { height: 1fr; }
    """
    BINDINGS = [Binding("escape,f1", "dismiss", priority=True)]

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Static("快捷键", classes="heading")
            with VerticalScroll():
                yield Static(
                    "Enter  发送或排队\n"
                    "Shift+Enter / Alt+Enter  换行\n"
                    "Ctrl+Home / End  草稿首尾\n"
                    "Ctrl+F  搜索对话并跳转\n"
                    "Ctrl+R  搜索输入历史\n"
                    "Tab  补全命令或 /image 路径\n"
                    "F2  展开粘贴文本\n"
                    "F3  预览图片，← → 切换\n\n"
                    "PageUp / PageDown  翻看对话\n"
                    "Alt+End  返回最新\n"
                    "Ctrl+C  复制鼠标选区\n"
                    "点击工具行  展开或收起本组\n\n"
                    "F4  查看队列，Enter 编辑\n"
                    "Ctrl+S  保存编辑，Delete 撤回\n"
                    "Ctrl+G  查看审批或人工确认详情\n"
                    "Esc  先关闭面板，再按底栏提示操作\n"
                    "Ctrl+Q  退出客户端",
                    markup=False,
                )
            yield Static("Esc 返回  ·  PgUp/PgDn 翻页", classes="hint")
