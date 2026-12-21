"""Display labels for the compact client. Export and detail text stay independent."""

from __future__ import annotations

from functools import cache
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Any

from rich.text import Text


TOOL_ACTIONS = {
    "add_schedule": "添加定时任务",
    "disable_schedule": "停用定时任务",
    "enable_schedule": "启用定时任务",
    "remove_schedule": "删除定时任务",
    "list_schedules": "查看定时任务",
    "run_schedule_now": "执行定时任务",
    "find_debug_workspace": "查找调试工作区",
    "list_debug_workspaces": "查看调试工作区",
    "inject_debug_steps": "插入调试步骤",
    "patch_debug_workspace_json": "更新调试配置",
    "prepare_failure_debug_workspace": "准备故障调试",
    "propose_debug_fix": "拟定修复方案",
    "read_debug_workspace": "读取调试工作区",
    "write_debug_workspace_file": "写入调试文件",
    "read_compression_archive": "读取会话归档",
    "inspect_web_page": "检查网页",
    "inspect_desktop": "检查桌面",
    "select_tool_groups": "选择工具",
    "grep_project_text": "搜索项目",
    "read_project_file_slice": "读取文件",
    "list_plan_packages": "查找计划包",
    "read_plan_package": "读取计划包",
    "create_plan_package": "创建计划包",
    "write_plan_package_file": "写入计划文件",
    "import_plan_resource_file": "导入资源",
    "review_plan_quality": "检查计划质量",
    "validate_plan": "校验计划",
    "run_plan": "运行计划",
    "update_work_plan": "更新工作计划",
    "read_latest_run_report": "读取运行报告",
    "read_latest_run_state": "查看运行状态",
    "read_run_events": "读取运行事件",
    "read_run_log": "读取运行日志",
    "list_output_artifacts": "查找输出文件",
    "read_output_artifact": "读取输出文件",
    "export_local_file": "导出文件",
    "analyze_latest_run_failure": "分析失败原因",
    "create_debug_workspace": "创建调试工作区",
    "run_debug_plan": "运行调试计划",
    "validate_debug_plan": "校验调试计划",
    "generate_debug_patch": "生成调试补丁",
    "apply_debug_patch_after_approval": "应用调试补丁",
}


@cache
def client_version() -> str:
    try:
        return version("ai-automate-contro")
    except PackageNotFoundError:
        # A source checkout may run without installing the project itself.
        import tomllib

        src = Path(__file__).resolve().parents[2]
        manifest = src.parent / "pyproject.toml"
        if src.name == "src" and manifest.is_file():
            with manifest.open("rb") as stream:
                return tomllib.load(stream)["project"]["version"]
        return ""


def welcome_text(status: dict[str, Any], project_root: Path) -> Text:
    text = Text(no_wrap=True, overflow="ellipsis")
    text.append("AIC", style="bold #ffd166")
    text.append("  自动化助手", style="bold #e7e2d8")
    if release := client_version():
        text.append(f"  v{release}", style="#a7afba")
    text.append(f"\n目录  {project_root}\n", style="#a7afba")
    info = []
    if status.get("service"):
        info.append(f"服务 {status['service']}")
    if status.get("model"):
        info.append(str(status["model"]))
    if status.get("thread_id"):
        info.append(f"会话 {status['thread_id']}")
    if info:
        text.append("  ·  ".join(info) + "\n", style="#a7afba")
    text.append("\n描述任务，或用 ", style="#c8c2b7")
    text.append("/sessions", style="#9ccfd8")
    text.append(" 查看历史会话。", style="#c8c2b7")
    return text


def tool_action(name: str) -> str:
    return TOOL_ACTIONS.get(name, name)


def read_file_summary(data: dict[str, Any], *, running: bool) -> str | None:
    info = data.get("arguments" if running else "result")
    if not isinstance(info, dict):
        return None
    path = info.get("path" if running else "relative_path")
    if not isinstance(path, str) or not path:
        return None
    directory, _, filename = path.replace("\\", "/").rpartition("/")
    if not filename:
        return None
    parts = [filename]
    if running:
        parts.extend(f"{key}={info[key]}" for key in ("start_line", "line_count") if key in info)
    elif "line_count" in info:
        parts.append(f"{info['line_count']} 行")
    if directory:
        parts.append(directory)
    return " · ".join(parts)


def compact_tool_line(
    name: str, summary: str, *, count: int, running: int, failed: int, formatted: bool = False,
) -> str:
    action = tool_action(name)
    if count == 1:
        label = f"{action}失败" if failed else f"正在{action}" if running else f"已{action}"
        if name not in TOOL_ACTIONS:
            state = "失败" if failed else "运行中" if running else "完成"
            label = f"{state} · {name}"
    else:
        states = []
        if failed:
            states.append(f"失败 {failed}")
        if running:
            states.append(f"运行中 {running}")
        label = " · ".join([*states, f"{action} {count} 次"])
    if name in TOOL_ACTIONS and not formatted:
        if running and not failed and summary.startswith("(") and summary.endswith(")"):
            summary = summary[1:-1]
        if not failed and summary in {"ok=true", "ok", "完成", action, label}:
            summary = ""
        if name == "read_project_file_slice" and summary.startswith("lines="):
            lines, _, path = summary.partition(" path=")
            summary = " · ".join(filter(None, (path, lines.removeprefix("lines=") + " 行")))
        for prefix, unit in (("matches=", "处匹配"), ("plans=", "个计划"), ("artifacts=", "个产物")):
            if summary.startswith(prefix):
                number, _, tail = summary[len(prefix):].partition(" ")
                summary = f"{number} {unit} {tail}".rstrip()
                break
        if name == "inspect_web_page" and summary.startswith("title="):
            summary = summary.replace(" url=", " · ", 1)
        if name in {"run_plan", "run_debug_plan"} and summary.startswith("status="):
            state, _, detail = summary.partition(" ")
            state = {"status=passed": "通过", "status=failed": "失败"}.get(state, state)
            if detail.startswith("output="):
                detail = "输出 " + detail.removeprefix("output=")
            if failed and state == "失败":
                state = ""
            summary = " · ".join(filter(None, (state, detail)))
        for key in ("url=", "title=", "path=", "plan=", "plan_path=", "relative_path=", "error="):
            if summary.startswith(key):
                summary = summary[len(key):]
                break
    if summary:
        label += f"  ·  {summary}"
    return label
