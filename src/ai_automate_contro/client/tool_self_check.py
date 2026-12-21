"""Offline checks for per-group detail toggles and compact tool results."""

from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from ai_automate_contro.client.backend import FakeAgentBackend
from ai_automate_contro.client.events import ClientEvent
from ai_automate_contro.client.textual_app import AICTextualApp, Composer, ToolBlock
from ai_automate_contro.client.transcript import PAGE_SIZE


async def check_tools() -> dict[str, Any]:
    app = AICTextualApp(FakeAgentBackend(response="ok"))
    checks: dict[str, bool] = {}
    async with app.run_test(size=(58, 24)) as pilot:
        composer = app.query_one(Composer)
        composer.text = "保留输入"
        transcript = app._transcript
        await app._handle_client_event(ClientEvent(
            "tool_finished", title="read_project_file_slice", text="lines=3 path=项目 文档.md",
            data={"result": {"text": "详情标记"}},
        ))
        await app._handle_client_event(ClientEvent("tool_finished", title="grep_project_text", text="matches=2"))
        await pilot.pause()
        first, second = app.query(ToolBlock)
        checks["compact"] = (
            "项目 文档.md · 3 行" in first.text and "2 处匹配" in second.text
            and first.region.height == second.region.height == 1 and "▸" in str(first.content)
        )
        records = list(app._transcript_records)
        await pilot.click(first)
        await pilot.pause()
        checks["local"] = first.expanded and "详情标记" in first.text and not second.expanded
        checks["export"] = records == app._transcript_records and "lines=3" in records[0][1]
        checks["draft"] = composer.has_focus and composer.text == "保留输入"
        await pilot.click(first)
        await pilot.pause()
        checks["collapse"] = not first.expanded and first.region.height == 1
        await pilot.click(first)
        for i in range(PAGE_SIZE * 4):
            await app._add_message(str(i), role="user")
        await pilot.pause(0.15)
        checks["archived"] = not transcript.query(ToolBlock)
        transcript.scroll_home(animate=False)
        await pilot.pause(0.15)
        restored, other = app.query(ToolBlock)
        checks["restored"] = restored.expanded and "详情标记" in restored.text and not other.expanded
        await app._handle_local_command("/details")
        await pilot.pause()
        checks["all"] = restored.expanded and other.expanded
        await app._handle_local_command("/details")
        await pilot.pause()
        checks["reset"] = not restored.expanded and not other.expanded
        await app._clear_transcript()
        await app._handle_client_event(ClientEvent("tool_started", title="run_plan"))
        await pilot.pause()
        live = app.query_one(ToolBlock)
        await pilot.click(live)
        await app._handle_client_event(ClientEvent(
            "tool_finished", title="run_plan", text="error=失败标记", data={"ok": False},
        ))
        await app._handle_client_event(ClientEvent("tool_finished", title="run_plan", text="ok=true"))
        await pilot.pause()
        checks["live"] = live.expanded and "失败标记" in live.text and live.has_class("tool-failed")
        await pilot.click(live)
        await pilot.pause()
        checks["failure"] = not live.expanded and "失败 1" in live.text and "失败标记" in live.text
        await app._clear_transcript()
        await pilot.resize_terminal(38, 16)
        name = "read_project_file_slice"
        path = "plans/" + "多级目录/" * 17 + "订单明细.json"
        args = {"path": path.replace("/", "\\"), "start_line": 99, "line_count": 80}
        await app._handle_client_event(ClientEvent(
            "tool_started", title=name, text="(path=plans/...)", data={"arguments": args},
        ))
        await pilot.pause()
        read = app.query_one(ToolBlock)

        def filename_visible() -> bool:
            return read.region.height == 1 and any(
                "订单明细.json" in line.text for line in app.screen._compositor.render_strips()
            )

        checks["read_start"] = filename_visible() and "start_line=99 · line_count=80" in read.text
        summary = "lines=0 path=plans/..."
        await app._handle_client_event(ClientEvent(
            "tool_finished", title=name, text=summary,
            data={"arguments": args, "result": {"relative_path": path, "line_count": 0}},
        ))
        await pilot.pause()
        records = list(app._transcript_records)
        checks["read_done"] = filename_visible() and "订单明细.json · 0 行 · plans/" in read.text
        await pilot.click(read)
        await pilot.pause()
        checks["read_detail"] = path in read.text and summary in records[-1][1] and records == app._transcript_records
        await pilot.click(read)
        await pilot.pause()
        for ok in (False, True):
            result = {"relative_path": path, "line_count": 8} if ok else {"error": "读取被拒绝"}
            await app._handle_client_event(ClientEvent(
                "tool_finished", title=name, text=summary, data={"ok": ok, "result": result},
            ))
        checks["read_error"] = "读取被拒绝" in read.text and "失败 1" in read.text
        await app._clear_transcript()
        output = "output/" + "路径" * 60
        await app._handle_client_event(ClientEvent(
            "tool_finished", title="run_plan", text=f"status=failed output={output} error=文件不存在",
            data={"ok": False, "result": {"error": "文件不存在", "output_dir": output}},
        ))
        await pilot.pause()
        checks["failure_first"] = any(
            "文件不存在" in line.text for line in app.screen._compositor.render_strips()
        ) and output in app._transcript_records[-1][1]
        await app._clear_transcript()
        for marker in ("首个调用", "第二次调用"):
            await app._handle_client_event(ClientEvent(
                "tool_finished", title="run_plan", text="ok=true",
                data={"result": {"items": ["开头"] + ["行"] * 250 + [marker] + ["行"] * 250 + ["末尾"]}},
            ))
        await pilot.pause()
        group = app.query_one(ToolBlock)
        await pilot.click(group)
        await pilot.pause()
        checks["preview"] = (
            not app._show_tool_details and group.text.count("/export") == 2
            and group.text.count("开头") == group.text.count("末尾") == 2
            and "首个调用" not in group.text and "第二次调用" not in group.text
        )
        with TemporaryDirectory() as directory:
            exported = app._export_transcript(str(Path(directory) / "result.md")).read_text(encoding="utf-8")
        checks["full_export"] = (
            exported.count("首个调用") == exported.count("第二次调用") == 1
            and exported.index("首个调用") < exported.index("第二次调用") and "/export" not in exported
        )
        await app._clear_transcript()
        large = "a" * 10000 + "中段错误" + "b" * 10000
        for ok in (True, False):
            await app._handle_client_event(ClientEvent(
                "tool_finished", title="run_plan", data={"ok": ok, "result": {"text": large}},
            ))
        await app._handle_local_command("/details")
        await pilot.pause()
        details = app.query_one(ToolBlock).text
        checks["long_line_and_error"] = details.count("/export") == 1 and details.count(large) == 1
        await app._clear_transcript()
        await pilot.resize_terminal(26, 14)
        app._busy = True
        await app._handle_client_event(ClientEvent("tool_started", title="run_plan"))
        first_label = app._status_message
        await app._handle_client_event(ClientEvent("tool_started", title="grep_project_text"))
        await app._handle_client_event(ClientEvent("tool_started", title="run_plan"))
        checks["stable_tools"] = first_label == app._status_message
        await app._handle_client_event(ClientEvent("tool_finished", title="run_plan"))
        checks["next_tool"] = first_label != app._status_message
        await app._handle_client_event(ClientEvent("tool_finished", title="grep_project_text"))
        checks["remaining_tool"] = first_label == app._status_message
        app._start_thinking_indicator("正在检查非常长的任务提示和路径")
        await pilot.pause()
        checks["narrow_escape"] = any("Esc 中断" in line.text for line in app.screen._compositor.render_strips())
        app._mark_active_tools_interrupted()
        app._busy = False
    return {"name": "textual_client_tool_groups", "passed": all(checks.values()), "detail": checks}
