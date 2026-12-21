from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class ToolArgsModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


SelectableToolGroup = Literal["browser", "desktop", "plan", "execution", "debug", "evidence", "schedule"]


class SelectToolGroupsArgs(ToolArgsModel):
    groups: list[SelectableToolGroup] = Field(
        ..., description="下一次请求需要的全部非核心组。空列表只留核心，不重复，browser 与 desktop 互斥。",
    )


class ListPlanPackagesArgs(ToolArgsModel):
    filter_text: str = Field(default="", description="可选过滤文本。")


class InspectWebPageArgs(ToolArgsModel):
    url: str = Field(..., description="要探测的 HTTP(S)、file URL 或本地项目文件。")
    wait_until: str = Field(default="domcontentloaded", description="导航等待状态：commit/domcontentloaded/load/networkidle。")
    timeout_ms: int = Field(default=15_000, description="导航超时毫秒；工具会限幅。")
    wait_ms: int = Field(default=1_000, description="导航后额外等待毫秒；工具会限幅。")
    max_elements: int = Field(default=80, description="最多返回标题、字段、按钮、链接、表单和表格数；工具会限幅。")
    text_limit: int = Field(default=6_000, description="正文预览字符上限；工具会限幅。")
    headed: bool = Field(default=False, description="仅显示一次性探测浏览器；真实交互改用 headed 探索 plan + manual_confirm。")


class InspectDesktopArgs(ToolArgsModel):
    platform_name: Literal["auto", "windows", "macos"] = Field(default="auto", description="桌面平台；auto 使用当前系统。")
    backend: Literal["auto", "native"] = Field(default="auto", description="桌面 backend；当前工具只使用 native。")
    request_permissions: bool = Field(default=False, description="是否主动触发可探测的系统权限检查；返回结构与 desktop_capture type=observe 的统一观察 payload 对齐，并包含 target_candidates 定位候选和 coordinate_profile 坐标事实。")
    include_windows: bool = Field(default=True, description="是否返回窗口列表。")
    include_invisible: bool = Field(default=False, description="窗口列表是否包含不可见窗口。")
    include_elements: bool = Field(default=False, description="是否对匹配窗口做控件 dump；缺少窗口定位时默认使用当前聚焦窗口。")
    include_screenshot: bool = Field(default=False, description="是否保存一次桌面截图到 .keygen/desktop-inspections/。")
    title: str = Field(default="", description="窗口标题精确匹配。")
    title_contains: str = Field(default="", description="窗口标题包含文本。")
    title_regex: str = Field(default="", description="窗口标题正则。")
    app: str = Field(default="", description="App/进程名称包含文本。")
    process: str = Field(default="", description="进程名称包含文本。")
    process_name: str = Field(default="", description="进程名称包含文本。")
    class_name: str = Field(default="", description="窗口 class_name 包含文本。")
    window_id: str = Field(default="", description="窗口 id。")
    match_index: int = Field(default=0, description="多窗口命中时的索引。")
    element_locator: dict[str, Any] = Field(
        default_factory=dict,
        description="可选 desktop_element locator 对象，如 automation_id/name_contains/control_type/text_contains。",
    )
    max_windows: int = Field(default=20, description="最多返回窗口数；工具会限幅。")
    max_elements: int = Field(default=120, description="最多返回控件数；工具会限幅。")
    max_depth: int = Field(default=4, description="控件树最大深度；工具会限幅。")
    text_limit: int = Field(default=120, description="控件文本截断长度；工具会限幅。")


class GrepProjectTextArgs(ToolArgsModel):
    pattern: str = Field(..., description="ripgrep 搜索文本或正则。")
    root_path: str = Field(default=".", description="项目相对目录/文件；查 handbook action 先定位，不猜 handbook/actions/<action>，按 browser/desktop/common 分类查。")
    literal: bool = Field(default=True, description="按固定字符串搜索。")
    include_output: bool = Field(default=False, description="是否包含 plan output/；仅明确需要时开启。")
    file_glob: str = Field(default="", description="可选 rg glob，如 *.md 或 **/*.json。")
    context_lines: int = Field(default=0, description="命中上下文行数；工具会限幅。")
    max_matches: int = Field(default=50, description="最大命中数；工具会限幅。")


class ReadActionHandbookArgs(ToolArgsModel):
    automation_type: Literal["browser", "desktop"] = Field(description="当前执行线，同时提供通用动作。")
    actions: list[Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]*$")]] = Field(
        min_length=1, max_length=8, description="一次列出需要核对的 action 名，不能传 type、路径或文件名。",
    )


class ReadProjectFileSliceArgs(ToolArgsModel):
    path: str = Field(..., description="项目相对路径，或项目根内绝对路径。")
    start_line: int = Field(default=1, description="起始行，1-based。")
    line_count: int = Field(default=80, description="读取行数；工具会限幅。")
    max_bytes: int = Field(default=64_000, description="返回字节上限；工具会限幅。")


class ReadCompressionArchiveArgs(ToolArgsModel):
    thread_id: str = Field(default="", description="AI 终端 thread id；终端内自动注入，CLI 手动调用必填。")
    mode: Literal["list", "summary", "messages", "manifest", "search", "tool_result"] = Field(
        default="summary",
        description="读取模式：list/summary/messages/manifest/search/tool_result。",
    )
    archive_path: str = Field(default="", description="可选归档目录或 summary/messages/manifest 路径；空则最近归档。")
    result_id: str = Field(default="", description="tool_result 模式使用 _folded.arguments 中的原文标识。")
    offset: int = Field(default=0, strict=True, ge=0, description="原文 Unicode 码点偏移，从 0 开始。")
    limit: int = Field(default=2048, strict=True, ge=1, le=4096, description="一次读取的原文码点数。")
    pattern: str = Field(default="", description="search 模式搜索文本或正则。")
    literal: bool = Field(default=True, description="search 是否按固定字符串。")
    start_line: int = Field(default=1, description="summary/messages 起始行，1-based。")
    line_count: int = Field(default=80, description="summary/messages 行数；工具会限幅。")
    max_bytes: int = Field(default=64_000, description="summary/messages 字节上限；工具会限幅。")
    max_matches: int = Field(default=50, description="search 最大命中数；工具会限幅。")
    max_archives: int = Field(default=20, description="list 最大归档数；工具会限幅。")


class WorkPlanCompletion(ToolArgsModel):
    tool: Literal["validate_plan", "review_plan_quality", "run_plan"]
    plan_path: str = Field(pattern=r"\S", description="要操作的 plan.json 路径或包目录。")


class WorkPlanItemArgs(ToolArgsModel):
    title: str = Field(..., description="用户可见的短步骤标题，不写隐藏推理。")
    status: Literal["pending", "in_progress", "completed"] = Field(
        ...,
        description="步骤状态；最多一个 in_progress。",
    )
    note: str = Field(default="", description="可选短说明，只写客观进展/阻塞/验收。")
    complete_on: WorkPlanCompletion | None = Field(
        default=None, description="仅绑定单一工具操作，同轮单独调用成功后自动推进。禁止绑定业务验收、人工或复合步骤。",
    )


GoalText = Annotated[str, Field(pattern=r"\S", max_length=512)]


class WorkGoalArgs(ToolArgsModel):
    objective: GoalText = Field(description="用户最终要达成的结果。")
    constraints: list[GoalText] = Field(default_factory=list, max_length=12)
    acceptance: list[GoalText] = Field(min_length=1, max_length=12, description="可核验的完成条件。")


class WorkProgressArgs(ToolArgsModel):
    status: Literal["active", "blocked", "completed"]
    blocker: str = Field(default="", max_length=512, description="仅 blocked 时必填，说明阻塞原因。")
    evidence: dict[str, GoalText] = Field(
        default_factory=dict, max_length=12,
        description='按验收编号增量记录证据，如 {"2":"已读 37 行"}。编号从 1 开始，完成时须覆盖全部条件。',
    )


class UpdateWorkPlanArgs(ToolArgsModel):
    items: list[WorkPlanItemArgs] = Field(
        ...,
        description="完整替换可见工作计划；复杂任务通常 3-7 步，最多一个 in_progress。",
    )
    summary: str = Field(default="", description="可选一句话目标/阶段；items 为空可清空计划。")
    goal: WorkGoalArgs | None = Field(
        default=None, description="仅首次或换目标时提供，与 1–12 步一起提交。换目标清除旧证据，不能同时完成。",
    )
    progress: WorkProgressArgs | None = Field(
        default=None, description="更新进度时只传此项及完整步骤，沿用目标。首次阻塞时可与 goal 同传。",
    )


class ReadPlanPackageArgs(ToolArgsModel):
    plan_path: str = Field(..., description="plan.json 路径或 plan 包目录。")


class CreatePlanPackageArgs(ToolArgsModel):
    package_path: str | None = Field(default=None, description="目标 plan 包目录；空则用默认 plan 根和 name。")
    name: str | None = Field(default=None, description="plan 名称。省略 package_path 时必填。")
    automation_type: Literal["browser", "desktop"] | None = Field(
        default=None,
        description="plan 执行线：browser 表示 Playwright 浏览器自动化，desktop 表示跨平台桌面控制。空白 plan 必填；template_id 可自动声明。",
    )
    template_id: str | None = Field(default=None, description="可选场景模板 id，例如 browser-login-extract。")
    template_params: dict[str, Any] = Field(
        default_factory=dict,
        description="使用 template_id 时覆盖模板变量；键必须是模板声明的变量名，复杂值可传数组或对象。",
    )
    force: bool = Field(default=False, description="CLI 兼容字段；AI 工具不允许覆盖已有非空 plan 包。")


class WritePlanPackageFileArgs(ToolArgsModel):
    plan_path: str = Field(..., description="plan.json 路径或 plan 包目录。")
    relative_path: str = Field(..., description="包内白名单路径：plan.json、config.json、docs/**、resources/**、sub-plans/*-plan.json。")
    content: str | None = Field(default=None, description="文本内容。")
    json_value: Any = Field(
        default=None,
        description="JSON 内容，可替代 content，仅支持 overwrite。主 plan.json 需完整对象，含顶层 automation_type（browser 或 desktop）和 steps，不能只传 steps。浏览器字段按当前 handbook，如 wait.type=time、aria_snapshot.mode=default/ai。",
    )
    mode: str = Field(default="overwrite", description="写入模式：overwrite 或 append。")


class ImportPlanResourceFileArgs(ToolArgsModel):
    plan_path: str = Field(..., description="plan.json 路径或 plan 包目录。")
    source_path: str = Field(..., description="要导入的本机源文件路径；绝对路径、~ 路径或项目相对路径。")
    relative_path: str = Field(default="", description="目标 resources/ 下相对路径；空则使用源文件名，可省略 resources/ 前缀。")
    overwrite: bool = Field(default=False, description="目标资源已存在时是否覆盖。")


class ValidatePlanArgs(ToolArgsModel):
    plan_path: str = Field(..., description="plan.json 路径或 plan 包目录。")


class ReviewPlanQualityArgs(ToolArgsModel):
    plan_path: str = Field(..., description="plan.json 路径或 plan 包目录。")
    user_request: str = Field(..., description="用户原始需求、目标或任务描述。")
    evidence_summary: str = Field(
        default="",
        description="按执行线传入证据摘要：browser 使用网页探测、headed 探索、manual_confirm 或运行证据；desktop 使用窗口列表、截图、权限诊断、控件/状态快照、target_candidates、candidate_id、coordinate_profile/coordinate_diagnostics、manual_confirm 或运行证据；坐标/candidate 类 plan 必须说明候选策略、置信度、screen_clickable、坐标来源和操作后验证方式。",
    )
    planned_output_path: str = Field(default="", description="用户要求的最终本机交付路径，如 Downloads/AI账户.txt。")


class RunPlanArgs(ToolArgsModel):
    plan_path: str = Field(..., description="plan.json 路径或 plan 包目录。")
    run_name: str | None = Field(default=None, description="可选运行名称。")
    variable_overrides: dict[str, Any] = Field(
        default_factory=dict,
        description="本次运行的临时变量覆盖。",
    )


class ListSchedulesArgs(ToolArgsModel):
    pass


class AddScheduleArgs(ToolArgsModel):
    schedule_id: str = Field(..., description="schedule id，不能包含空白字符。")
    plan_path: str = Field(..., description="plan.json 路径或 plan 包目录。")
    daily_at: str = Field(default="", description="每天执行时间，格式 HH:MM；和 every_seconds 二选一。")
    every_seconds: float | None = Field(default=None, description="固定间隔秒数；和 daily_at 二选一。")
    run_immediately: bool = Field(default=False, description="interval 首次 daemon 扫描是否立即运行。")
    schedule_project_root: str = Field(default="", description="该 schedule 运行 plan 时使用的 project root；空则当前运行根。")
    timezone_name: str = Field(default="Asia/Shanghai", description="时区。")
    enabled: bool = Field(default=True, description="创建后是否启用。")
    timeout_seconds: int | None = Field(default=None, description="单次运行超时秒数。")
    run_name: str | None = Field(default=None, description="可选运行名称；空则使用 schedule id。")
    replace: bool = Field(default=False, description="是否覆盖同 id schedule。")


class ScheduleIdArgs(ToolArgsModel):
    schedule_id: str = Field(..., description="schedule id。")


class ReadLatestRunStateArgs(ToolArgsModel):
    plan_path: str = Field(..., description="plan.json 路径或 plan 包目录。")


class ReadLatestRunReportArgs(ToolArgsModel):
    plan_path: str = Field(..., description="plan.json 路径或 plan 包目录。")


class AnalyzeLatestRunFailureArgs(ToolArgsModel):
    plan_path: str = Field(..., description="plan.json 路径或 plan 包目录。")
    output_dir: str | None = Field(default=None, description="可选指定运行输出目录。")
    log_lines: int = Field(default=80, description="包含的日志行数；桌面失败会额外返回 desktop_diagnostics 和 desktop_repair_suggestions。")
    event_lines: int = Field(default=80, description="包含的事件行数。")


class ReadRunLogArgs(ToolArgsModel):
    plan_path: str = Field(..., description="plan.json 路径或 plan 包目录。")
    output_dir: str | None = Field(default=None, description="核对指定运行时传 result.output_dir。省略时按候选目录修改时间查找，未必是目标运行。")
    lines: int = Field(default=80, description="读取行数。")


class ReadRunEventsArgs(ToolArgsModel):
    plan_path: str = Field(..., description="plan.json 路径或 plan 包目录。")
    output_dir: str | None = Field(default=None, description="核对指定运行时传 result.output_dir。省略时按候选目录修改时间查找，未必是目标运行。")
    lines: int = Field(default=40, description="读取事件数。")


class ListOutputArtifactsArgs(ToolArgsModel):
    plan_path: str = Field(..., description="plan.json 路径或 plan 包目录。")
    filter_text: str = Field(default="", description="可选产物过滤条件。")
    limit: int = Field(default=100, description="最大返回产物数。")


class ReadOutputArtifactArgs(ToolArgsModel):
    plan_path: str = Field(
        ...,
        description="plan.json 路径或 plan 包目录。读调试副本产物时直接复用同一工作区成功的 "
        "run_debug_plan 返回的 result.plan_path，不再拼接 injected-plan 或 plan.json。",
    )
    relative_path: str = Field(..., description="相对于 plan 包 output/ 目录的路径。")
    max_bytes: int = Field(default=64_000, description="返回字节上限；工具会限幅。")


class ExportLocalFileArgs(ToolArgsModel):
    target_path: str = Field(..., description="项目外的本机目标路径：绝对路径或 ~ 路径，例如 ~/Downloads/AI账户.txt。")
    content: str | None = Field(default=None, description="文本内容。")
    json_value: Any = Field(default=None, description="JSON 内容，可替代 content，按缩进写入。")
    plan_path: str = Field(default="", description="复制 output 产物时的 plan.json 或包目录。")
    source_output_path: str = Field(default="", description="可选 output/ 相对源产物；提供则复制到 target_path。")
    mode: str = Field(default="overwrite", description="overwrite 或 append；复制源产物只支持 overwrite。")


class CreateDebugWorkspaceArgs(ToolArgsModel):
    plan_path: str = Field(..., description="plan.json 路径或 plan 包目录。")
    name: str | None = Field(default=None, description="可选 workspace 名称后缀。")


class ListDebugWorkspacesArgs(ToolArgsModel):
    plan_path: str = Field(..., description="plan.json 路径或 plan 包目录。")


class FindDebugWorkspaceArgs(ToolArgsModel):
    plan_path: str = Field(..., description="plan.json 路径或 plan 包目录。")
    name: str | None = Field(default=None, description="可选 workspace 名称或后缀。")


class ReadDebugWorkspaceArgs(ToolArgsModel):
    workspace: str = Field(..., description="debug workspace 根路径。")


class PrepareFailureDebugWorkspaceArgs(ToolArgsModel):
    plan_path: str = Field(..., description="plan.json 路径或 plan 包目录。")
    output_dir: str | None = Field(default=None, description="可选失败运行输出目录。")
    name: str | None = Field(default=None, description="可选 workspace 名称后缀。")
    include_manual_confirm: bool = Field(
        default=False,
        description="是否在失败步骤前注入 manual_confirm。",
    )


class InjectDebugStepsArgs(ToolArgsModel):
    workspace: str = Field(..., description="debug workspace 根路径。")
    presets: list[str] = Field(
        ...,
        description="诊断预设列表：print、variables、manual_confirm、screenshot、html、desktop_screenshot、desktop_snapshot、desktop_observe、desktop_windows。",
    )
    message: str | None = Field(default=None, description="print/manual_confirm 消息。")
    browser: str | None = Field(default=None, description="screenshot/html 浏览器会话名。")
    page: str | None = Field(default=None, description="screenshot/html 页面名。")
    desktop: str | None = Field(default=None, description="desktop_* 预设使用的桌面会话名；默认 desktop。")
    position: str = Field(default="end", description="注入位置：start、end、before_step 或 after_step。")
    step: int | None = Field(default=None, description="before/after_step 的 1-based 锚点步骤。")


class WriteDebugWorkspaceFileArgs(ToolArgsModel):
    workspace: str = Field(..., description="debug workspace 根路径。")
    root: str = Field(default="injected-plan", description="目标根目录：injected-plan、notes 或 report。")
    relative_path: str = Field(default="plan.json", description="injected-plan 下的路径；notes/report 会忽略该字段。")
    content: str | None = Field(default=None, description="文本内容。")
    json_value: Any = Field(default=None, description="JSON 内容，可替代 content。")
    mode: str = Field(default="overwrite", description="写入模式：overwrite 或 append。")


class PatchDebugWorkspaceJsonArgs(ToolArgsModel):
    workspace: str = Field(..., description="debug workspace 根路径。")
    root: str = Field(default="injected-plan", description="目标根目录；必须是 injected-plan。")
    relative_path: str = Field(default="plan.json", description="injected-plan 下 JSON 文件路径。")
    operations: list[dict[str, Any]] = Field(..., description="JSON patch 操作数组。")


class ProposeDebugFixArgs(ToolArgsModel):
    workspace: str = Field(..., description="debug workspace 根路径。")
    user_hint: str = Field(default="", description="可选用户提示，用于候选排序。")
    apply: bool = Field(default=False, description="把选中修复写入 injected-plan/。")
    run_after_apply: bool = Field(default=False, description="应用候选后运行调试 plan。")
    run_name: str | None = Field(default=None, description="run_after_apply 时的可选运行名称。")


class ValidateDebugPlanArgs(ToolArgsModel):
    workspace: str = Field(..., description="debug workspace 根路径。")


class RunDebugPlanArgs(ToolArgsModel):
    workspace: str = Field(..., description="debug workspace 根路径。")
    run_name: str | None = Field(default=None, description="可选运行名称。")
    variable_overrides: dict[str, Any] = Field(
        default_factory=dict,
        description="本次运行的临时变量覆盖。",
    )


class GenerateDebugPatchArgs(ToolArgsModel):
    workspace: str = Field(..., description="debug workspace 根路径。")


class ApplyDebugPatchAfterApprovalArgs(ToolArgsModel):
    workspace: str = Field(..., description="debug workspace 根路径。")
    approved: bool = Field(
        default=False,
        description="AI 终端在 /approve 后注入的确认字段。",
    )
