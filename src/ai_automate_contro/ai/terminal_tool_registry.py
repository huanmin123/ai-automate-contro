from __future__ import annotations

import inspect
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, get_args

from pydantic import BaseModel

from ai_automate_contro.ai import terminal_tools
from ai_automate_contro.ai.plan_quality import review_plan_quality_tool
from ai_automate_contro.ai.compression_recall import read_compression_archive_tool
from ai_automate_contro.ai.file_search import (
    grep_project_text_tool,
    read_action_handbook_tool,
    read_project_file_slice_tool,
)
from ai_automate_contro.ai.plan_tools import (
    create_plan_package_tool,
    import_plan_resource_file_tool,
    list_plan_packages_tool,
    read_plan_package_tool,
    validate_plan_tool,
    write_plan_package_file_tool,
)
from ai_automate_contro.ai.tool_schemas import (
    AnalyzeLatestRunFailureArgs,
    AddScheduleArgs,
    ApplyDebugPatchAfterApprovalArgs,
    CreateDebugWorkspaceArgs,
    CreatePlanPackageArgs,
    ExportLocalFileArgs,
    FindDebugWorkspaceArgs,
    GenerateDebugPatchArgs,
    GrepProjectTextArgs,
    ImportPlanResourceFileArgs,
    InspectDesktopArgs,
    InjectDebugStepsArgs,
    InspectWebPageArgs,
    ListDebugWorkspacesArgs,
    ListOutputArtifactsArgs,
    ListPlanPackagesArgs,
    ListSchedulesArgs,
    PatchDebugWorkspaceJsonArgs,
    PrepareFailureDebugWorkspaceArgs,
    ProposeDebugFixArgs,
    ReadActionHandbookArgs,
    ReadCompressionArchiveArgs,
    ReadDebugWorkspaceArgs,
    ReadLatestRunReportArgs,
    ReadLatestRunStateArgs,
    ReadOutputArtifactArgs,
    ReadPlanPackageArgs,
    ReadProjectFileSliceArgs,
    ReadRunEventsArgs,
    ReadRunLogArgs,
    ReviewPlanQualityArgs,
    RunDebugPlanArgs,
    RunPlanArgs,
    ScheduleIdArgs,
    SelectableToolGroup,
    SelectToolGroupsArgs,
    UpdateWorkPlanArgs,
    ValidateDebugPlanArgs,
    ValidatePlanArgs,
    WriteDebugWorkspaceFileArgs,
    WritePlanPackageFileArgs,
)


@dataclass(frozen=True)
class ToolSpec:
    group: str
    handler: Callable[..., dict[str, Any]]
    args_schema: type[BaseModel]
    description: str
    requires_project_root: bool = False
    protected: bool = False
    model_discoverable: bool = True


DEFAULT_TOOL_GROUPS = ("plan", "execution")
TOOL_GROUP_ORDER = ("core", *get_args(SelectableToolGroup))


def model_tool_names(groups: list[str] | tuple[str, ...]) -> list[str]:
    if len(set(groups)) != len(groups) or not set(groups).issubset(TOOL_GROUP_ORDER[1:]):
        raise ValueError("工具组必须是有效且不重复的非核心组。")
    if "browser" in groups and "desktop" in groups:
        raise ValueError("browser 和 desktop 不能同时选择。")
    return [
        name for group in TOOL_GROUP_ORDER if group == "core" or group in groups
        for name, spec in AI_TERMINAL_TOOL_SPECS.items()
        if spec.group == group and spec.model_discoverable
    ]


def select_tool_groups(*, groups: list[str]) -> dict[str, Any]:
    names = model_tool_names(groups)
    return {"ok": True, "groups": [g for g in TOOL_GROUP_ORDER if g in groups], "tools": names}


AI_TERMINAL_TOOL_SPECS: dict[str, ToolSpec] = {
    "select_tool_groups": ToolSpec(
        "core",
        select_tool_groups,
        SelectToolGroupsArgs,
        "替换下一次模型请求可见的工具组，返回工具名，不执行这些工具。CLI 仅预览。",
    ),
    "analyze_latest_run_failure": ToolSpec(
        "evidence",
        terminal_tools.analyze_latest_run_failure_tool,
        AnalyzeLatestRunFailureArgs,
        "分析最近一次失败运行的证据，包括日志、事件、截图、HTML、页面状态、变量快照、DOM 摘要和桌面 diagnostics 修复建议。",
    ),
    "apply_debug_patch_after_approval": ToolSpec(
        "debug",
        terminal_tools.apply_debug_patch_after_approval_tool,
        ApplyDebugPatchAfterApprovalArgs,
        "在用户明确批准后，把 patch.diff 应用回原始 plan 包。",
        protected=True,
    ),
    "create_debug_workspace": ToolSpec(
        "debug",
        terminal_tools.create_debug_workspace_tool,
        CreateDebugWorkspaceArgs,
        "为 plan 包创建隔离调试工作区。已有失败现场时优先用 prepare_failure_debug_workspace。",
        requires_project_root=True,
    ),
    "create_plan_package": ToolSpec(
        "plan",
        create_plan_package_tool,
        CreatePlanPackageArgs,
        "仅为新需求创建 plan 包。修复失败运行用 prepare_failure_debug_workspace，不新建包。空白 plan 传 automation_type，官方场景模板可传 template_id，并可用 template_params 覆盖模板变量。",
        requires_project_root=True,
    ),
    "add_schedule": ToolSpec(
        "schedule",
        terminal_tools.add_schedule_tool,
        AddScheduleArgs,
        "新增或覆盖 cplan schedule；每天执行用 daily_at，固定间隔用 every_seconds。",
        requires_project_root=True,
    ),
    "disable_schedule": ToolSpec(
        "schedule",
        terminal_tools.disable_schedule_tool,
        ScheduleIdArgs,
        "禁用一个 cplan schedule。",
        requires_project_root=True,
    ),
    "enable_schedule": ToolSpec(
        "schedule",
        terminal_tools.enable_schedule_tool,
        ScheduleIdArgs,
        "启用一个 cplan schedule。",
        requires_project_root=True,
    ),
    "export_local_file": ToolSpec(
        "evidence",
        terminal_tools.export_local_file_tool,
        ExportLocalFileArgs,
        "把最终交付物写到用户指定本机路径，或从当前 plan output/ 复制过去；Downloads、桌面、绝对路径必须用它交付。",
        requires_project_root=True,
    ),
    "import_plan_resource_file": ToolSpec(
        "plan",
        import_plan_resource_file_tool,
        ImportPlanResourceFileArgs,
        "把用户提供的本机文件复制到当前 plan 包 resources/ 下，并返回可写入 plan 的 resources/... 相对路径；这是提升可复现性的可选工具，不用于拒绝绝对输入路径。",
        requires_project_root=True,
    ),
    "write_plan_package_file": ToolSpec(
        "plan",
        write_plan_package_file_tool,
        WritePlanPackageFileArgs,
        "写受控 plan 文件：plan.json、config.json、docs/**、resources/**、sub-plans/*-plan.json。拒绝 output/、profiles/ 等非 plan 包结构路径；内容保留原文，不因账号、密码、token 或 api_key 等明文字段拒绝；字段按当前 handbook。overwrite 替换整个文件。覆盖主 plan.json 须提交含顶层 automation_type（browser 或 desktop）和 steps 的完整对象，不能只传 steps。写后先 validate_plan，再 review_plan_quality。",
        requires_project_root=True,
    ),
    "find_debug_workspace": ToolSpec(
        "debug",
        terminal_tools.find_debug_workspace_tool,
        FindDebugWorkspaceArgs,
        "按名称、后缀或最近一次查找调试工作区。",
    ),
    "generate_debug_patch": ToolSpec(
        "debug",
        terminal_tools.generate_debug_patch_tool,
        GenerateDebugPatchArgs,
        "比较 source-copy/ 和 injected-plan/ 生成 patch.diff；返回补丁元数据，不返回完整正文。",
    ),
    "read_action_handbook": ToolSpec(
        "core",
        read_action_handbook_tool,
        ReadActionHandbookArgs,
        "按动作名一次读取多份手册开头。已知动作名优先合并查询，无需先搜目录。按需用返回的 path 和 next_line 续读。",
        requires_project_root=True,
    ),
    "grep_project_text": ToolSpec(
        "core",
        grep_project_text_tool,
        GrepProjectTextArgs,
        "用 ripgrep 搜索项目文本。搜索目录或文件只传 root_path，例如 handbook，勿传 path。路径不存在时返回候选路径。",
        requires_project_root=True,
    ),
    "inject_debug_steps": ToolSpec(
        "debug",
        terminal_tools.inject_debug_steps_tool,
        InjectDebugStepsArgs,
        "向 injected-plan/ 注入诊断步骤。",
    ),
    "inspect_web_page": ToolSpec(
        "browser",
        terminal_tools.inspect_web_page_tool,
        InspectWebPageArgs,
        "一次性打开 URL/本地 HTML，返回受限 DOM、表单、按钮、链接、表格和登录/验证证据；真实流程用 headed 探索 plan。",
        requires_project_root=True,
    ),
    "inspect_desktop": ToolSpec(
        "desktop",
        terminal_tools.inspect_desktop_tool,
        InspectDesktopArgs,
        "一次性探测当前桌面，返回权限/依赖、窗口列表、可选控件 dump 和可选截图路径；写 desktop plan 前先用它确认窗口和控件定位。",
        requires_project_root=True,
    ),
    "list_debug_workspaces": ToolSpec(
        "debug",
        terminal_tools.list_debug_workspaces_tool,
        ListDebugWorkspacesArgs,
        "列出某个 plan 包的调试工作区。",
    ),
    "list_output_artifacts": ToolSpec(
        "evidence",
        terminal_tools.list_output_artifacts_tool,
        ListOutputArtifactsArgs,
        "查找当前计划包 output/ 下的文件。路径已知直接用 read_output_artifact，查找文件或需要清单时再列目录。",
    ),
    "list_plan_packages": ToolSpec(
        "plan",
        list_plan_packages_tool,
        ListPlanPackagesArgs,
        "按当前运行根的 plan_roots 列出可用 plan 包。",
        requires_project_root=True,
    ),
    "list_schedules": ToolSpec(
        "schedule",
        terminal_tools.list_schedules_tool,
        ListSchedulesArgs,
        "列出当前运行根 schedules.json 中的长期定时计划。",
        requires_project_root=True,
    ),
    "patch_debug_workspace_json": ToolSpec(
        "debug",
        terminal_tools.patch_debug_workspace_json_tool,
        PatchDebugWorkspaceJsonArgs,
        "对 injected-plan/ 下的 JSON 文件执行最小 JSON 路径修改。",
    ),
    "prepare_failure_debug_workspace": ToolSpec(
        "debug",
        terminal_tools.prepare_failure_debug_workspace_tool,
        PrepareFailureDebugWorkspaceArgs,
        "用原件 plan_path 创建隔离副本并在失败步骤前注入诊断。指定失败现场时，output_dir 直接复制 analyze_latest_run_failure 返回的完整绝对路径，不要截取目录名或传产物 relative_path。后续 workspace 用返回的 workspace.root。",
        requires_project_root=True,
    ),
    "propose_debug_fix": ToolSpec(
        "debug",
        terminal_tools.propose_debug_fix_tool,
        ProposeDebugFixArgs,
        "预览调试修复候选。先核对 analysis.output_dir，获准后 apply=true 只修改副本，默认不运行。",
        requires_project_root=True,
    ),
    "read_debug_workspace": ToolSpec(
        "debug",
        terminal_tools.read_debug_workspace_tool,
        ReadDebugWorkspaceArgs,
        "读取调试工作区结构和文本文件元数据，不加载完整 notes、report 或 patch 正文。",
    ),
    "read_latest_run_report": ToolSpec(
        "evidence",
        terminal_tools.read_latest_run_report_tool,
        ReadLatestRunReportArgs,
        "需要运行概况时读取最新 report.md。核对所属运行，空报告不能证明成功。已核实且无变化迹象时不重复读取。",
    ),
    "read_latest_run_state": ToolSpec(
        "evidence",
        terminal_tools.read_latest_run_state_tool,
        ReadLatestRunStateArgs,
        "读取最近运行输出中的 state.json。",
    ),
    "read_output_artifact": ToolSpec(
        "evidence",
        terminal_tools.read_output_artifact_tool,
        ReadOutputArtifactArgs,
        "读取包内产物片段。plan_path 用运行返回的 result.plan_path，relative_path 相对 output/。未知路径先 list_output_artifacts。核对实际路径、截断标志和本次写出证据。文本严格按 UTF-8 解码，解码范围内非法字节报错。截断片段不能当作全文。content_complete=true 时 content 是文件原文，交付原文时保留所有字符。若交付原文且已核实本次写出和完整内容且无其他待核事项，无需额外查报告或目录。",
    ),
    "read_plan_package": ToolSpec(
        "plan",
        read_plan_package_tool,
        ReadPlanPackageArgs,
        "读取 plan 包结构和元数据，不加载完整文档或资源正文。",
        requires_project_root=True,
    ),
    "review_plan_quality": ToolSpec(
        "execution",
        review_plan_quality_tool,
        ReviewPlanQualityArgs,
        "运行前语义门禁：核对关键事实、真实网站证据、账号密码、输出路径和 manual_confirm 后续是否落到步骤里。",
        requires_project_root=True,
    ),
    "read_project_file_slice": ToolSpec(
        "core",
        read_project_file_slice_tool,
        ReadProjectFileSliceArgs,
        "定位文件后，用 path 指定单个文件，按行读取受限片段。勿传搜索工具的 root_path。",
        requires_project_root=True,
    ),
    "read_compression_archive": ToolSpec(
        "core",
        read_compression_archive_tool,
        ReadCompressionArchiveArgs,
        "读取当前线程的归档、摘要、messages.jsonl 片段，或按 _folded.arguments 分页读取历史工具原文。",
        requires_project_root=True,
    ),
    "update_work_plan": ToolSpec(
        "core",
        terminal_tools.update_work_plan_tool,
        UpdateWorkPlanArgs,
        "多步任务的首个工具，含跨文件只读核查。首次用 goal 和 items。后续用 progress 和 items，按验收编号补证，不重传 goal。简单问答或单次查询省略。",
    ),
    "read_run_events": ToolSpec(
        "evidence",
        terminal_tools.read_run_events_tool,
        ReadRunEventsArgs,
        "读取 events.jsonl 尾部。核对指定运行时传 result.plan_path 和 result.output_dir，确认返回路径。省略目录时按候选目录修改时间查找，未必是目标运行。has_earlier=false 表示已到文件首，文件未变无需再读。未见记录不能证明动作未发生，区分操作顺序与根因。",
    ),
    "read_run_log": ToolSpec(
        "evidence",
        terminal_tools.read_run_log_tool,
        ReadRunLogArgs,
        "读取 run.log 尾部。核对指定运行时传 result.plan_path 和 result.output_dir，确认返回路径。省略目录时按候选目录修改时间查找，未必是目标运行。has_earlier=false 表示已到文件首，文件未变无需再读。日志缺少记录不能证明动作未发生。",
    ),
    "remove_schedule": ToolSpec(
        "schedule",
        terminal_tools.remove_schedule_tool,
        ScheduleIdArgs,
        "删除一个 cplan schedule。",
        requires_project_root=True,
    ),
    "run_debug_plan": ToolSpec(
        "debug",
        terminal_tools.run_debug_plan_tool,
        RunDebugPlanArgs,
        "获准复验且校验通过后运行工作区内的 injected-plan/plan.json。读取产物用该副本入口。",
        requires_project_root=True,
    ),
    "run_plan": ToolSpec(
        "execution",
        terminal_tools.run_plan_tool,
        RunPlanArgs,
        "运行 plan 包，前置必须通过 validate_plan 和 review_plan_quality。成功后用 evidence 组 read_output_artifact 核对文件，复用 result.plan_path 和 write_receipts.items 中的 relative_path。result.output_dir 指向本次运行证据目录。",
        requires_project_root=True,
    ),
    "run_schedule_now": ToolSpec(
        "schedule",
        terminal_tools.run_schedule_now_tool,
        ScheduleIdArgs,
        "立即运行一个 cplan schedule；当前 AI 工具直调会拒绝，确定性运行请使用 cplan schedule run-now。",
        model_discoverable=False,
        requires_project_root=True,
    ),
    "validate_debug_plan": ToolSpec(
        "debug",
        terminal_tools.validate_debug_plan_tool,
        ValidateDebugPlanArgs,
        "校验调试工作区内的 injected-plan/plan.json。",
        requires_project_root=True,
    ),
    "validate_plan": ToolSpec(
        "plan",
        validate_plan_tool,
        ValidatePlanArgs,
        "只校验 plan 包，不运行。",
        requires_project_root=True,
    ),
    "write_debug_workspace_file": ToolSpec(
        "debug",
        terminal_tools.write_debug_workspace_file_tool,
        WriteDebugWorkspaceFileArgs,
        "只写入 injected-plan/、notes.md 或 report.md 中允许的文件。",
    ),
}

AI_TERMINAL_TOOLS = {
    name: spec.handler
    for name, spec in AI_TERMINAL_TOOL_SPECS.items()
}
TOOL_ARGS_SCHEMAS = {
    name: spec.args_schema
    for name, spec in AI_TERMINAL_TOOL_SPECS.items()
}
TOOL_DESCRIPTIONS = {
    name: spec.description
    for name, spec in AI_TERMINAL_TOOL_SPECS.items()
}
PROJECT_ROOT_TOOLS = {
    name
    for name, spec in AI_TERMINAL_TOOL_SPECS.items()
    if spec.requires_project_root
}
PROTECTED_AI_TERMINAL_TOOLS = {
    name
    for name, spec in AI_TERMINAL_TOOL_SPECS.items()
    if spec.protected
}


def call_ai_terminal_tool(
    tool_name: str,
    project_root: str | Path,
    arguments: dict[str, Any] | None = None,
    *,
    allow_protected: bool = False,
    allow_run_plan: bool = False,
) -> dict[str, Any]:
    _ensure_ai_terminal_tool_registry_consistent()
    if tool_name not in AI_TERMINAL_TOOL_SPECS:
        supported = ", ".join(sorted(AI_TERMINAL_TOOL_SPECS))
        raise ValueError(f"不支持的 AI 终端工具：{tool_name}。支持的工具：{supported}")
    spec = AI_TERMINAL_TOOL_SPECS[tool_name]
    if spec.protected and not allow_protected:
        raise ValueError(
            f"工具 {tool_name} 是受保护工具，只能通过 AI 终端人工审批流程执行。"
        )
    if tool_name == "run_plan" and not allow_run_plan:
        raise ValueError("run_plan 只能通过 AI 终端质量门禁后的工具循环执行；无 AI 管理运行请使用 cplan run。")
    if tool_name == "run_schedule_now" and not allow_run_plan:
        raise ValueError("run_schedule_now 会运行 plan，只能使用 cplan schedule run-now 或后续纳入 AI 质量门禁后执行。")
    raw_arguments = dict(arguments or {})
    injected_arguments: dict[str, Any] = {}
    if tool_name in {"run_plan", "run_debug_plan"}:
        for key in ("_manual_confirmation_handler", "_inspection_confirmation_handler", "_run_event_handler"):
            if key in raw_arguments:
                injected_arguments[key] = raw_arguments.pop(key)
    if tool_name == "review_plan_quality" and "_evidence_context" in raw_arguments:
        injected_arguments["evidence_context"] = raw_arguments.pop("_evidence_context")
    tool_arguments = _validate_ai_terminal_tool_arguments(tool_name, raw_arguments)
    tool_arguments.update(injected_arguments)
    if spec.requires_project_root:
        return spec.handler(project_root, **tool_arguments)
    return spec.handler(**tool_arguments)


def list_ai_terminal_tools() -> dict[str, Any]:
    _ensure_ai_terminal_tool_registry_consistent()
    return {
        "ok": True,
        "tools": [
            {
                "name": name,
                "group": spec.group,
                "model_discoverable": spec.model_discoverable,
                "description": spec.description,
                "requires_project_root": spec.requires_project_root,
                "protected": spec.protected,
                "args": list(spec.args_schema.model_fields),
            }
            for name, spec in sorted(AI_TERMINAL_TOOL_SPECS.items())
        ],
    }


def describe_ai_terminal_tool(tool_name: str) -> dict[str, Any]:
    _ensure_ai_terminal_tool_registry_consistent()
    if tool_name not in AI_TERMINAL_TOOL_SPECS:
        supported = ", ".join(sorted(AI_TERMINAL_TOOL_SPECS))
        raise ValueError(f"不支持的 AI 终端工具：{tool_name}。支持的工具：{supported}")
    spec = AI_TERMINAL_TOOL_SPECS[tool_name]
    return {
        "ok": True,
        "name": tool_name,
        "group": spec.group,
        "model_discoverable": spec.model_discoverable,
        "description": spec.description,
        "requires_project_root": spec.requires_project_root,
        "protected": spec.protected,
        "args_schema": spec.args_schema.model_json_schema(),
    }


def check_ai_terminal_tool_registry() -> dict[str, Any]:
    tool_names = set(AI_TERMINAL_TOOL_SPECS)
    schema_names = set(TOOL_ARGS_SCHEMAS)
    description_names = set(TOOL_DESCRIPTIONS)
    project_root_names = set(PROJECT_ROOT_TOOLS)
    protected_names = set(PROTECTED_AI_TERMINAL_TOOLS)
    missing_schemas = sorted(tool_names - schema_names)
    extra_schemas = sorted(schema_names - tool_names)
    missing_descriptions = sorted(tool_names - description_names)
    extra_descriptions = sorted(description_names - tool_names)
    invalid_project_root_tools = sorted(project_root_names - tool_names)
    invalid_protected_tools = sorted(protected_names - tool_names)
    invalid_specs = sorted(
        name
        for name, spec in AI_TERMINAL_TOOL_SPECS.items()
        if spec.group not in TOOL_GROUP_ORDER or not isinstance(spec.model_discoverable, bool)
        or not callable(spec.handler) or not spec.description or not issubclass(spec.args_schema, BaseModel)
    )
    schema_signature_mismatches = _schema_signature_mismatches()
    errors = []
    if missing_schemas:
        errors.append(f"缺少 Pydantic 参数 schema：{', '.join(missing_schemas)}")
    if extra_schemas:
        errors.append(f"存在未注册工具对应的参数 schema：{', '.join(extra_schemas)}")
    if missing_descriptions:
        errors.append(f"缺少工具描述：{', '.join(missing_descriptions)}")
    if extra_descriptions:
        errors.append(f"存在未注册工具对应的描述：{', '.join(extra_descriptions)}")
    if invalid_project_root_tools:
        errors.append(f"PROJECT_ROOT_TOOLS 包含未知工具：{', '.join(invalid_project_root_tools)}")
    if invalid_protected_tools:
        errors.append(f"PROTECTED_AI_TERMINAL_TOOLS 包含未知工具：{', '.join(invalid_protected_tools)}")
    if invalid_specs:
        errors.append(f"工具定义不正确：{', '.join(invalid_specs)}")
    if schema_signature_mismatches:
        errors.append("工具 handler 签名与 Pydantic schema 不一致。")
    return {
        "ok": not errors,
        "registered_tools": len(tool_names),
        "schemas": len(schema_names),
        "descriptions": len(description_names),
        "project_root_tools": len(project_root_names),
        "protected_tools": len(protected_names),
        "missing_schemas": missing_schemas,
        "extra_schemas": extra_schemas,
        "missing_descriptions": missing_descriptions,
        "extra_descriptions": extra_descriptions,
        "invalid_project_root_tools": invalid_project_root_tools,
        "invalid_protected_tools": invalid_protected_tools,
        "invalid_specs": invalid_specs,
        "schema_signature_mismatches": schema_signature_mismatches,
        "errors": errors,
    }


def _ensure_ai_terminal_tool_registry_consistent() -> None:
    result = check_ai_terminal_tool_registry()
    if not result["ok"]:
        raise RuntimeError("AI 终端工具注册表不一致：" + "；".join(result["errors"]))


def _validate_ai_terminal_tool_arguments(tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    spec = AI_TERMINAL_TOOL_SPECS.get(tool_name)
    if spec is None:
        raise ValueError(f"AI 终端工具缺少参数 schema：{tool_name}")
    return spec.args_schema.model_validate(arguments).model_dump()


def _schema_signature_mismatches() -> list[dict[str, Any]]:
    mismatches: list[dict[str, Any]] = []
    for name, spec in AI_TERMINAL_TOOL_SPECS.items():
        signature = inspect.signature(spec.handler)
        schema_fields = set(spec.args_schema.model_fields)
        accepted_fields: set[str] = set()
        required_handler_fields: set[str] = set()
        accepts_var_keyword = False
        for parameter in signature.parameters.values():
            if parameter.kind == inspect.Parameter.VAR_KEYWORD:
                accepts_var_keyword = True
                continue
            if parameter.kind == inspect.Parameter.VAR_POSITIONAL:
                continue
            if spec.requires_project_root and parameter.name == "project_root":
                continue
            if parameter.name.startswith("_"):
                continue
            accepted_fields.add(parameter.name)
            if parameter.default is inspect.Parameter.empty:
                required_handler_fields.add(parameter.name)
        missing_handler_params = sorted(required_handler_fields - schema_fields)
        unsupported_schema_fields = sorted(schema_fields - accepted_fields) if not accepts_var_keyword else []
        if missing_handler_params or unsupported_schema_fields:
            mismatches.append(
                {
                    "name": name,
                    "missing_schema_fields_for_required_handler_params": missing_handler_params,
                    "schema_fields_not_accepted_by_handler": unsupported_schema_fields,
                }
            )
    return mismatches
