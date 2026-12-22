# AI 终端提示词与上下文策略

## 目标

write 的 path 推荐使用类型分区内的相对文件名。首段已是对应分区名时只计一次。写入回执和 read_output_artifact 的 relative_path 从包内 output/ 起算，包含分区名。用户指定的交付位置另行核实。产物核对优先使用 evidence 组。按实际运行入口和相对包内 output 的路径读取，路径未知先列出。路径已知可直接读取。报告用于核对运行概况，检查所属运行。已有证据完整且无变化迹象时无需重复查报告或目录。运行目录用于定位该次执行的证据，写出文件可能位于包的共享分区。核对实际路径、当前运行证据与内容完整性，旧文件或路径回退本身不能证明本次成功。

知道动作名时，优先用核心工具 `read_action_handbook` 一次查阅相关动作。传执行线 `automation_type` 和 1 至 8 个 `actions`，按首次出现顺序去重。只按当前执行线和通用动作集合读取 `handbook/actions` 对应目录下同名 Markdown，不能传文件路径。逐项提供来源、前 60 行以内的原文及续读行号，正文上限按单篇 4096 个 UTF-8 字节计算，不含行分隔符。字节截断从未读完的当前行续读，行数截断从第 61 行续读。缺失、不适用或歧义须逐项明确，保留有效结果。手册只能证明字段与示例，页面定位及交付仍需实际证据。

手册搜索用 `grep_project_text(root_path=...)`，读取单文件用 `read_project_file_slice(path=...)`。检索的 match_count 仅计返回的命中行，truncated 仅表示还有未返回的命中行。末条命中之后仍返回同文件请求范围内的非命中上下文，不计入命中上限。提示与工具说明区分两个参数。后续操作依赖前一项回执时逐项请求，禁止把未确认的写入当作已完成。

浏览器层提供常用动作的最小字段提示。按现场证据选用，字段不确定时再查对应手册，已核实的片段无需反复读取。单次常量可直接使用，需要复用或参数化时保留变量。已核实成功且没有未决事项时遵守用户指定的答复格式，失败、缺证、审批和待核实时如实说明。

AI 终端要同时满足两个目标：

- 少打扰用户：能通过工具、上下文、plan、handbook、网页检查或运行证据自行确认的事情，不反复追问。
- 不瞎干：如果缺失信息会导致错误 plan、越权操作、真实账号风险、返工或不可逆动作，必须在开始执行前一次性问清楚。

这份文档用于跟踪 AI 终端提示词、上下文注入和长会话缓存策略的长期设计。它不替代 `handbook/` 的 action 说明；`handbook/` 仍是 plan 字段和示例的权威来源。

## 外部借鉴

OpenAI/Codex 和 Claude/Anthropic 的共同方向是分层管理提示词：

- 稳定身份、行为原则、工具边界和项目规则放在最前面。
- [工具参数自纠](AI终端与交互式执行架构.md#工具参数自纠)通过工具结果反馈错误。损坏 JSON 的原文仅作为数据随临时工具结果交给模型，不能作为用户消息或审批依据。重问使用相同的工具范围并重新计算窗口占用。
- 当前线程的[工作计划与目标](AI终端与交互式执行架构.md#工作计划状态)从图状态加入动态上下文。压缩后仍按当前目标、约束、阻塞和逐项证据接续，用户最新要求优先。历史进度不授予操作权限。
- 按用户整项委托判断是否规划。跨文件比对、组合检查等只读任务也要先建立目标和步骤。缺必要信息时先记录阻塞，恢复后按原条件编号更新证据再答复，避免重复生成目标。完成检查可以得出业务不通过的结论。简单问答和单个只读查询直通。模型负责理解任务，普通轮次的多步调用另由[派发前检查](AI终端与交互式执行架构.md#工作计划状态)约束。
- 项目级规则用类似 `AGENTS.md` 或 `CLAUDE.md` 的文件承载，作为长期记忆和协作契约。
- 当前任务、当前路径、最近输出、压缩摘要等动态状态放在后面，并保持短小、结构稳定。
- 长日志、完整 HTML、完整事件流和大型产物不直接塞进模型上下文，而是先给路径、摘要和受限读取工具。

OpenAI prompt caching 和 Anthropic prompt caching 都依赖长而稳定的前缀。缓存友好的提示词结构不是“少写规则”，而是把稳定规则固定下来，把变化内容移动到后缀。Codex 本地项目也能看到类似分层：`base_instructions` 是稳定基础指令，运行时上下文和 developer 更新是后续消息，长会话靠压缩和上下文更新维持。

参考资料：

- [OpenAI Prompt Caching](https://platform.openai.com/docs/guides/prompt-caching)
- [OpenAI Codex AGENTS.md](https://developers.openai.com/codex/guides/agents-md)
- [OpenAI GPT-5.1-Codex prompting guide](https://cookbook.openai.com/examples/gpt-5/gpt-5-1-codex-max_prompting_guide)
- [Anthropic Prompt Caching](https://docs.anthropic.com/en/docs/build-with-claude/prompt-caching)
- [Anthropic Clear and Direct Prompting](https://docs.anthropic.com/en/docs/build-with-claude/prompt-engineering/be-clear-and-direct)
- [Claude Code Memory](https://docs.claude.com/en/docs/claude-code/memory)

本地 Codex 参考路径：

- `/Users/anminhu/temp-project/codex/codex-rs/protocol/src/openai_models.rs`
- `/Users/anminhu/temp-project/codex/codex-rs/core/src/context_manager/history.rs`
- `/Users/anminhu/temp-project/codex/codex-rs/core/src/session_startup_prewarm.rs`
- `/Users/anminhu/temp-project/codex/codex-rs/core/gpt_5_2_prompt.md`

## 启动判断

AI 终端收到新需求后，先做一次轻量任务判定，不急着写 plan 或跑调试。

需要先确认的典型信息：

- 目标：用户到底要创建、运行、修复、解释还是总结 plan。
- 执行线：目标是浏览器网页自动化，还是本机桌面应用/系统级键鼠控制。
- 范围：目标 plan 包、目标 URL、目标文件、账号环境、输出格式或验收标准是否明确。
- 权限：是否需要登录、验证码、二次验证、真实支付、真实发信、真实账号变更或人工确认；本机调试数据按原文保留。
- 风险：是否可能写错目录、覆盖已有 plan、修改原始 plan、删除产物或把密钥写进仓库。
- 证据：是否已有网页 DOM、截图、HTML、失败输出或可运行 plan 作为依据。

确认时要一次性问关键问题，不把可预见的问题拖到执行中才暴露。问题应短、具体、可回答；不要把用户已经提供的信息再问一遍。

## 自主取证

AI 终端优先用工具补足事实，而不是把所有不确定性都抛给用户。

可以自主确认的事情：

- 用 `list_plan_packages` 找现有 plan。
- 用 `read_plan_package` 看 plan 包结构。
- 用 `grep_project_text` 和 `read_project_file_slice` 查 handbook、docs、plan、config 和资源。
- browser 线用 `inspect_web_page` 检查真实 URL 或本地 HTML；涉及登录、验证码、二次验证、后台菜单或动态页面时，再创建并运行 `open_browser.headed=true` 的探索 plan。
- desktop 线按当前运行环境判断平台、backend、权限和可用能力，不把某个操作系统写成产品优先级。先用 `inspect_desktop` 获取平台、backend、`capability_matrix`、权限/依赖、窗口列表、可选控件树摘要和截图路径；`inspect_desktop` 与 plan 内 `desktop_capture type=observe` 使用同一观察 payload 结构。需要进一步运行证据时，再用 `desktop_capture type=observe`、桌面窗口列表、截图、状态快照、权限诊断、控件/图像证据或轻量探索 plan 降低不确定性；`review_plan_quality` 缺少 `inspect_desktop`/`capability_matrix`/窗口/控件/截图探测证据或 plan 内桌面运行证据时必须失败；不要把桌面取证写成网页探测，也不要要求 `open_browser` 或 `navigate`。
- 用 `read_latest_run_state`、`read_latest_run_report`、`read_run_log`、`read_run_events` 和 `analyze_latest_run_failure` 获取运行证据。
- 用 `validate_plan` 在写入或修复后做结构校验。
- 用户提供本机输入文件但没有明确要求长期依赖该路径时，用 `import_plan_resource_file` 复制到当前 plan 包 `resources/`，再写 `resources/...`。

不能自主假设的事情：

- 用户账号、密码、一次性验证码、短信、邮箱验证或二次认证。
- 真实支付、真实下单、真实发信、真实删除或修改生产数据。
- 网站安全策略、验证码绕过或权限绕过。
- 用户业务目标存在多种合理解释，且选择会明显影响 plan 结构。
- 用户没有明确说明执行线，且需求既可能是网页也可能是桌面应用；此时必须先确认 `automation_type`，不能边写 plan 边猜。
- 目标目录不明确，且默认落点可能覆盖或污染已有需求包。
- 可复现资源位置不明确时，不能默认依赖另一个 plan 包的 `resources/`、本机绝对路径或本机绝对 `file://` 路径；应复制到当前 plan 包 `resources/`，并使用 `{{resources_file_url}}` 或 `resources/...`。
- plan 输入路径可以使用当前 plan 包资源、本机绝对路径、共享盘、外部工作目录或越出当前 plan 包的相对路径；工具不因路径位置拒绝。

## 打扰用户的边界

AI 终端应按下面顺序决策：

1. 能用上下文直接确定：直接执行。
2. 能用只读工具确定：先取证，再执行。
3. 执行线不明确：先问用户确认 browser 还是 desktop，再进入对应 handbook。
4. 能创建探索 plan 降低不确定性：先创建并运行探索 plan；浏览器需要人工动作时，必须停在同一个可见 Playwright 浏览器窗口里交接；桌面需要授权或人工动作时，必须说明当前桌面窗口、权限缺口和继续方式。
5. 需要用户授权、一次性验证码、二次验证、外部设备确认或业务选择：开工前问清楚，执行时通过对应执行线承接。
6. 执行中出现新的安全门槛、页面状态变化或桌面权限缺口：暂停并说明当前证据、缺口和用户要在哪里完成操作。

执行中可以打扰用户，但必须有明确理由。典型理由是登录态过期、验证码出现、页面需要人工判断、工具证据互相矛盾、补丁应用需要批准。网页流程的人工介入不能要求用户另开自己的浏览器；必须依托当前 headed Playwright 浏览器和 `manual_confirm`。

## 提示词分层

主模型按以下顺序组装请求。

```text
稳定系统提示词
  -> 项目规则和工具边界
  -> 与当前探测组对应的创建细节
  -> 当前线程动态上下文
  -> 用户本轮消息和附件
```

稳定系统提示词应少改，主要放角色、边界、工具使用原则、开工前判断、用户确认策略和回答要求。

核心始终包含执行线判断、取证、审批、风险与停止条件、人工交接及质量门禁。浏览器和桌面创建期间保持对应探测组。选择 browser 后追加网页创建细节，选择 desktop 后追加桌面创建细节，默认和其他组省去两者。两种操作示例不混发。当前线程状态放在细节之后。工具分组选择预检、自动及手动压缩和最终模型请求使用相同的系统消息构造。独立评测保留自己的提示和工具。

动态上下文包括：

- `current_plan_path`
- `current_debug_workspace`
- `latest_output_dir`
- `latest_desktop_inspection_platform`
- `latest_desktop_inspection_backend`
- `latest_desktop_inspection_capability_limitations`
- `latest_desktop_inspection_window_count`
- `latest_desktop_inspection_focused_window`
- `latest_desktop_inspection_element_match_count`
- `latest_compression_summary_path`
- `latest_compression_messages_path`
- `latest_compression_archive_dir`
- `work_plan_id`
- `work_plan_lifecycle`

动态上下文只保存路径和短摘要，不保存完整日志、完整 HTML、完整事件流或完整图片内容。工作计划事项和摘要与这些标识同存在线程 checkpoint 中；活动计划存在时，用户后续消息被标记为该计划的“引导/纠正”，不能被当作新计划开端。

工具结果产生的上下文状态（路径与 `latest_*`，如 `latest_plan_quality_review_*`）在回合内立即进入运行时视图供同一回合门禁读取，并在图调用（普通回合、审批恢复段、`/verify` 验证段）正常返回后一次写入线程 checkpoint；回合取消或异常时待写更新丢弃，线程存在未决审批中断时保留待写更新、待恢复段结束后再写入；未正常完成的回合不写入上述待写上下文状态。图运行期间 `/plan`、`/status` 顶层 `context_state` 对已成功提交的工作计划（含自动推进）显示本回合覆盖值，回合结束或切换线程后回到 checkpoint 视图。

## 缓存策略

缓存友好的目标是最大化请求前缀匹配：

- `build_system_prompt()` 返回的稳定文本尽量不随线程、路径、时间、plan 名称变化。
- 动态上下文固定格式追加到后缀，字段顺序稳定，空字段不输出。
- 工具列表、schema 和描述保持稳定；新增工具集中修改并跑工具自检。
- 压缩摘要只保存继续工作需要的稳定结论，不记录流水账。
- 大型内容通过路径和受限读取工具渐进读取，不进入长期上下文。

当前实现已经把动态上下文追加在 system message 尾部。短期可以接受；后续若要进一步优化，应评估改成独立的后缀消息或更严格的固定格式，确保稳定系统提示词完全不被动态文本重建污染。

## 主请求工具分组

多步任务先规划，再执行业务。当前工具已够用时不重复选组。确需切换且目标组明确时，提示模型首批一起提交一次 `update_work_plan` 和一次 `select_tool_groups`，不夹带业务或审批。要求每次只调用一个工具时，按规划、选组顺序串行。核对两项回执均成功后才继续业务。部分成功时保留成功项，只修正失败项，整批未执行时按原错误重新判断。选组不能替代规划或授权。这些指引不改变实际派发规则。

当前终端使用 Chat Completions 兼容的函数调用。按注册表中的 `group` 和 `model_discoverable` 生成工具列表，组内沿用注册顺序。核心组 core 始终提供工作计划、归档回读、动作手册、文本搜索、文件切片和 `select_tool_groups`。默认还提供 plan 和 execution。其他受控评测独立注入的工具集不混入项目工具。当前服务不发送供应商专有的延迟加载字段。

选择工具时传入需要的全部非核心组，固定顺序为 browser、desktop、plan、execution、debug、evidence、schedule。显式空列表只留核心。重复、未知、同时选择 browser 和 desktop 或一批多次选择都报错，不改原选择。选择返回组名和工具名，不调用目标工具。CLI 调用只预览。终端将成功结果写入图的 `active_tool_groups`，同批调用沿用旧组，下一次主请求生效。重开与压缩沿用图状态，新线程及缺少该字段的历史线程使用默认组。

选择写入前，按目标工具和当前系统提示、输出预留、当前用户轮次及选择回执复核窗口，已知无法容纳时拒绝切换。并行工具尚未产生的结果仍由下次请求的压缩和预算检查处理。自动与内部手动压缩、最终发送使用同一工具视图。

组选择只控制工具发现，不授予权限。所有工具继续执行原有参数校验、审批和质量门禁。模型发起的浏览器及桌面探测只能执行当前可见的一条线。未知调用不列出所有工具。立即运行调度不进入模型工具列表或发现结果，沿用原有拒绝规则。

## 主模型窗口预算

模型参数遵循[服务配置](../../handbook/reference/config.md)。图片每张固定估算 1024 token。终端、摘要、验收草案与分类使用 Chat Completions，发送 max_completion_tokens 和可选 reasoning_effort。专项 AI 使用同一约束，另计请求中的格式定义，Responses 映射为 max_output_tokens 和可选 reasoning.effort。窗口不足时拒发并报告原因。主请求从第一轮起核对原始结束帧和工具参数，截断时禁止派发，已执行的操作保留待核实状态。仅在[工作计划截断恢复](../plans/计划-0085-工作计划截断恢复.md)的条件下，临时请求只提供 update_work_plan，使用原系统提示加简短重生成指引，不带当前计划短引用示例或截断参数。每次请求重新核对取消信号和上下文窗口。摘要截断不归档，分类截断按不明确或纠正处理，专项返回截断或失败不得采纳结果。

终端按服务配置估算主模型窗口。系统提示含动态状态，工具按当前 schema，历史文本含工具调用，图片按附件元数据或已展开图片块计数，另预留输出。使用 LangChain 近似计数，不能保证供应商实际计数一致。扣除系统、工具和输出预留后，历史达到剩余容量一半时先折叠旧工具结果再判断。仅当前视图决定触发，不按先前模型报告触发。

自动压缩尽量保留历史可用容量的四分之一，保护最近用户消息及其后的消息和工具调用对。无安全切点且原请求可容纳时继续。无法容纳固定开销或必留内容时拒绝发送。摘要使用折叠视图，归档保存原文。摘要请求发送前单独估算文本和输出预留，超限、无可用文本或空白摘要均明确失败。写归档前用拟提交的摘要、路径和保留消息复算。未缩小或超限则记录诊断并放弃替换，原请求仍可容纳时继续，否则报错。最终发送前按实际系统、工具和展开的图片复核，超限不发主请求。

## 压缩后的任务恢复

普通模型请求依据 current_plan_path 映射原计划，只读查询该来源尚未核实的运行。系统消息追加运行编号、状态及禁止自动重试提示。当前线程当前轮正在结算的 running 除外。预检、工具组切换、压缩和主请求共用此逻辑。提示不写入图状态或历史，核实后下一次请求不再追加；历史原文保留。首次无账本不建库，曾初始化却缺库或查询异常时明确提示无法确认，不能推断安全。提示不授予权限，执行仍须通过原运行门禁。独立验收请求不变。

自动压缩与内部手动压缩将模型摘要和可核对的历史分开。摘要仅作背景，摘要流不进入主回复。摘要输入沿用最近约 16,000 token 的裁剪。若裁剪未留下消息，从非空历史文本提取有界首尾，标记省略并复核请求预算。空白响应和无文本仍报错。归档 `summary.md` 保存模型摘要，`messages.jsonl` 保存压缩前的全量消息。

合成消息按原归档和从 1 开始的行号列出被压缩的用户文本、图片数量、补丁工作区及工具结果。补丁只在同批次按调用 ID 配对，保留原始状态，缺失或无法唯一配对时标为未知。请求参数、结果正文和摘要都不能证明授权或业务通过。新补丁仍按原流程单独审批。当前工作计划、未结步骤、计划路径、调试工作区和最新输出沿用图状态和系统上下文。已折叠的工具证据保留本次实际生成的原文引用。

用户文本和补丁结果超过 2048 个字符时展示首尾各 1024 个字符及省略提示，完整文本通过当前线程的 `read_compression_archive` 工具按 `tool_result` 分页读取。合成消息的本地元数据保存结构化记录，重开和再次压缩沿用原定位，不把合成摘要重复收作用户输入。历史无标记消息不迁移。记录纳入候选复估，原文保存失败不替换。内部手动压缩无切点时只归档，有切点但候选无益或超窗时报错且不切换归档。

## 压缩归档回读

`read_compression_archive` 以原始线程 ID 精确匹配归档清单中的 `thread_id`。目录名仅用于定位，多个线程可能共用目录。列表和默认回读按目录名倒序，先核对归属，再取限量、预览或最新项。扫描跳过缺失、损坏或线程标识无效的清单并记录原因。显式指定目录或文件时，仅接受当前线程 compressions 目录的直接子目录，清单错误直接报告，跨线程拒绝。此规则覆盖列表、摘要、消息、清单和搜索。已有归档无需移动。`tool_result` 仍使用独立的原文库。

## 历史工具结果与原文回读

主模型请求只折叠历史副本，最新连续的工具消息完整发送。检查点、客户端、工具原始返回和审批流程不变。仅在当前模型可用 `read_compression_archive` 时处理至少 4096 个 UTF-8 字节的成功 JSON 对象。搜索命中和文件行仅展示前两条。失败分析及准备调试工作区中的分析折叠日志尾部、事件尾部、报告正文和变量快照摘要，保留原始错误、失败步骤、状态和证据路径。旧工具原文回读页可省略正文，仍指向原结果和原页范围。错误响应、未知工具和不节省字节的结果维持原样。

折叠结果包含 `_folded`，列出省略字段、原消息字节数和回读参数。按原始线程 ID 和完整工具字符串的 SHA-256 在 `.keygen/ai-tool-results.sqlite` 保存原文，冲突不覆盖。仅在核实原文可用后发出引用。归档失败时记录错误，保留原消息。回读以当前线程为准，不接受文件路径替代 ID。不存在、内容损坏或参数越界明确失败。分页语义见[手册](../../handbook/reference/config.md#ai_services)。

## 当前落点

已存在能力：

- `src/ai_automate_contro/ai/prompts/terminal.py`: AI 终端稳定系统提示词。
- `src/ai_automate_contro/ai/terminal_context.py`: 当前 plan、debug workspace、latest output 和压缩归档路径注入。
- `src/ai_automate_contro/ai/prompts/session_compression.py`: 长会话压缩提示词。
- `src/ai_automate_contro/ai/terminal_tool_registry.py`: AI 终端工具单表。
- `src/ai_automate_contro/ai/tool_schemas.py`: 工具参数 schema。

短期改造：

- 在系统提示词中加入“开工前判断”和“自主取证优先”规则。
- 明确只有关键缺口才问用户，且应在开始执行前一次性问清楚。
- 保留真实网页最终 plan 创建前必须 `inspect_web_page` 取入口证据、必要时运行 headed 探索 plan 的硬规则；同时新增 desktop plan 创建前优先 `inspect_desktop` 探测，以及 `capability_matrix`、窗口、控件、控件树 dump、控件断言、截图、权限和状态证据规则，质量门禁按 `automation_type` 分流；缺少桌面探测证据或运行证据时 fail，`desktop_element click/set_text/select/invoke/select_cell/expand_tree/collapse_tree/select_tree/invoke_menu/scroll_element` 只算操作推进，不算识别证据，`desktop_element get_table/get_tree` 算控件读取证据。
- 新增执行线判定规则：创建 plan 前必须明确 `automation_type`，不明确时先问用户；browser 和 desktop 分别读取对应 handbook 入口。
- 会话启动使用 `--thread` 指定的线程，省略时为 `default`；`/resume` 可切换到已有线程。会话索引与 checkpoint 合并，索引不作为覆盖图状态的真相源。
- 工作计划使用 `start`、`continue`、`complete`、`cancel` 生命周期；活动计划期间拒绝第二次 `start`，用户引导、中断介入和队列消息均延续同一计划。

中期改造：

- 把动态上下文格式收敛成更稳定的后缀块，并增加自检覆盖字段顺序和空字段行为。
- 给 AI 终端添加“澄清决策”回归用例，验证模型不会在目标 URL、登录方式、输出要求缺失时直接写 plan。
- 给真实网页 plan 新建流程增加回归：模型先调用 `inspect_web_page`，再按需创建并运行 `open_browser.headed=true` 的探索 plan；需要人工动作时必须通过同一个 Playwright 浏览器里的 `manual_confirm` 交接。

长期改造：

- 评估将稳定系统提示词、项目规则、工具行为准则拆成独立 prompt section，以便变更审计和缓存命中分析。
- 用真实任务抽查压缩后模型能否依据历史记录恢复目标、未决问题和下一步。

## 验收标准

一次提示词或上下文策略变更至少满足：

- 没有把动态路径、时间、日志或大型产物插入稳定系统提示词中间。
- 不鼓励模型绕过工具边界、验证码、登录安全策略或用户审批。
- 对新建 plan 和修复已有 plan 的写入路径边界清楚。
- 对新建可复现 plan，不硬编码本机绝对 `file://` 路径，也不依赖其他 plan 包资源。
- 对用户提供的本机输入文件，推荐导入当前 plan 包 `resources/` 以便复现；用户要求固定本机路径时可以直接写绝对输入路径。
- 对真实 URL plan，仍要求先拿页面证据。
- 对真实 desktop plan，仍要求先拿 `inspect_desktop`/`capability_matrix`/窗口或控件探测证据，并在 plan 内保留桌面运行证据。
- 重启客户端后会恢复当前线程的 checkpoint、当前 plan 和工作计划；活动工作计划不能被第二份待办替换。
- 修改 Python prompt 文件后至少运行 `python -m py_compile`。
- 修改工具、上下文注入、会话、压缩或图片附件逻辑后运行 `python .\main.py self-check ai-terminal`。


## 副本路径上下文

调试运行成功时，从同一次返回的 `result.plan_path` 和 `result.output_dir` 更新当前计划和最近输出目录。失败的 `read_output_artifact` 不覆盖当前路径。详见[副本产物读取](./AI调试修复工作流.md#副本产物读取)。


## 计划短引用

普通终端在当前工具展示引用时，若模型把仅含 ref 的八位小写十六进制引用对象写成 JSON 字符串，且没有对应字面路径，整批返回未执行并要求纠正。禁止自动转换执行。原始路径与真正对象仍按下述契约处理。

若当前工具已无引用，仍对本轮普通请求中该工具实际展示过的同码字符串执行上述检查，提示核实后改用完整路径。仅在流响应验证成功后记下工具名与短码，不记录旧路径。换组预检、其他工具和前轮的展示不计入。

普通终端默认每轮最多 160 个图步，独立验收仍默认 128 个图步。服务已指定 `graph_recursion_limit` 时两者均沿用指定值。图步包含中间件和工具处理，不能直接换算为模型请求次数。达到上限后保留原中断、未决核实与防重放行为。

本轮图剩余步数不超过上限四分之一时，普通终端在本次请求中提醒及时核对已有证据并收尾。自动压缩按下一步模型请求预估。普通工具换组预检按发起请求后四步的模型请求预估，未取得步数时不沿用上次的值。提醒计入上下文估算，不写入会话，不代表成功，也不改变执行权限、审批、未决核实和纠正上限。

普通终端每轮仅保留当前线程一个已确认的绝对 `plan.json`。单次调用成功创建、写入、读取计划包，或通过校验、质量复查、调试校验或调试运行后，从正式工具结果取得入口。当前上下文与该入口相符时，模型可在当次展示的 `validate_plan`、`review_plan_quality`、`run_plan`、`read_plan_package`、`read_latest_run_report`、`list_output_artifacts`、`read_output_artifact` 中使用 `plan_path: {"ref":"当次枚举值"}`。字符串仍按原路径处理。写入、工作计划绑定、审批、独立验收及 CLI 不接受引用。

引用只能单独调用。终端核对原始流后，在参数校验和派发前分别检查绑定。过期、跨轮、切换入口、文件身份变化、非当前工具展示的引用或混合批次均拒绝。身份检查包括规范路径、设备、文件号、大小和修改时间，不能替代运行前质量签名。模型历史保留原参数，执行器、进度证据和账本使用真实路径。引用映射不保存到会话。


## 当前请求的引用示例

普通终端在有效引用和支持它的可见工具同时存在时，在动态系统消息中展示当前 JSON 参数片段与适用工具名。预检、压缩估算和实际请求复用相同构造。无适用工具或引用失效时省略。其他入口、写入和工作计划绑定使用字符串。


## 改写后的引用纠正

核心提示说明工具组整体替换及编写时的组合。浏览器层说明会话字段必须匹配对应的打开步骤。改写后重新核对当次工具枚举。旧引用被拒时不推断原目标，不代为换绑。仅在确认目标与当前入口一致且工具展示引用时，模型才可按最新示例重新提交未执行的调用。

## 结果异常诊断实验

0041 仅在隔离实验中对照以下策略。用户允许诊断且运行通过但读回不符合目标时，用本次入口及证据目录读取事件尾部，区分完成顺序、提取值和原因假设。工具不可用或记录不足时说明缺口。停止要求优先，不重新执行。

## 运行证据尾读

read_run_log 和 read_run_events 按 LF 或 CRLF 读取最后若干物理行。字段内的 Unicode 分隔符和孤立 CR 不拆行。默认分别为 80 和 40 行，最多 200 行。has_earlier 为 true 表示本次返回范围之前还有记录，false 表示已到文件首，缺失文件为 null。请求零行或负数返回空列表，非空文件仍有更早记录。已到文件首且文件未变化时无需再扩大行数。记录缺失不能证明对应动作未发生，也不能据此确定原因。

### 产物原文完整性

read_output_artifact 按 UTF-8 严格读取文本。字节上限切开的末尾字符留在预览之外，截断预览不能证明全文。可见范围内非法编码或文件末尾残缺时保留解码错误，不更新上下文。合法的 U+FFFD 原样保留。空文件可完整读回。

在产物读取工具说明中告知模型严格解码的范围。content_complete=true 说明本次读回的文本完整，用户要求交付原文时保留所有字符。仍须独立核实实际路径和本次写出证据。

只有严格解码后的可见文本含 U+FFFD 时，read_output_artifact 才附 encoding_evidence。literal_codepoint 和 source_bytes_hex 标明码点与文件原始字节。first_byte_offset 从文件起点按字节从 0 计，occurrences 仅计可见范围内完整的该字符。note 说明其来源。截断探测字节不参与取证。该证据不能证明写入之前数据是否已损坏。

### 主计划覆盖提示

write_plan_package_file 在工具描述和 json_value 说明中明确 overwrite 替换整个文件。覆盖主 plan.json 应提交完整对象，保留顶层 automation_type 与 steps。仅传 steps 会丢失其他字段。子计划仍按执行线继承规则处理。

### 特定运行的日志与提取核对

核对指定运行时，read_run_events 和 read_run_log 使用 result.plan_path 与 result.output_dir，并核对实际返回目录。传目录时直接解析该目录。省略时从包内 output/ 下含 run.log 或 result.json 的候选目录按修改时间选最近一项，无候选则使用 output/。不能仅凭最近目录认定运行归属。

比较页面提取值和文件原文时，普通终端提示模型按用户指定顺序分次单独读取事件和文件，收到前一项回执再请求后一项。本次运行已有完整证据且对应内容未变时复用。只需单项证据时不追加另一项读取。此指引不改变运行时派发规则。

任务要求比较页面提取与文件时，按写入变量查本次 value extracted 事件的 fields.output_as 与 fields.value，和目标文件完整直读内容核对。变量来源不明、目标缺失或无法区分多次赋值时说明缺证，不用其他同值记录代替。

LangChain 工具仅对 ok 为 true 的 grep_project_text 新回执使用紧凑 JSON。保留字段顺序、正文空白、全部子匹配和原始回调对象。失败、其他工具和 CLI 输出格式不变。新回执以实际序列化字符串计算折叠阈值、归档字节数和哈希，已有归档和检查点不重写。仍超窗时按原规则拒发。

read_run_events 和失败分析按物理行解析事件，失败分析同样解析命令。JSON 语法错误、重复字段、非有限数值、孤立代理字符或解析嵌套过深时，以 raw 字段保留解码后的行文本，不从该行提取结构化错误、步骤或值。文件可读不保证每行都是有效事件。

read_latest_run_state 读取 state.json、analyze_latest_run_failure 读取 state.json 和 result.json 时拒绝重复字段、非有限数值和孤立代理字符，解析失败不回退到其他记录。run_plan 异常后已分配目录但状态缺失或损坏时保留原执行错误、运行编号和写入回执，latest_state 单独报告读取失败。
