# AI 终端与交互式执行架构

## 背景

自动化框架的核心是 plan 包。用户真正需要 AI 参与的地方，不是让模型混入每一步浏览器动作，而是让 AI 帮助维护 plan：

- 创建 plan。
- 管理 plan 配置和文档。
- 运行与观察 plan。
- 分析失败。
- 生成修复补丁。
- 产出报告。

因此交互入口改为 AI-first Textual 客户端。默认运行 `python .\main.py` 或 `python .\main.py ai` 都进入同一套对话式客户端；无 AI 的 plan 控制拆到独立 `cplan` CLI，服务脚本、回归和打包 smoke test 不再通过 Textual 客户端操作 plan。

## 总体分层

```text
CLI
├── Textual AI Client
│   ├── 用户消息灰底块
│   ├── AI 回复正文块
│   ├── 工具进度块
│   ├── 审批/错误块
│   └── 多行 composer
│
├── AI 诊断/tool/self-check 命令
│   └── AI 工具注册表、模型连通性和客户端自检
│
├── cplan CLI
│   ├── 创建、校验和运行 plan
│   ├── 查看状态、日志和输出
│   └── 调试工作区创建、注入和补丁应用
│
└── AI Backend
    ├── 理解用户需求
    ├── 创建 plan 包
    ├── 管理 plan 文档和配置
    ├── 启动运行
    ├── 分析失败日志和输出
    ├── 生成修复补丁
    ├── 请求用户确认
    └── 生成结果报告

执行内核
├── InteractivePlanRunner
├── Event Stream
├── Command Queue
├── Run State
└── Output
```

## AI-first 客户端与确定性命令

Textual 客户端是面向自然语言的默认入口。它不再展示 `plan>`、`ai>`、`AI>` 或 `你>` 前缀，而是把用户消息、AI 回复、工具进度、系统输出、审批和错误分别渲染成块。工具开始和完成会更新同一个工具块，审批和错误不混入普通工具输出。输入区是灰底无边框的多行 composer，Enter 发送；`Shift+Enter`、`Alt+Enter` 或行尾 `\` 后 Enter 插入换行；多行粘贴保留换行。高度按实际折行在 1 到 8 行内增长，短窗口优先留出状态、队列和对话空间。普通输入在首末视觉行用 ↑/↓ 回看本会话最近的输入，返回末尾恢复草稿和光标。历史仅在内存中保留，不收录命令、审批回复和附件占位，切换线程清空。对话默认跟随最新输出，上滚回看时暂停跟随，滚到底部或按 `Alt+End` 恢复跟随，保留输入草稿和光标位置。AI 忙碌时继续发送会进入队列；命令菜单打开时 Esc 只收起菜单，方向键和补全优先作用于菜单。菜单关闭后沿用原有等待取消、审批拒绝和中断规则。普通运行时按 Esc 会中断当前 AI/plan，已有队列时把排队内容合并为下一轮介入消息并优先处理。

客户端采用主流 agent CLI/TUI 的命令发现方式：在输入行输入 `/` 会打开常用命令候选，每项占一行，最多显示五项，超宽描述省略，继续输入前缀实时过滤，Up / Down 选择候选，Tab 或 Enter 补全命令；带参数的命令继续由 Enter 发送。候选只展示 AI 会话入口，常用命令收敛为 `/status`、`/plan`、`/sessions`、`/resume`、`/new`、`/image`、`/verify`、`/approve`、`/reject`、`/details`、`/export`、`/copy-last`、`/clear` 和 `/exit`。`/plan` 表示 AI 当前工作计划，不是 plan 包管理命令；无 AI 的 list/create/validate/run/schedule/debug 统一由 `cplan` 处理。命令入口不再提供重复别名；模型连通性诊断使用一次性命令 `python .\main.py ai check --json`。

空闲且没有对话时，宽屏显示 AIC、版本、工作目录、已有会话与服务信息和输入引导，首条消息后隐藏。小窗口优先保留对话和输入空间。首页不初始化模型、不计入导出。首次输入非空普通消息时，在后台预载 AI 终端 Python 模块。此时不初始化模型、不打开会话数据库，也不发送请求。终端首次创建模型时，如果 HTTPX 自动发现 HTTP 或 HTTPS 代理，同一终端的同步和异步客户端共享默认的证书验证上下文，仍遵循环境信任配置和代理绕行规则。无代理或显式指定 OPENAI_PROXY 时沿用库默认行为。流式展示合并刷新，完整 Markdown 在定稿时渲染。普通正文的单换行在定稿和回看时保留，避免多行内容突然合并，导出保留原文。在途消息所在的页面保留至完成或中断，结束后自动回收视口外的旧页面。长对话回看仅恢复视口附近的消息，缩放时保持阅读位置。窄屏表格应保留单元格内容，代码和长文本可折行，工具失败时优先展示原因，详情和导出保留原文。正文、辅助信息和警告分层显示，运行指示保持固定宽度，空闲停止刷新。输入区聚焦时按 PageUp、PageDown 翻看对话。回看期间有新输出会提示未读，点击「↓ 返回最新」或按 Alt+End 恢复跟随。在输入区按 Ctrl+F 搜索本屏保留的用户消息和助手回复（含已翻过的页），↑↓ 选择，Enter 跳转，Esc 返回并保留草稿。换行会替换选区。输入区重排或关闭弹窗后，终端光标跟随当前输入位置，弹窗打开时由弹窗内的输入控件定位。窄屏优先保留中断键提示，同批工具按仍在运行的首项显示状态。流式回复中已独占一行并换行闭合的顶层代码围栏可提前排版。用 /help 搜索命令，Ctrl+R 搜索本线程输入，方向键选择、PageUp 和 PageDown 翻页，Enter 仅填入，Esc 返回。粘贴超过 10 行或 1000 字符的普通文本时折叠显示，按 F2 展开编辑，在折叠块末尾按 Backspace 整块删除，发送和排队使用原文。工具审批期间保留批次摘要，Ctrl+G 查看完整请求，Esc 关闭详情。用 `/new 订单核对` 指定会话名称，不指定时自动生成 ID。空闲时输入 `/sessions`，按名称或 ID 的一部分筛选已保存会话，英文不区分大小写。最近问答仅供预览。选择后只填入 `/resume` 命令，再按 Enter 恢复，恢复会清除待发附件。带参数的会话命令仍按原方式执行。按 F1 查看快捷键。按 F4 或点击待处理行查看队列，选择尚未发送的普通消息，Enter 编辑、Ctrl+S 保存、Delete 撤回，Esc 返回。浏览队列时照常发送。进入编辑后，当前任务继续，下一批暂停。Ctrl+S 保存后继续发送，Esc 放弃修改后按原内容继续。已出队或切换会话后不能再修改。只有中断成功才会合并发起时的排队消息并标记工具中断，后来输入单独排队。中断失败时保留原队列并继续显示本轮输出。命令、审批、介入及附件关联消息不可编辑或撤回。鼠标拖选可见对话后按 Ctrl+C 复制，本地 Windows 直接同步系统剪贴板，其他环境的复制取决于终端支持。本地 Windows 也支持终端直传 Ctrl+V 粘贴纯文本，本地粘贴期间剪贴板内容变化时提示重新粘贴，不登记替换后的图片。图片读取期间切换会话、离开输入区、发送或修改草稿及选区会取消本次图片插入。Ctrl+Home 和 Ctrl+End 跳到草稿首尾。在 `/image` 路径后按 Tab 补全，已附图片可按 F3 预览。工具行可单独点击展开，失败信息保持可见。读取文件时先显示文件名，完成后再列出实读行数和所在目录。等待人工操作时按 Ctrl+G 回看完整提示，Esc 在详情中只返回，回到输入区后按底栏提示取消等待、拒绝审批或中断任务。底栏在执行时显示当前阶段、本轮已用时间和必要操作提示，排队时用一行预览消息。用 `/status` 查看服务、线程和路径。同一轮相邻的工作计划进度只显示最新一行，随对话滚动。导出保留历次更新，用 `/plan` 查看全部步骤。已有 AI 正文、本轮确认请求仍待处理、仅有已显示的错误，或仅有全部成功的工具调用且无需等待确认时，回合摘要只留在 `/export` 中。中断成功后简短提示，介入时另列排队消息。窄屏下，长值挤不下的多列表格按字段分行显示，代码块在可用宽度不超过 60 列时省去上下留白。主动查询 `/plan`、`/status` 定位到结果开头，状态按主题分组并省略空项，普通后台更新不打断回看。常用工具在紧凑模式显示中文动作和结果，未知工具保留原名，详情和导出保留工具标识。连续同名工具合并显示次数和状态，失败保持可见。超长的成功详情展开时展示首尾，可用 /export 查看全文。`/details` 切换逐条详情，导出保留各次调用。长对话按视口与缓冲区挂载，保留完整记录和在途更新，支持回看与返回末尾。`/clear` 批量清空当时的消息和导出记录，不停止任务，后续片段重新显示并写入记录。

工具审批与人工等待按 `approval_kind` 和 `wait_type` 区分。工具参数中的登录、验证等文字不会触发浏览器交接提示。工具审批待处理且空闲、队列和输入为空时，Tab 打开整批操作选择，拒绝排在前面。↑/↓ 选择，Enter 仅填入可编辑命令，再按 Enter 提交。审批期间手输和补全的审批命令都绑定当前请求。请求或线程变化后，旧决定不得提交或通过撤销重放。等待取消或审批拒绝正在派发时，重复 Esc 不重复提交，后续模型回复仍可中断。迟到的状态快照不得覆盖更新的审批或会话。中断确认期间新提交的普通输入独立排队，不作为原等待的确认。异步判断迟到时，即使连续两个等待的提示相同，原等待的确认也不会提交给新等待。确认或停止已派发、原等待还未更新时，再次发送的普通输入留在草稿中。同一会话的反馈按排队消息处理，不中断接续轮。Esc 先收起菜单。原有手输命令和浏览器交接保持有效。

确定性入口不走交互 UI，直接使用 CLI 子命令：

- `python .\cplan.py create --path .\plans\demo --automation-type browser`
- `python .\cplan.py validate --file .\plans\demo\plan.json`
- `python .\cplan.py run --file .\plans\demo\plan.json`
- `python .\main.py tool list`
- `python .\main.py tool check`
- `python .\main.py self-check textual-client`
- `python .\main.py self-check ai-terminal`
- `python .\cplan.py self-check runtime`
- `python .\cplan.py self-check browser-components`
- `python .\main.py ai ask --message "<text>" --json`

这条边界避免旧交互模式和新 AI 客户端混在一起：自然语言进 Textual 客户端，非 AI 的 plan 操作进 `cplan`，AI 工具诊断仍留在 `main.py`/`aic`。

## AI 终端

AI 终端是面向自然语言的 plan 助手。

用户可以描述目标：

```text
帮我做一个登录页自动化 plan，打开页面后等待用户名输入框，填入测试账号，再保存截图。
```

AI 终端负责：

1. 询问缺失信息。
2. 判定执行线：`browser` 或 `desktop`。
3. 不确定执行线时向用户确认，不能直接写 plan。
4. 创建 plan 包。
5. 写入带 `automation_type` 的 `plan.json`、`config.json`、`docs/README.md`。
6. 运行校验。
7. 询问用户是否运行。
8. 运行 plan。
9. 读取日志、输出和失败证据。
10. 给出修复建议。
11. 生成补丁并请求确认。
12. 应用修复并再次验证。
13. 输出最终报告。

AI 终端不直接绕过确定性 plan 管理能力。它通过结构化工具调用校验、运行、调试和导出能力；无 AI 的确定性 plan 管理统一走 `cplan`。Textual 客户端只负责对话展示、工具进度、工作计划、队列、审批和错误状态，不承载固定 plan 管理命令。

### 执行线判定

AI 终端创建或大改 plan 前，必须先得到明确执行线，并写入 `automation_type`：

- `browser`: 网页、URL、浏览器、Chrome 页面、后台网页、DOM、网页表单、网页按钮、网页下载、浏览器 storage state。
- `desktop`: 本机桌面应用、系统窗口、菜单栏、Finder、TextEdit、Notepad、Excel 桌面版、系统设置、桌面键盘鼠标、截图和图像定位、macOS 权限授权。

用户描述模糊时，AI 终端必须追问。例如“帮我自动登录后台”“操作表格”“打开微信”“处理客户端”都可能是网页或桌面应用，不能直接选择。推荐追问：

```text
你要自动化的是网页里的流程，还是本机桌面应用里的流程？两者的 plan 类型不同。
```

只有用户非常明确表达网页或桌面时，AI 才能跳过追问。确认后：

- browser plan 读取 [handbook/browser/README.md](../../handbook/browser/README.md)，只能写浏览器专属 action 和通用 action。
- desktop plan 读取 [handbook/desktop/README.md](../../handbook/desktop/README.md)，只能写桌面专属 action 和通用 action。

执行线判定不能只依赖 action 名称反推。`cplan validate/run` 也不能猜测类型，必须读取顶层 `automation_type`，详见 [执行线隔离与Plan类型设计](./执行线隔离与Plan类型设计.md)。

当前 AI 客户端入口：

```powershell
python .\main.py
python .\main.py ai
python .\main.py ai --thread login-debug
```

当前交互客户端使用 Textual 渲染消息块、工具进度、上下文状态条和多行 composer，并用 `langchain.agents.create_agent` 编排模型与工具循环。AITerminal 向客户端暴露结构化事件轮次和轻量状态快照，Textual 后端只消费事件，不再维护旧兼容终端模式。项目工具通过 LangChain `StructuredTool` 暴露给模型，每个工具使用显式 Pydantic 参数模型定义输入 schema；CLI 的 `tool call` 入口也复用同一套 schema 校验。模型使用原生 `tool_calls`，工具执行由 LangChain/LangGraph agent 图处理，不再使用自定义 JSON 工具调用协议，也不再通过运行时动态拼装工具 schema。

模型请求边界保持 OpenAI-compatible：AI 终端不向模型请求体塞自定义事件、thread metadata、附件 metadata 或项目内部上下文字段。线程上下文在模型调用前作为普通 system message 文本追加；图片附件在发送前临时转换为 Chat Completions 兼容的 `content` 列表，形态为 `text` 加 `image_url`；工具调用交给 LangChain/OpenAI 原生 `tool_calls`。本地 checkpoint、会话索引和附件 metadata 只服务恢复与归档，不作为自定义协议字段发给模型厂商。

会话状态由 LangGraph `SqliteSaver` 持久化到本地 `.keygen/ai-terminal-checkpoints.sqlite`，用户可以用 `--thread <id>` 进入或恢复同一个 AI 会话。Textual 客户端面向用户只暴露统一 `/status`、`/sessions [limit|all]`、`/resume <thread-id-or-index>` 和 `/new` 这几个会话入口。会话列表摘要维护在 `.keygen/ai-terminal-sessions/index.json`，只保存线程、时间、计数、最近消息预览和上下文路径摘要；`/sessions` 不打印完整消息历史。`.keygen/` 属于本地运行状态，由 Git 忽略。

AI 客户端回合由后台 worker 执行，输入区保持可用。用户发送自然语言后，LangGraph `stream_mode=["messages", "values"]` 持续把 AI token 转成客户端事件；期间继续发送的普通消息进入队列，当前轮完成后继续处理。服务端 503、欠费、协议不兼容或 schema 错误会直接展示，不做本地兼容兜底。

真实回归中，线程 `real-tool-regression-validate-plan` 已确认模型生成 `tool_calls=validate_plan`，工具结果以 `ToolMessage` 返回 `ok=true`，并由 `SqliteSaver` 保存同一线程的消息与工具调用历史。

AI 终端还有线程级业务上下文状态，和消息历史一起进入 LangGraph checkpoint：

- `current_plan_path`
- `current_debug_workspace`
- `latest_output_dir`
- `latest_compression_summary_path`
- `latest_compression_messages_path`
- `latest_compression_archive_dir`

线程状态会在选择、运行、调试 plan 或结构化工具返回 plan、debug workspace、run output 时自动更新；Textual 客户端通过统一状态快照展示 `/status`，并保留 `/new`、`/sessions` 和 `/resume` 管理会话。模型调用前，`AITerminalContextMiddleware` 会把这些上下文追加到 system message，让用户可以说“当前 plan”“最近失败输出”“这个 debug workspace”，不必每次重复路径。

长会话压缩沿用 LangChain `SummarizationMiddleware`。主请求先按[窗口预算](AI终端提示词与上下文策略.md#主模型窗口预算)折叠旧工具结果，再决定是否生成摘要。完整原消息、摘要和 manifest 保存到 `.keygen/ai-terminal-sessions/<thread>/compressions/` 的唯一子目录。恢复线程后，图状态中的新归档字段优先于旧索引。摘要调用失败时保留原始异常和会话。

图片输入是客户端侧能力，不进入普通 plan action。如果图片已经保存成文件，可用 `/image <image-path>` 加入下一条消息。图片复制到 `.keygen/ai-terminal-sessions/<thread>/attachments/`，checkpoint 和压缩归档只保存附件 metadata，发送时临时转换成 LangChain `HumanMessage` 的多模态 content list，并移除内部 metadata。发送成功后清空 pending attachments；如果模型服务报错，错误直接显示给用户，附件保留以便重试。Textual 客户端在本地读取剪贴板图片并提供 F3 预览，无需先初始化 AI 终端或配置模型密钥。首次初始化成功时，客户端按原顺序一次性交接待发图片，保留占位编号。初始化失败可重试。中断后为下一轮粘贴的图片只交给接续会话，显式切换会话仍清空待发附件。

补丁应用审批使用 LangChain `HumanInTheLoopMiddleware`。当模型请求 `apply_debug_patch_after_approval` 时，Agent 图会在工具执行前中断并写入 checkpoint，Textual 客户端显示独立审批块，包含工具名、参数和说明。用户输入 `/approve` 后，终端用 `Command(resume=...)` 恢复图，并把 `approved: true` 注入工具参数；用户输入 `/reject <reason>` 则把拒绝结果作为 ToolMessage 返回给模型。

模型服务从当前运行根的 `default_ai_config_dir/config.json` 读取，默认服务名为 `ai_services.default`。发行包默认使用 `plans/config.json`；源码开发仓库可以通过 `plan.config` 或默认运行配置指向开发回归配置。

## 交互式执行器

当前执行器是一跑到底的同步模型。后续需要演进为交互式执行模型。

核心对象：

```text
InteractivePlanRunner
├── run_id
├── plan_path
├── state
├── variables
├── current_step
├── event_stream
├── command_queue
└── output_dir
```

### 事件流

执行器持续输出结构化事件：

- `run_started`
- `step_started`
- `step_finished`
- `step_failed`
- `waiting_for_user`
- `user_command_received`
- `variable_changed`
- `artifact_created`
- `run_paused`
- `run_resumed`
- `run_stopped`
- `run_finished`

Textual 客户端、人类用户和 AI 后端都只读事件流，不直接读执行器内部状态。

第一版同时写入 `state.json` 作为稳定状态快照。Textual 客户端、外部脚本和后续 AI 后端优先读取该文件判断当前 run 是否处于 `running`、`waiting`、`passed` 或 `failed`。

每次运行还会生成 `report.md`，和 `result.json`、`run.log`、`events.jsonl` 放在同一个 run 目录。报告只汇总状态、路径、错误、已配置生成的失败截图、失败 HTML、失败页面状态、下载和标准运行文件，不展开变量内容，便于 AI 终端和人工排查快速读取。

### 命令队列

当前执行器对外只暴露确定性的等待恢复和中断能力：

- 等待态继续。
- 等待态停止。
- 请求中断当前运行。
- 查询运行状态和事件产物。

变量覆盖、配置修改和调试注入不作为运行中的自由命令处理；无 AI 场景通过 `cplan` 的固定命令执行，AI 场景通过结构化工具先生成或修复 plan，再运行。

命令必须可审计，写入运行日志。

等待态 run 的人工确认现在分两条路：`cplan run` 在当前命令行等待确认；AI 工具运行到确认点时，Textual 客户端在当前对话里请求用户自然语言确认，并把恢复结果写入运行事件。

### 人工交互

用户明确同意并提供账号密码时，AI 可以协助填写登录字段或生成使用变量/资源的登录步骤。验证码、短信/邮箱验证、二次验证、权限确认等安全门槛只能按页面正常流程处理：能用用户提供的一次性信息就输入，不能破解、绕过或代解；自动化尝试失败、缺少外部信息或风险不明确时，plan 使用人工等待动作在同一个可见 Playwright 浏览器里交接：

```json
{
  "action": "manual_confirm",
  "prompt": "请在当前自动化浏览器窗口中完成验证码或二次验证，然后回到 Textual 客户端确认继续。"
}
```

Textual 客户端展示独立等待块：

```text
等待审批 请在当前自动化浏览器窗口中完成验证码或二次验证，然后回到 Textual 客户端确认继续。
在当前命令行或 AI 对话里回复继续或停止。
```

AI 终端每次调用执行器前生成独立 `run_id`，普通运行和调试副本的运行目录均以该标识结尾。同名并发运行不共享运行记录。成功或停止沿用 `result.output_dir`。异常只读取本次已分配目录的 `state.json`，核对计划路径、运行名与目录后放入 `latest_state.state`。分配前失败返回空路径和空状态。分配后状态缺失、损坏或不匹配时保留目录，单列读取错误并保留原执行错误。分配目录不代表已执行动作，包级业务产物仍需独立验收。`latest_output_dir` 和最近运行查询只用于历史导航。

普通 `run_plan` 执行回包顶层的 `write_receipts.items` 按顺序列出本次运行前 20 次完成保存的 `write`，含子计划，重复写入逐次列出。各项含 `type`、相对包内 output 的 `relative_path` 和文本追加标记 `append`。无写入时列表为空，超过 20 次时 `truncated` 为真。中途失败或停止保留已完成的记录。仅在本次执行上下文观察实际路径，不扫描目录、不读取内容，不改变 result.json 和调试运行返回。路径仅供定位，不能证明文件当前内容、完整性或业务成功。

普通 AI 会话通过 `run_plan` 或 `run_debug_plan` 运行到 `manual_confirm` 或运行后检查时，会注入确认 handler：确认提示显示在当前对话中，用户可以自然语言回复，后端用模型分类和本地兜底判断为继续、停止或不明确。不明确时不会恢复 plan，会继续要求用户澄清。无 AI 环境使用 `cplan run`，不进入 Textual 客户端。

交互验收的人工等待只接受明确的继续或停止，不交给模型推断。停止和取消始终阻断验收，已确认继续的等待可在同一浏览器内完成。

## LangGraph 落点

AI 终端使用 LangGraph 作为编排层。

原因：

- AI 终端是长状态任务。
- 需要 human-in-the-loop。
- 需要中断、恢复、重试。
- 需要把“运行 plan -> 读取失败 -> 修复 -> 再运行”表达成图。

当前落地图结构：

```text
UserRequest
  -> langchain.agents.create_agent
  -> ChatOpenAI.bind_tools(StructuredTool[])
  -> AIMessage.tool_calls
  -> Agent 图执行受控项目工具
  -> ToolMessage 返回结果
  -> AIMessage 总结或继续调用工具
```

长期推荐图结构：

```text
UserRequest
  -> IntentRouter
  -> ContextLoader
  -> PlanDesigner
  -> Validator
  -> HumanApproval
  -> PlanRunnerTool
  -> RunObserver
  -> FailureAnalyzer
  -> PatchDesigner
  -> HumanApproval
  -> PatchApplier
  -> ReportWriter
```

LangGraph 只编排 AI 工作流，不接管浏览器执行器。浏览器执行、输出路径、debug workspace、patch 和审批仍由项目工具自身约束。

### 工作计划状态

每个普通 AI 线程在同一个检查点保存一份工作计划和可选目标。`update_work_plan` 每次提交完整步骤。首次规划、切换任务或修改需求时才提交 `goal`，包含非空的 `objective`、约束列表 `constraints` 和至少一项非空验收条件 `acceptance`。替换目标不继承证据，不能同时声明完成。有目标时须提供 1 到 12 步，超限拒绝。非空步骤省略目标或传 null 沿用旧目标，空步骤且无目标和进度时清空两者。无目标计划仍可用于单步工作。非法更新保留原状态且不发成功事件。

更新状态只传 `progress` 和步骤，程序从当前线程取回目标。进度包含 `status`、阻塞时必填的 `blocker` 和可选的 `evidence` 对象。键为从 1 开始的验收编号字符串，如 `{"2":"实际读取 37 行"}`。程序按编号合并，拒绝越界、空证据和缺项完成。快照仍按条件顺序存储证据列表，跳过尚无证据的项。完成后须显式重开或替换才能修改步骤。

普通轮次在核实模型原始响应后、审批和工具派发前累计业务调用。工作计划、工具组选取和压缩归档回读不计。单次查询直通，同批多项或累计到第二项时必须已有本轮显式更新的 active 目标与步骤。此前轮次的目标、同批尚未保存的计划不能放行。缺计划时未派发的业务调用各返回对应调用 ID 的错误，保留管理调用。模型需补齐计划后自行重提未执行操作，系统不重放。待拦截批次涉及受保护审批时在审批前报错停止。独立验收仍由专用流程控制。

目标默认处于 `active`。等待输入时可在创建或更新目标时直接标记 `blocked` 并说明原因，期间不自动推进。解除阻塞后清空原因，尚有工作时显式恢复 active，全部步骤完成且逐项填写非空证据后可直接标记 `completed`。目标和阻塞原因各限 512 字符，约束、验收、证据各最多 12 项，每项最多 512 字符。完成后修改步骤必须显式重开或替换目标。工具成功只推进步骤。目标记录属于 AI 自报进度，不能证明业务通过、授予权限或替代 `/verify`。恢复线程不会自动执行任务。

通过 `/plan` 查看完整目标、约束、阻塞、验收和证据。计划更新仍只显示单条进度，介入分类不附带完整目标。线程检查点是当前状态的唯一来源，不另写任务文件。

`update_work_plan` 在一次模型回复中最多调用一次。成功时工具中间件将原工具消息、完整步骤和摘要作为一个 LangGraph `Command` 返回当前图，发出一次 `work_plan_updated`。使用空列表清空。下一次模型调用、状态快照和同线程恢复都从图状态读取计划。工具回调不另外写计划检查点。

同批出现多次计划更新时，每个更新按原调用 ID 返回错误，保留旧计划。单次更新可以与只读工具同批。参数校验与工具执行失败保留原错误，不触发成功事件。

Textual 收到状态事件或主动刷新时，静默更新计划，不占用输入区。仅显式计划更新在对话中显示一条进度，配对活动只保留在导出中。`/plan` 展示完整摘要、步骤和备注，介入分类仍使用精简上下文。流式回复合并短时间内的显示刷新，导出与复制可读取最新原文，结束或中断时立即定稿，清屏后不回填。新线程没有计划时清空旧计划。相同线程或未标明线程的局部状态缺少计划字段时保留计划，后续仍按最近明确的线程 ID 判断切换。显式空列表清空计划。

工作计划步骤可通过 `complete_on` 绑定一项工具操作。只在显式创建或替换该计划的同一线程和轮次中，当前 `in_progress` 步骤与本批唯一调用的工具相符、绑定路径与请求和结果均指向同一 plan，且工具明确成功时，完成这一项并启动紧随其后的待办项。绑定所属轮次仅供图内部使用。成功推进沿用同一事件和状态写入路径，保留工具消息及其调用 ID。

校验要求无错误，质量复查要求通过且无警告，运行要求状态为 `passed` 并有输出目录。无绑定、跨轮、审批恢复旧计划、并行调用、失败、路径缺失或无法匹配时不自动推进。不依据标题推断动作，不能将业务验收、人工确认或多个条件绑定到单个动作。阻塞、反馈、目标改变和人工收尾仍显式更新。

### 新线程恢复任务与执行经验

使用 `/resume --task <thread-id-or-index>` 把尚未完成的工作计划带入独立的新线程。普通 `/resume` 仍切回原线程。新线程从源线程最新图检查点读取 active 或 blocked 目标、约束、自报验收和证据、步骤及摘要。当前 plan 路径沿用重开源线程时的图和会话索引合并规则。原线程仍可继续使用。源线程或当前线程有待审批补丁、当前终端有待发附件、源任务缺少目标或已完成时拒绝恢复。

恢复时展示计划和当前 plan 的未决运行或查询错误。新线程不继承消息、附件、审批、独立验收、质量复查、调试工作区、工具组或轮次身份。恢复命令不请求模型、不自动运行、不解除未决。继续多步操作仍须在本轮更新目标和工作计划。调试候选遵循[失败归因与自动修复防重](AI调试修复工作流.md#失败归因与自动修复防重)。

普通模型请求及窗口预检按当前原件重新查询本机账本。仅取同源最新登记的一次运行，要求入口就是该原件、状态为 `completed`、没有核实决定、账本 `finished_at` 距今 0 到 7 天且当前包质量签名一致。七天限制历史线索的使用时间，外部页面仍可能随时变化。以运行 ID 后缀绑定原件 output 下的目录，重读 `state.json` 和 `result.json`，两者的计划路径、输出目录、运行名一致且均为 `passed` 才提供运行编号、证据位置和复核建议。终步如有记录，仅供定位。较新的未决、失败、已核实、调试副本或失效记录均不回退到更早成功记录。两份文件均沿用 recovery show 的 JSON 检查，拒绝重复字段、非有限数值和不能编码为 UTF-8 的字符串。读取失败保留错误原因。历史执行成功只说明当次执行结束，业务结果仍须现场核验，不能沿用变量、审批或独立验收结论。独立验收请求沿用专用上下文。

### 请求与轮次

主请求与审批恢复使用各自的轮次 UUID。普通轮每次模型回复都核验原始帧。重试时重新开始校验，服务附带的用量尾帧不能代替结束原因。专项调用保留[原始证据](../functions/AI能力重构设计.md#自动化运行边界)。

### 工具参数自纠

普通终端在计划执行前遇到明确的 length 结束帧时，仅允许为单独的 update_work_plan 从头请求一次。要求工具当次可见、原始索引为零、调用 ID 和名称与解析结果一致、有原始参数、无正文或流异常。审批恢复和独立验收除外。截断响应一律不派发，不存入图历史。诊断事件保留结束原因和原始调用。每轮只有一次机会，消耗一次连续纠正额度，正常调用不能重置该机会。

重新生成只接受一次无正文、正常结束、参数合规的同名调用。调用 ID 不得复用截断 ID、当前图历史和临时请求中的调用 ID。错误直接停止，正文仍按原流式规则展示。合法调用进入原工作计划校验，业务错误沿用剩余纠正额度。先前操作不重放，已进入执行的截断仍保留未决。

普通终端在工具派发前检查整批调用。只有原始响应正常结束、调用索引与身份可唯一核实且本批尚未执行时，才允许模型改正参数。JSON 语法错误或参数不是对象时，将原始参数和错误作为临时工具反馈，使用原模型重新请求，坏调用不写入可执行历史。合法 JSON 的字段校验错误和未知工具按原调用 ID 返回错误，整批不执行。含受保护工具的错误批次使用临时反馈，纠正后的调用仍须正常审批。

每轮连续失败最多给两次纠正机会，第三次保留原错并停止。工作计划参数和未提交的进度校验错误共用此上限。合法调用后重新计数。每次模型请求都检查取消状态和上下文预算。模型可修正或说明无法继续，程序不会代填参数或重放已执行操作。工具执行失败、审批拒绝、取消、独立验收不触发参数重问。

断流、结束标记异常、重复调用 ID、重复字段、解析结果不一致以及运行开始后的损坏帧仍须停止。已经开始的运行沿用未决记录和核实流程。

### 浏览器表单输入预检

质量复查识别请求中的账号值时，紧跟“提取”“读取”“导出”的账户 ID、账号 ID、用户 ID 可表示列名。在无登录或密码语境时，仅排除这一处裸 ID。显式赋值、其他账号值及凭据提交检查保持有效。

`review_plan_quality` 复用已验证的缺输入诊断规则，只检查本次 browser 主计划。对开头连续的 `open_browser`、`navigate`、`wait`、`element`，识别 `element.fill` 的 value 完全由一个简单变量引用组成的情况。遇到其他动作、触发器、平台覆盖、输出或不确定步骤就停止深入，保留此前发现。跳过非对象 variables，不推断子计划、分支、嵌套引用或部分字符串。

仅在发现缺口时返回 `required_fill_inputs`，每项含从 1 起的 `step` 和变量 `name`。排除计划声明和执行器内置变量。输入可以在运行时提供，故保留原复查等级，并在 `uncertain_facts` 说明补齐方法。AI 终端的 LangChain `run_plan` 通过原签名和质量门禁后，使用当前计划及本次 `variable_overrides` 再核键是否存在。缺键时按工具错误返回步骤和名称，尚未派发、登记运行或打开浏览器。存在空字符串等值按原规则执行。

不查历史值、不自动补值、不授予运行权限，不保证业务值正确。脚本及交互验收仍禁止覆盖。普通 cplan、直接 Python、调试和桌面流程不变。

### 浏览器独立验收

脚本入口 `ai ask --acceptance-file` 和 `ask_once(..., acceptance_file=...)` 仅在调用方明确提供条件时验收已有的可信 browser 或 Windows desktop 包，按主计划执行线分流。入口一次读取用户文件，绑定本轮任务、线程、计划路径及现有质量签名。条件不从模型、调试副本、计划或历史记录提取，修改后须由调用方重新提交。无文件的普通轮保留原行为。签名范围沿用质量复查，不提供对恶意脚本、页面造假或外部依赖变化的防护。

交互入口 `/verify <计划路径> | <需求>` 先生成草案。单次无工具请求只接收本次需求和主计划中与定位有关的步骤字段，使用窗口预检、完整流校验。目标路径由用户指定。客户端用纯文本列出任务、目标、质量签名、完整条件和一次性确认命令。草案只保留在当前终端内存中，下一条到达后端的非空输入必须精确匹配确认命令。其他输入、换线程、重启、修改或取消均须重新提案。待审批、待发附件或忙碌时不能开始验收。确认前不运行计划，确认时复核签名并消费草案。忙时仅允许 `/verify cancel` 直接请求取消，不排队验收命令。草案后首条普通文本只使草案失效并提示重发，不交由模型猜测是否同意。取消会解除等待，阻止未派发的工具，在执行器下一个中断检查点停止后续动作，并跳过下一轮自动压缩和主请求。已经开始的动作和模型请求无法撤销。退出客户端时丢弃未发送队列，不再接收新轮。退出、卸载或中止消费验收事件时，先取消验收并解除等待，等工作线程结束后再关闭检查点连接。交互验收只显示复核后的整轮裁决和可用的报告路径，模型正文无裁决权。

两个入口的独立提示及预算使用相同的五个工具，只能串行读目标包、探测指定网址、校验、以原始任务复查和运行一次，禁止临时变量覆盖。无效、禁用或并行调用在进入审批和检查点前整批拒绝。保留原有工具组供后续普通轮使用。

验收主请求要求 Chat Completions 流在最后一次尝试中明确给出单一选择的结束原因，正文为 `stop`，工具为 `tool_calls`。按 SDK 解码后的分片拼接函数参数并严格解析，拒绝重复字段和不完整 JSON，核对调用标识、名称与参数。缺帧、无法观察、协议不符或解析不一致时阻止执行和整轮通过。此检查独立于用量字段，SDK 已消费的 `[DONE]` 不作为判据。

计划运行成功且检查完成后，执行器在关闭浏览器前调用只读观察者。观察者在一次主文档取样内验证精确 URL、每个 CSS 选择器唯一可见和 innerText 全值。页面应由计划等待到稳定状态，不使用历史产物或模型口头结论补证。

非交互等待、停止、审批和拦截优先记为 `blocked`，执行失败记为 `automation_error`，未运行、缺失、签名变化、身份不符、证据落盘失败或无法完整观察记为 `insufficient_evidence`。证据完整但值不符才记为 `product_defect`，全部匹配才是 `passed`。运行状态和业务结论互相独立。

本次目录独占写入 `acceptance.json`，保存任务、条件、签名、运行标识、实测值及证据摘要。`scope=run` 只描述运行时快照。整轮结束重新核对计划签名、报告、state.json 和 result.json，只有返回值 `acceptance.scope=turn` 的 `verdict` 是整轮结论。模型断流保留原错误，不产生整轮通过。非交互入口不自动重试业务动作。

#### 页面与 JSON 导出

脚本提供的条件文件可以在必填 `checks` 外声明一项 `export_check`。交互提案继续只允许文本检查。字段及示例见[运行说明](../develop/运行说明.md#验收已有浏览器计划)。字段结构或文件名不合约时在发出请求前拒绝。CSS 在实际页面取样时解析，语法错误会导致失证。验收只支持包内 `output/json/` 直属的普通 JSON 文件，不跟随越界链接，不改变普通计划的路径规则。

同一次页面观察读取非空的可见行集合、每行各自唯一且不同的 ID 和金额单元格、唯一可见总额。ID 按非空原文比较，金额与总额前缀后的数字均为 ASCII 非负十进制整数。导出对象恰含 `rows`、`row_sum`、`total_text`。数组每项恰含字符串 `id` 和整数 `amount`。两个整数金额字段非负，拒绝布尔值。总额原文采用相同前缀及数字格式。

验收只在本轮运行作用域观察原生 `write` 的 `json` 写入。关闭文件后核对目标、实际字节与写入值，记录运行目录和摘要。缺写、多写、运行身份不符、格式异常、观察不完整均优先记为失证。运行报告保留实际页面和导出值，整轮结束再次复核文件。找不到页面时仍保存已核实的本次导出和页面错误，不能给出业务通过或缺陷结论。普通文本验收不读取文件。观察失败不改变计划运行状态。

证据完整时按 ID 核对，不依赖顺序。重复、增减行、逐行金额不符、导出行和不实、页面行和与总额不符、总额原文不一致均为业务缺陷。页面非空且导出为空数组视为缺行。只验证本次可见行和导出的对应关系，不能发现两者一致但同时偏离外部账本的情况。适用于可信计划和受控页面，不抵抗恶意并发篡改。

### Windows 桌面独立验收

脚本条件见[运行说明](../develop/运行说明.md#windows-桌面验收)。其他平台在模型请求前拒绝 desktop 验收。`/verify` 仍只支持浏览器文本。仅接受已授权的可信计划，验收核实终态，不限制计划本身的中间操作。使用者应先确认目标和计划的副作用。

每次只调用一个工具。依次通过 `inspect_desktop`（只指定 `include_windows=false`，其余默认）、`validate_plan`、`review_plan_quality` 后才能 `run_plan` 一次。探测须证实本轮 Windows native 的窗口枚举、控件和文本读取能力可用。复查使用原始任务、本轮能力事实及现有质量规则，不接受模型填写证据、交付路径或复用旧复查。桌面条件不加入模型提示，本轮工具结果及派发错误仅向模型返回状态和裁决代码。本机保留首次阻断的原始原因，校验与复查失败的结构化问题随整轮结果的 `diagnostics` 返回。已有历史、用户输入和计划自行产生的副作用不在此隔离范围。

派发前核对可见窗口的 HWND、PID、完整标题。执行成功后，在已有桌面互斥范围内、会话关闭前，通过指定会话重新枚举一次控件，核对当前窗口、枚举目标及采样前后的身份。仅接受原生 UIA 返回集内精确匹配、唯一可见的节点。拒绝重复命中、合成 ID、回退、截断、到达深度 6 或返回 200 项的样本。使用原生标准化 text，不能排除 UIA 静默漏报、外部并发修改或验证关闭后的状态。

沿用本轮写入和结束复核。身份、采样或导出证据缺失、结构不符优先判为 `insufficient_evidence`。证据齐全时实测、预期、导出文本任一不一致判为 `product_defect`。观察错误保留在验收报告，不改执行状态。沿用浏览器的阻断、执行失败和整轮退出规则。

### 中断运行的核实记录

[运行记录](../../src/ai_automate_contro/ai/run_recovery.py) 保护 AI 终端普通问答、脚本请求、浏览器与桌面验收和补丁审批恢复中触发的计划运行。直接 Python 调用、独立 CLI 调试工具、cplan 和调度不在该范围。

同一项目使用 `.keygen/ai-runs.sqlite` 持久保存运行身份、源计划、实际入口、签名、预定目录、线程、轮次、调用标识、时间和核实依据。调用方传入映射后的源计划绝对路径。按解析并规范大小写后的源路径隔离租约，不因修改签名、变量、切换线程或使用调试副本解除阻断。租约由独立 SQLite 写事务持有，日志仅用短事务。首次建表提交后创建 `.keygen/run-leases/`，兼作已初始化标记。保留该目录时，主库缺失、为空或缺少运行表均报错。依赖本机文件锁与持久存储，不覆盖主库与标记一同丢失、恢复错误的同结构快照、项目副本、同一业务的不同计划或目录外部迁移。

运行前先提交 `running`。调用者核实正常执行结束才标记 `completed`，该状态不裁决业务。确知尚未执行时可标记 `not_started`。预留提交后、交出执行权前已发现轮次停止或关闭时，先结算为 `not_started`，再返回停止错误。原调用身份仍不可重放。结算失败不得放行。交出执行权后不能凭缺少输出推断尚未执行。异常、失败、停止或未标记退出保留 `unknown`，进程崩溃可能留下 `running`。两者都禁止同源再次进入。存储故障向上报告，不能绕过记录继续。

Textual 后端提交状态读取前绑定当前终端。即使刷新协程已取消，仍须等待该终端已提交的读取和主工作线程结束后才能释放检查点。关闭期间的新查询只返回未连接终端时的状态。中断切换时旧终端的读取不延长下一轮的等待期限。

终端主请求、独立验收、验收草案和压缩摘要沿用 SDK 的连接重试策略。每次准备模型 HTTP 请求时检查当前轮取消信号，已取消则不再发送。已经通过该检查的请求可能继续传输，退避等待不保证立即结束。连接重试只涉及本次模型请求，不重复执行计划或工具。

普通 ai ask 和交互对话的图调用抛出异常时，只列本轮已通过预留和取消检查、在生成提示前登记的运行。每个编号给出一条在同一项目执行的 `python main.py ai recovery show <run_id>` 命令，禁止自动重试。提示随 error 事件正文和 data.recovery_hint、CLI 的 formatted_error 或普通错误输出展示。无编号不增加提示。保留原异常和退出码，不推断执行结果，不替代进程退出后的 recovery list。

`ai recovery list` 只读查询已有账本，按登记顺序返回未决记录。缺库、缺少运行编号列或读取失败时返回 JSON 错误和非零退出码，不初始化账本或租约。使用 `ai recovery show <run_id>` 只读查询原账本，不初始化缺失的库。顶层 `ok` 和退出码只表示账本查询是否成功。保留原 `run`，新增 `local_evidence`。只在账本实际入口对应的 output 下按原编号后缀和目录读取普通文件，不跟随重定向或查询最新目录。分别核对 state.json 和 result.json 的计划路径、输出目录、运行名及状态，拒绝重复字段。state 和 result 各给出 path 和原始 data 或 error_type、error。两个可读文件的运行名、状态差异列入 differences。notice 明确两次读取并非原子快照，不能推断业务效果或解除阻断。运行中缺件或状态不同可稍后复查。

核实必须取得同源租约并指明原 `run_id`。仅人工已查明未生效（`no_effect`）或已补偿（`compensated`），并提供依据后，才允许新调用。已生效但未补偿或结果未知时继续阻断。相同核实幂等，冲突拒绝。保留原始状态和核实记录，核实不触发重跑。同线程同工具调用 ID 永久拒绝重放。

终端把运行租约保持到当前轮次收尾。实际执行前记录工具调用 ID、当前计划签名与运行目录，调试工作区先核实清单与原件的对应关系，再将原件、源副本和注入副本关联到同一源。一个源每轮至多执行一次。调试修复候选生成成功不代表其 `debug_run` 成功。普通主请求从首轮开始的每次响应均须有与工具调用匹配的结束原因，最后一次须完整 `stop`。失败、截断、断网、等待审批、上下文窗口不足和取消均不能靠后续回复解除。执行成功还需图正常结束，独立验收另要求整轮为 `passed` 或 `product_defect`，否则保留未结。

普通和审批恢复轮也使用各自的停止信号。退出或停止消费时先通知并解除等待，后台收尾后再关闭检查点。Esc 保留普通轮旧任务隔离和必要时分叉的行为。间接调试沿用终端人工确认。人工拒绝、脚本等待超时或取消后，停止新的执行和主请求，在动作边界中断，原错误可由工具结果或运行现场回查。即使触发器捕获等待错误也不得继续下游动作。已开始的操作可能生效。仅通过[本机核实命令](../develop/运行说明.md#核实中断的运行)登记人工依据，不向模型提供解除阻断的工具。

## 工具边界

AI 终端只能通过工具操作项目。

主请求按[工具分组](AI终端提示词与上下文策略.md#主请求工具分组)暴露当前阶段的工具。完整注册表继续用于服务端执行和 CLI 检查。

当前工具清单以 `src/ai_automate_contro/ai/terminal_tool_registry.py` 里的 `AI_TERMINAL_TOOL_SPECS` 为准，也可以用 `python .\main.py tool list` 查看；文档不再维护容易过期的完整静态枚举。工具按职责分为几类：

- plan 包发现、读取、创建、资源导入和受控写入：用于新建 `plan.json`、`config.json`、`docs/**`、`resources/**` 和 `sub-plans/*-plan.json`；`write_plan_package_file` 只能写本 AI 工具创建并记录的新 plan 包；用户提供本机输入文件时默认通过导入工具复制到当前 plan 包 `resources/`；拒绝 `output/`、`profiles/`、`.keygen/`、缓存、pyc 和 egg-info 路径。
- 执行线取证和质量门禁：browser plan 面向真实网站时，`inspect_web_page` 必须在最终 plan 前优先使用；desktop plan 面向真实桌面 App 时，`inspect_desktop` 应优先用于获取平台、backend、`capability_matrix`、权限/依赖、窗口列表、可选控件树摘要和截图路径；`inspect_desktop` 返回结构与 plan 内 `desktop_capture type=observe` 的统一观察 payload 对齐。`review_plan_quality` 会结合最近探测上下文、用户需求和 plan 内容做门禁。desktop plan 不要求 `inspect_web_page`、`open_browser` 或 `navigate`，质量门禁使用 `inspect_desktop` 摘要、`open_desktop`、`capability_matrix`、`desktop_app`、`desktop_capture type=observe`、窗口列表、控件列表/dump/定位/文本/状态/表格/树、控件断言、截图、状态快照、权限诊断、桌面标注、桌面断言和运行产物做证据；App 启动、窗口生命周期控制和 `desktop_element click/set_text/select/invoke/select_cell/expand_tree/collapse_tree/select_tree/invoke_menu/scroll_element` 本身不能替代窗口、控件、截图、等待或断言证据。
- 运行、产物和失败分析：运行证据仍留在当前 plan 包 `output/`；用户明确要求 Downloads、桌面或绝对路径时，最终交付通过 `export_local_file` 写出，不要求用户手动复制。
- debug workspace 和补丁：无 AI 人工调试走 `cplan debug-*`；AI 修复先写 `injected-plan/`、`notes.md` 或 `report.md`，生成补丁后再经审批应用。
- 渐进式读取、会话召回和可见计划：文本搜索、文件切片、压缩归档读取和 `update_work_plan` 都属于 AI 终端内部工作流能力，不放入 `cplan`。

新建 plan 包可以通过受控工具直接写入白名单文件。已有原始 plan 的修复必须形成可读补丁，并经过用户确认。
所有修复候选必须先落到当前 debug workspace 的 `injected-plan/`，再由 `generate_debug_patch` 生成补丁。

schedule 的创建、启用、禁用、删除和查询可以通过 AI 工具管理；立即运行 schedule 会启动 plan，AI 工具直接调用 `run_schedule_now` 会被拒绝。需要立即触发时使用无 AI 管理入口 `cplan schedule run-now <id>`。

结构化工具也可以直接从 CLI 调用，便于脚本、CI 和回归验证：

```powershell
python .\main.py tool list
python .\main.py tool check
python .\main.py self-check ai-terminal
python .\main.py self-check ai-tools
python .\main.py self-check ai-desktop-loop
python .\main.py self-check ai-real-desktop-loop --api-key-file D:\模型密钥.txt --max-attempts 5 --retry-delay-seconds 3
python .\main.py self-check ai-real-execution-line --api-key-file D:\模型密钥.txt --max-attempts 5 --retry-delay-seconds 3
python .\main.py tool schema validate_plan
python .\main.py tool call list_plan_packages --args-json '{"filter_text":"ai"}'
```

`apply_debug_patch_after_approval` 有双重保护：AI 终端通过 `HumanInTheLoopMiddleware` 在工具执行前中断，只有用户在终端输入 `/approve` 后才会通过 `Command(resume=...)` 恢复；工具自身仍要求参数包含 `approved: true`，避免绕过终端审批直接调用。

AI 终端渐进式文本搜索只支持 `ripgrep` 的 `rg` 命令。缺失时必须先安装 `ripgrep`，或经用户确认后由助手执行 PowerShell 全局安装命令；工具层不提供 Windows 内置搜索兜底。

`self-check ai-tools` 不调用真实模型，但会真实构建 LangChain `StructuredTool`、验证共享 Pydantic schema 绑定、通过工具 invoke 执行 `validate_plan`，并确认受保护工具在没有 HITL approve resume 时被拒绝。

`self-check ai-desktop-loop` 不调用真实模型，但会通过 AI 终端工具注册表完整走桌面工具链：`inspect_desktop`、创建 desktop plan、写入、校验、`review_plan_quality`、`run_plan`，并在 Windows WinForms 或 macOS Swift/Cocoa 受控窗口中验证桌面 JSON 产物；失败分支会读取 `desktop_diagnostics` 和 `desktop_repair_suggestions`，创建 debug workspace，用 `propose_debug_fix` 基于 `selector_hints` 修正 Element Locator，运行 `run_debug_plan`，生成只包含 `plan.json` 的 debug patch，并验证未审批的 `apply_debug_patch_after_approval` 仍被拒绝。

`self-check ai-real-desktop-loop` 调用真实模型，适合在有临时中转账户时跑端到端验收。它把密钥文件中的 URL 和 `sk-*` key 解析到当前进程环境变量，在临时项目根里让模型调用 `inspect_desktop`、创建 desktop smoke plan、校验、质量复查、运行并读取产物；连接、超时或中转服务瞬态错误默认最多尝试 5 次，每次外层重试按 `--retry-delay-seconds` 线性退避等待，可用 `--max-attempts` 和 `--retry-delay-seconds` 调整；缺密钥或非 Windows/macOS 时跳过。

`self-check ai-real-execution-line` 调用真实模型，只回归执行线确认，不创建 plan。它覆盖明确网页、明确桌面、PowerShell 终端窗口、Windows Explorer、混合不明确、平台词浏览器和 Open/Save 文件对话框，要求不明确场景先问用户确认，且不得调用 plan 写入或运行工具。

`self-check ai-terminal` 不调用真实模型，用本地夹具验证会话摘要、`resume` 选择器、常用命令流、压缩归档、图片附件 metadata 和图片 data URL 原文保留。

AI 调试修复的详细隔离工作区、注入规则和用户协助流程见 [AI调试修复工作流](./AI调试修复工作流.md)。

## 专项 AI 边界

专项 AI 不等于 AI 终端。专项 AI 只做可控任务：

- 文本分类。
- 文本结构化抽取。
- 数据清洗。
- 字段归一化。
- 简单内容生成。

专项 AI 必须具备：

- 固定输入 schema。
- 固定输出 schema。
- 固定系统提示词。
- 服务别名。
- 输出解析和校验。
- 失败产物保存到当前 plan 包 `output/ai/`；普通浏览器执行失败会保存失败 HTML 和失败页面状态，只有配置开启时才保存失败截图。

专项 AI 不负责创建、运行、修复 plan。

第一版专项 AI 以统一 `ai` action 落地，通过 `type` 区分 `connectivity`、`extract_data`、`classify_text`、`transform_data` 和 `summarize_text`。它使用 OpenAI-compatible 服务配置，优先请求结构化 JSON 输出，再进行本地 schema 校验，并把请求摘要、原始响应、解析结果和校验信息写入 `output/ai/`。

chat completions streaming 解析有独立本地回归入口 `python .\main.py self-check ai-stream`，用于在不访问模型服务的情况下验证 chunk、reasoning chunk 忽略、SDK 对象和空流拒绝逻辑。

真实模型服务配置按本地调试原文优先处理；示例配置也可以按需要保留真实密钥，工具不做自动脱敏或拒写。

## 设计结论

- `main.py`/`aic` 是 AI-first 入口，`cplan.py`/`cplan` 是无 AI plan 管理入口。
- Textual 客户端负责 AI 对话、工作计划、队列、工具进度、审批和错误显示。
- AI 后端负责 plan 级协作，并通过结构化工具调用确定性能力。
- 执行器负责 plan 运行、等待态、事件流和运行产物。
- LangGraph 用于 AI 终端，不接管浏览器执行。
- 专项 AI 是受控数据处理组件，不参与 plan 管理。

## 质量复查中的计划定义文件

从用户请求推断交付文件名和是否需要产物时，“使用 json_value 写 plan.json”和独立分句开头的“plan.json 用 json_value 写入”描述计划编排。仅忽略该短语，支持省略空格及常见引号。其余意图分析和原始请求不变。显式 `planned_output_path`、文件名标签仍优先，要求导出 plan.json 时照常检查交付。
## 写入前的文本核对

普通 run_plan 在同一次步骤列表执行中，前一步浏览器 extract type=text 成功、紧接着 write type=text 非追加保存成功时，write_receipts.items 对应项增加 matches_previous_text_extract。比较的是实际 inner_text() 与传给文本流的字符串，保留所有空白与换行差异。文件编码和系统换行转换在比较范围外。只传布尔值，不增加正文或文件读取。循环迭代、递归调用、子计划进出及异常不会延续该比较，其他情形省略字段。

相同的常量也会匹配。匹配无法证明来源、当前文件内容或业务目标达成。读取文件、核对业务值和处理未决状态的要求保持不变。失败回执仍只列已完成保存的项。调试副本不返回写入回执。

## 网页控件的原生禁用状态

inspect_web_page 在 inputs、buttons 和 forms[].controls 的控件匹配浏览器 :disabled 时返回 disabled=true，包括继承自禁用 fieldset 的状态。字段缺失不能证明控件可以操作。该标记不表示 ARIA 声明、只读、遮挡或后续状态。浏览器提示引导按现场核实操作前提和结果。

### 本轮答复边界

ask_once 的 assistant_message 和非流式兜底只取终态消息列表末条普通 AI 回复。保留文本首尾空白，包括纯空白。无消息、末条非 AI 回复、含工具调用或无效调用时返回空串，不回溯历史。等待审批期间 assistant_message 为空串，审批信息仍由 pending_approval 与 approval_requests 提供。
