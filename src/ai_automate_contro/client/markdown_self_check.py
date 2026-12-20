"""Exercise the same Markdown at streaming, final, and restored widths."""

from __future__ import annotations

from typing import Any

from ai_automate_contro.client.backend import FakeAgentBackend
from ai_automate_contro.client.events import ClientEvent
from ai_automate_contro.client.textual_app import AICTextualApp, MessageBlock
from ai_automate_contro.client.transcript import PAGE_SIZE


async def check_markdown() -> dict[str, Any]:
    checks: dict[str, bool] = {}
    app = AICTextualApp(FakeAgentBackend(response="ok"))
    code = "print('" + "中英" * 22 + "END')"
    plain = "x" * 97 + "POST"
    source = (
        "|任务编号|文件位置|状态|操作人员|处理结果|\n"
        "|---|---|---|---|---|\n"
        "|001|路径示例|完成|张三|**全部通过**|\n\n"
        f"```python\n{code}\n```\n\n{plain}\n\n第一行\n第二行"
    )
    async with app.run_test(size=(38, 28)) as pilot:
        def screen() -> str:
            return "\n".join(strip.text for strip in app.screen._compositor.render_strips())

        def complete() -> bool:
            rendered = screen()
            lines = [line.strip() for line in rendered.splitlines()]
            if ("第一行", "第二行") not in zip(lines, lines[1:]):
                return False
            visible = "".join(rendered.split())
            return all(part in visible for part in (
                "任务编号001", "文件位置路径示例", "状态完成", "操作人员张三", "处理结果全部通过", code, plain,
            ))

        await app._handle_client_event(ClientEvent("assistant_delta", text=source))
        await pilot.pause(0.15)
        checks["stream"] = complete()
        await app._handle_client_event(ClientEvent("assistant_done"))
        await pilot.pause()
        block = app.query_one(".assistant", MessageBlock)
        checks["final"] = complete() and not block.content.hyperlinks
        checks["source"] = block.content.markup == source and app._transcript_records == [("assistant", source)]
        await pilot.resize_terminal(90, 28)
        await pilot.pause()
        checks["wide"] = any("任务编号" in line and "处理结果" in line for line in screen().splitlines())

        for i in range(4 * PAGE_SIZE):
            await app._add_message(f"消息 {i}", role="user")
        await pilot.pause(0.15)
        checks["archived"] = not block.is_attached
        await pilot.resize_terminal(38, 28)
        app._transcript.scroll_home(animate=False)
        await pilot.pause(0.2)
        checks["restored"] = complete() and app.query_one(".assistant", MessageBlock).text == source
        await app._clear_transcript()
        long_cell = "path/" * 22 + "finish"
        await app._add_message(f"|文件|\n|---|\n|{long_cell}|", role="assistant")
        await pilot.pause()
        checks["fold_cell"] = long_cell in "".join(screen().split())

        await app._clear_transcript()
        value = "abc" * 15 + "END"
        table = f"|文件|详情|状态|\n|---|---|---|\n|订单查询明细.json|{value}|完成|"
        source = f"{table}\n\n~~~python\n{code}\n~~~\n\n    x = 42\n\n结束"
        await app._handle_client_event(ClientEvent("assistant_delta", text=source))
        await pilot.pause(0.15)
        checks["long_stream"] = value in "".join(screen().split()) and code in "".join(screen().split())
        await app._handle_client_event(ClientEvent("assistant_done"))
        for width in (38, 60, 100):
            await pilot.resize_terminal(width, 28)
            await pilot.pause()
            lines = [line.strip() for line in screen().splitlines()]
            grid = any("文件" in line and "状态" in line for line in lines)
            compact = "".join("".join(lines).split())
            checks[f"long_cell_{width}"] = (
                grid == (width == 100) and value in compact and code in compact
                and "订单查询明细.json" in compact and "x=42" in compact
                and app._transcript_records == [("assistant", source)]
            )
        await app._clear_transcript()
        await pilot.resize_terminal(38, 28)
        await app._add_message(table.replace(value, "简短"), role="assistant")
        await pilot.pause()
        checks["short_grid"] = any("文件" in line and "状态" in line for line in screen().splitlines())
    return {"name": "textual_client_responsive_markdown", "passed": all(checks.values()), "detail": checks}
