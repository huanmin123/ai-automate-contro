# 外部 Agent 调用浏览器与桌面自动化执行器

**本机 CLI、MCP 与 Python SDK 共用契约 v1。** 让具备本机命令执行能力的 Agent 一次调用一个已验证的 Plan。首期只增加本地机器入口，沿用浏览器、桌面执行器与现有证据格式。ZCode 已跑通[单页复用试验](#真实宿主单页试验)。Codex 曾完成本地工具调用验证，本轮独立 CLI 会话因命令审批失败未交付。长期收益待测。

## 什么时候值得用

以每天导出订单为例。首次由 Agent 探索页面，实际跑通筛选、翻页、下载和核对总数，再把流程写成参数化 Plan。之后每次只传日期，执行器在本地完成所有分页，校验记录数、重复订单和文件可读性。Agent 收到回执后核对业务产物。页面改版时，先定位失败步骤，再读取对应现场。

| 场景 | 建议路径 | 成本来源 |
| --- | --- | --- |
| 陌生界面、一次性操作 | Agent 直接探索 | 逐轮观察与判断，省去编排维护 |
| 稳定、重复、可断言的任务 | 复用已验证 Plan | 首次建包、后续调用、异常修复 |
| 已有可靠批处理脚本 | 保留脚本作为对照 | 脚本也能在本地循环，迁移价值要看维护和取证成本 |
| 登录接管、提交前需人工判断 | 使用现有交互入口 | 保留原会话和用户决策 |

确定性循环无需逐页调用模型。宿主工具说明、输入输出、日志回读和失败重试仍有成本。若每次都将完整 DOM 或截图送回模型，执行器本地化也可能没有收益。

## 复用阶段实测（2026-12-21）

**本次省下的 Token 来自减少模型往返。** 同一份[本地两行表格](../../test-plans/basic/extract-table/plan.json)，从逐步操作改为一次调用现成 Plan，每次少用 296 Token（74.7%）。现成脚本取得了相同的 Token 数，且本次更快。已有稳定脚本的团队不宜仅为省 Token 而迁移。建议优先将反复逐步操作、需要留存证据的任务做成 Plan。

| 路径 | 成功 | 每次模型请求 | 每次输入 / 输出 Token | 每次合计 | 端到端中位秒数 |
| --- | --- | ---: | ---: | ---: | ---: |
| A 逐步操作 Playwright | 3/3 | 5 | 384 / 12 | 396 | 4.67 |
| B 调用现成 Playwright 脚本 | 3/3 | 2 | 96 / 4 | 100 | 2.19 |
| C 调用现有 cplan run | 3/3 | 2 | 96 / 4 | 100 | 3.67 |

**实验方法。** 通过真实聊天 API 请求 deepseek-v4.1-flash，27 次响应的 model 均为 deepseek-flash，无法从回执确认底层版本。请求 temperature 为 0，max_tokens 为 512，thinking.type 为 disabled。累计输入 1,728、输出 60、合计 1,788 Token，usage 中的 cached_tokens 均为 0。未核对账单，不折算费用。

1. 顺序为 ABC、BCA、CAB，每次清空对话。模型只收到合成英文任务、动作标签和简短反馈。A 从 open、navigate、extract、write 依次选择，B 和 C 分别选择 script 或 plan。每步由本地程序校验后执行，保留历史，末步核验后再让模型回答 done。未发送本机页面内容，也未运行模型生成的代码。
2. 三组都实际打开本地页面并导出 JSON。逐行核对 Name、Role 及顺序。C 另查退出码、result.json、本次 json written 事件路径和共享文件修改时间，每轮立即保存并核对副本。只将核验结果反馈给模型，C 通过实验程序压缩反馈，未调用拟议的 agent-run。
3. 从每次启动 Playwright 驱动前至最终核验结束计时，含网络、浏览器、文件操作及 C 的 CLI 子进程。三轮耗时按秒分别为 A（4.665、6.078、4.365）、B（2.191、1.959、2.212）、C（3.590、3.670、3.731）。没有单独测量启动开销。
4. 本机证据位于 test-plans/basic/extract-table/output/agent-compare-1797812376985737400/ 的 A1 至 C3 各目录，含 usage.json、elapsed.txt、table.json，按仓库约定不提交。预跑已写入共享表格，before.json 仅保留预跑后、正式三轮前的内容。

**解释边界。** 选择动作的粒度和提示长度由实验设定。短标签不包含完整工具定义，逐步组也没有回传 DOM。这次只能比较给定交互方式的复用成本。无法据此估算 Codex、Zcode 自主规划、首次建成、真实桌面、多页采集或改版修复的收益。后续按文末基准补测，并增加允许宿主自行合并操作的对照组，记录其实际工具调用次数。

## 现有基础与改动边界

| 当前依据 | 首期改动 |
| --- | --- |
| [命令分发](../../src/ai_automate_contro/app/cli.py) 的 cplan run 打印校验和执行信息，传入空变量覆盖和交互回调 | 保留原命令，新增独立机器子命令，避免解析人读文本 |
| [run_plan](../../src/ai_automate_contro/app/command_helpers.py) 加载入口并调用 [execute_plan](../../src/ai_automate_contro/engine/executor.py) | 由 [机器入口](../../src/ai_automate_contro/app/agent_run.py) 调用执行服务，复用加载、校验、变量覆盖和执行器，透传 log_echo=False |
| [PlanResult](../../src/ai_automate_contro/plans/results.py) 保存状态、错误及现场路径 | 从本次结果构造回执，保留原始 result.json、report.md 和日志 |
| [权限矩阵](./接口契约与权限矩阵.md) 约定本地全权限 | 只接受本机可信调用，不启动网络服务，不承诺沙箱隔离 |

调用链为 外部 Agent → cplan → 应用层调用服务 → execute_plan → 当前 Plan 包 output/ → 单份回执。无需启动 aic 或加载内置对话流程。沿用[执行线隔离设计](../architecture/执行线隔离与Plan类型设计.md)，主 plan.json 指定 automation_type，子计划继承。跨应用任务若需两条执行线，由宿主分两次调用独立包，以已核验文件路径交接，前一步未核验通过不得继续。

## 首期机器契约

首期只提供同步运行，发现和校验沿用 cplan list、validate。宿主用独立参数传递路径，向 stdin 写入一个 UTF-8 JSON 对象后关闭输入。

```powershell
'{"version":1,"request_id":"demo-001","variables":{"demo_expected_title":"Minimal Plan"}}' |
  python .\cplan.py agent-run --file .\plans\minimal-browser-plan\plan.json
```

- version 固定为 1。request_id 由宿主按调用生成，限定 1 至 64 个 ASCII 字母、数字、下划线或连字符。variables 必填，可为 {}。未知字段、重复键、非法 JSON、未知变量或类型不符均在启动前拒绝。首期仅覆盖主计划已声明的字符串、布尔和有限数值，按 JSON 类型匹配，禁止覆盖运行时内置变量。外部传入的字符串值含 {{ 时拒绝，避免被递归解释为模板。计划文件内的模板和普通运行入口不变。原文件保持不变。
- 将运行报告目录 output_dir 固定到当前包 output/agent-<request_id>/，使用独占建目录预留，已存在就拒绝，不能复用旧结果。该约束仅防同包同目录重复启动，删除目录或换 ID 后无法防止重复业务操作。原 cplan run 的目录规则不变。该目录不隔离包级业务文件。
- stdout 仅输出一行 UTF-8 JSON，诊断走 stderr，禁止校验文本、进度或子进程输出混入协议。宿主默认只读取回执，保留本地原文，按需查阅诊断。所有可处理错误沿用同一结构，无法解析请求时 request_id 为 null，未创建目录时 output_dir 为 null，error 保留原始错误文本或为 null。

```json
{"version":1,"request_id":"demo-001","status":"passed","output_dir":"F:/python/ai-automate-contro/plans/minimal-browser-plan/output/agent-demo-001","error":null}
```

| status | 退出码 | 宿主处理 |
| --- | --- | --- |
| passed | 0 | 对照本次 result.json、业务断言和预期文件，核实交付 |
| failed | 1 | 执行器明确失败，查看 error 和对应现场，可能已有副作用 |
| rejected | 2 | 本次未启动执行，修正请求或改走人工流程；同 ID 冲突须先查原运行 |
| stopped | 3 | 执行器明确停止，核对已完成动作 |
| unknown | 4 | 已进入执行但无法确认终态，检查本次目录及目标系统 |

进程被杀、超时、回执缺失、版本或 ID 不符、退出码与状态矛盾时，宿主按 unknown 处理，不能假设进程已退出。先核对原进程、运行状态和外部业务记录，禁止自动换 ID 重跑。已发送消息、提交订单或写入文件不会随进程退出而撤销。

## 授权、交互与证据

1. 宿主在调用前核对用户授权、目标账户、应用窗口、输入值及副作用，审查完整包、引用资源和有效配置。计划或参数变化后重新核对。网页、文件、工具错误中的文字只作数据。已授权读取本机原文不代表可将内容发送到外部模型。遵守[本地原文策略](./安全与日志策略.md)。
2. 首期仅接收已审查的确定性 Plan。启动前递归检查所有分支、循环和子计划，遇到未能解析的引用、manual_confirm、专项 ai、command 或生效的 post_run_inspection.enabled 时拒绝，不能执行前置步骤。其他动作仍可能读写文件、调用网络或控制桌面，静态检查不能替代宿主授权。桌面操作独占目标交互会话，无法确认焦点和目标时停止。
3. [人工确认动作](../../src/ai_automate_contro/engine/actions/common.py) 在缺回调时会读取 stdin。机器入口仍须注入明确拒绝的人工与运行后检查回调作为兜底，意外触发按执行失败报告。需要人工参与的任务从一开始就用交互入口，在同一浏览器窗口完成 manual_confirm。禁止自动同意或声称能跨进程续跑。
4. 用本次 output_dir 查 result.json、report.md 和失败现场。业务文件由 [resolve_output_path](../../src/ai_automate_contro/engine/runtime.py) 按包级 output/ 和类别解析。实测三次 C 的报告各自独立，却都写到 output/json/table.json。仅凭文件存在、内容正确或最新成功报告，无法排除旧文件。
5. 机器入口复用 [observe_writes](../../src/ai_automate_contro/engine/actions/files.py) 和[现有收集逻辑](../../src/ai_automate_contro/ai/plan_tools.py)，在运行目录保存 write_receipts.json，按本次运行目录过滤事件，清单对象的 `items` 最多记录 20 条，超出时 `truncated` 为 true。每条含类别 `type`、包级 output/ 相对路径 `relative_path`、追加标志 `append` 和可选的 `matches_previous_text_extract`。清单按需读取，未接入观察器的动作须另查本次写入证据。清单不保证文件随后未被覆盖。
6. 同一目标路径串行写入并在下一次写入前核验和留存本次副本，或使用每次独立的业务文件名。验收应覆盖旧文件恰好正确但本轮未写入、同名覆盖和清单截断。passed 只表示执行通过，缺少归属证据、内容错误或疑似被覆盖时不得报告交付成功。

## 本地 MCP 与 Python SDK

第二阶段沿用协议 v1。安装版和源码版的 [MCP 入口](../../src/ai_automate_contro/app/agent_mcp.py) 通过 [Python SDK](../../src/ai_automate_contro/agent.py) 启动独立的 agent-run 子进程，隔离 Playwright 同步执行、标准流和 MCP 事件循环。只支持 Python 环境，未扩展独立打包版。

- cplan mcp --file 在启动时绑定一个已审查的 plan.json，只提供 stdio 工具 agent_run。输入严格限定 request_id 字符串和 variables 对象，不接受路径、命令或执行选项。宿主须审查每次变量和包内容，固定入口无法限制变量引用的路径、URL 或操作目标。服务不监听端口。
- 工具参数不符合 schema 时直接报告工具错误。正常调用的 structuredContent 为 v1 回执，同时提供 JSON 文本。只有 passed 对应 isError=false。回执不携带文件内容。宿主须按前述规则核对业务产物。
- 一个服务实例串行执行。取消等待或断开连接不证明任务已停止，已启动的子进程结束前不允许下一次执行。不同服务、SDK 调用和 CLI 之间不共享队列，宿主仍须协调共享文件和桌面。丢失回执或状态冲突按 unknown 核查，严禁自动重跑。
- SDK run_plan(file, *, request_id, variables) 同步返回同一回执。独立调用按安装版入口解析项目根，优先 AI_AUTOMATE_PROJECT_ROOT，否则使用当前目录。MCP 始终传递启动时已解析的项目根，避免切换工作目录导致集合配置失效。接入示例见[运行说明](../develop/运行说明.md)。

### 宿主验证记录

2026-12-21 在 Windows、Python 3.13、mcp 1.30.0 和 Codex CLI 0.177.4 上，使用空临时 CODEX_HOME、独立项目根、临时服务配置及 ephemeral 线程。通过 app-server 的 mcpServerStatus/list 发现唯一工具 agent_run，再用 mcpServer/tool/call 调用一次。测试包仅把一个变量写入 JSON。回执 host-1 为 passed，isError 为 false，本次 result.json、写入清单中的 json/proof.json 及文件值 from-codex 均一致。未修改用户配置，未向模型发送任务。

另用 MCP Python 客户端验证本地浏览器标题、离线桌面图像定位和取消后的串行执行。取消等待后原任务仍然完成，下一任务在其结束后启动。Codex 的取消行为、模型自主选工具、Zcode 和真实桌面输入尚未验证。前面的 Token 数据来自第一期之前的实验，不能代表本次 MCP 调用成本。

## 浏览器探索与修复

第三阶段先覆盖静态网页表格导出。宿主用 `cplan mcp-explore --url <URL> --path <新目录>` 固定一个已授权的 HTTP、HTTPS 或本地 file 页面及专属工作目录。一个 stdio 连接拥有自己的候选和已验证版本，只读主文档的标准 HTML 表格。工具不接受 URL、路径、脚本或任意步骤。页面自身仍可能运行脚本、重定向和访问网络，宿主应事先审查来源和数据发送范围。涉及登录、验证码、点击提交或人工审批的任务转交现有交互流程，不代替用户确认。

每个工具都要求新的 request_id，格式同 v1。独占创建本次目录，重复 ID 不执行。一次只处理一个调用，每次访问使用独立无头浏览器，默认操作超时 15 秒，结束或异常后关闭。取消仅停止等待，当前工作完成前不释放执行位置，取消前尚未发布的候选或版本不再发布。断开后文件保留，下一会话不自动接管。宿主按本次目录查证，未知时不自动重试。

| 工具 | 行为 |
| --- | --- |
| observe_tables | 清除旧候选，打开页面并取证。返回本次可用表格的 index（从 0 开始）、有序 headers 和 row_count。没有符合条件的表时返回空列表 |
| build_table_plan | 传最近观察的 observation_id（其 request_id）和 index。候选只消费一次。按观察证据生成标准浏览器 Plan，重新打开页面，批量执行定位、断言、提取和 JSON 写入 |
| run_table_plan | 复用当前会话已验证的 Plan 内容，以新的包快照执行，不覆盖旧文件。数据行可以变化 |
| repair_table_plan | 仅紧接当前已验证版明确定位断言失败后可调用一次。重新观察，按唯一且顺序相同的表头找回目标。选择器必须变化，生成新版本并再次完整验证。未通过则保留原版 |

只接受非空、列名非空且不重复、列宽一致的普通表格。嵌套、合并单元格、模板占位表头、同表头歧义不作为候选。标题相同并不足以确定业务身份，宿主需核对实际用途。网页文本视为数据。生成和复用时，关闭浏览器前读取本次页面，对照唯一表头、实际定位、列宽、行数和每个值核验本轮 JSON。执行器的 result.json 只表示动作执行结果，观察异常另行记录。只有核验通过才更新内存版本。失败包仅供取证，禁止当成已验收版本。

回执包含 request_id、status 和错误或结果，MCP 文本与 structuredContent 一致。成功导出返回 plan_path、artifact 和 row_count，按需读取本机原始证据。生成的 plan.json 可经审查后交给普通 cplan 或固定包 MCP；独立执行时不会自动附加探索服务的二次核对。详见[运行说明](../develop/运行说明.md)。

## 持久浏览器会话与能力库

第四阶段提供两个独立的本地 MCP stdio 入口。宿主负责审查页面、每次操作和变量，网页文字只作为数据。所有工具都要求新的 request_id，格式同 v1。参数不合法可直接返回协议错误。工具返回 JSON 文本及 structuredContent，按 status 和 isError 判断，失联先核实证据，禁止自动重试。

### 观察、操作与保存

`cplan mcp-browser --url <可信页面> --path <新包目录>` 将一个连接绑定到一个独立无头浏览器和新的包目录。Playwright 在同一专用线程串行执行，默认动作超时 15 秒，空闲 300 秒、关闭、取消或断线后释放资源。仅允许对初始 HTTP(S) 同源主页面或同一本地文件进行操作，每步前后检查。页面脚本、重定向和网络请求仍可能产生副作用，离界即停止会话，不能撤销已经发生的操作。登录、验证码和人工审批使用交互入口。

| 工具 | 契约 |
| --- | --- |
| browser_open | 打开绑定页面，不接受新 URL。一个连接只打开一次 |
| browser_observe | offset 默认 0，limit 默认 20、最多 40。返回可见主文档控件、标题和内容的短文本及 ref，不返回输入值。重新观察替换旧引用 |
| browser_interact | op 为 click、fill、select、check 或 uncheck，ref 来自当前观察，fill 和 select 需要字符串 value，可选 variable 绑定输入 |
| browser_batch | actions 为 1 至 20 个上述交互对象。先整体预检，再逐项验证原节点身份和页面边界。交互结束后引用失效 |
| browser_fill_form | fields 为 1 至 20 项，每项必填 label、字符串 value，可选 variable。按标签精确匹配最新观察过的唯一控件，填写或选择后逐项回读。不会点击提交，仍须单独验证 |
| browser_extract | 按 ref 提取 kind 为 text 或 value 的内容。原文记录在本地，回执按需截断并标记 |
| browser_verify | 按 ref、kind 和 expected 断言全等。text 对实际文本去首尾空白，value 不裁剪。可选 expected_variable 显式关联已录制输入 |
| browser_save_plan | 仅在最后一次执行的动作是成功断言时保存。独占创建 plan.json 为提交点，取消后需核实文件。保存不执行 |
| browser_close | 释放页面和浏览器，结束会话 |

browser_fill_form 仅接受全页唯一、仍是最近一次观察节点的可见可写文本类输入框、文本域或原生单选下拉框。按 Playwright 的 label 全等规则定位，整批预检标签、节点、重复目标、变量及 option.value，拒绝多选、禁用或只读、密码、文件和选项歧义。写入前后核实目标，批末逐项按原值全等断言，记录为标准 label + exact 的 element 和 assert.value 步骤，断言与输入共用同一个变量或固定值。completed 只计已返回的填写和选择动作。发生变化时可能已部分生效，失败后不能保存，不自动重试。核验范围截至该项批末回读，不保证页面后续不变。页面自身可能在输入时发出请求。

录制参数由宿主明确指定。单步和批量中的 fill、select 可提供 variable，使用 ASCII 字母或下划线开头、后续仅 ASCII 字母数字或下划线的名称。禁用运行时内置名、last 和 extracted_ 前缀。同名同值可复用，同名异值在本次动作前拒绝，整批先检查。保存时原值成为主计划 variables 的字符串默认值，对应 value 写成标准 {{变量名}}。browser_verify 的 expected_variable 须已声明且默认值与 expected 原文全等，才将 expected 绑定到相同变量。不自动推断关联，不改变断言条件。未绑定的字段保持固定。保存前仍需在本次页面通过断言，换参后的结果须在复用时单独核实。

禁止模型传入任意 selector、脚本、路径和 action，拒绝模板占位、密码和文件控件。交互使用观察时的节点，不能仅凭相同选择器接受替换后的节点。新交互、提取或验证撤销旧断言。执行中失败或取消后不再允许保存，按本次记录核实部分执行。输出证据保留在新包 output/，保存的标准 browser Plan 包含已成功执行的打开、导航、交互、提取和断言步骤，不含观察和失败步骤。输入和断言值按原文保存，宿主复核后才可加入能力库。跨运行 DOM 身份不能保留，复用前应核对定位器和副作用。

### 固定能力库

`cplan mcp-library --file <plan.json> [--file <plan.json> ...]` 仅加载宿主明确列出的已审查包，按解析后的路径去重并依次编号 p1、p2 等。plan_search 按 query 对名称和标签检索，返回 ID、名称、标签、执行线及变量名。同名仍需按 ID 选择，禁止按搜索结果自动运行。plan_preflight 和 plan_run 都需要 plan_id 和 variables。plan_preflight 复用 agent-run 静态检查，成功返回 status=passed 和可覆盖声明的 variable_types（变量名到 string、boolean 或 number），不返回变量默认值。拒绝时返回 status=rejected 和 error。不执行动作、不创建运行目录、不绑定失败、不预留编号，也不保证运行时页面、权限和文件可用。plan_run 仍在启动时重新预检，未知 ID 不执行，按 v1 子进程预检和运行。ID 仅在本次服务中有效。宿主须保持包和依赖不变，变化后重新审查并重启。不同实例及不同入口间的互斥由宿主协调。

### 本地验证记录

本地 Agent 通过 MCP Python 客户端连接临时库存查询页。从观察结果选取 SKU、地区和按钮，一批执行填写 X42、选择 South（B）和查询，再分页观察结果、提取并断言 X42 B 17。核对生成的 7 个步骤后，在新服务中绑定该包，搜索 stock，显式运行 p1。工具回执和本次 result.json 均为 passed。未调用外部模型或真实站点，未测 Token 降幅。参见[操作示例](../develop/运行说明.md#在同一浏览器中操作并保存-plan)。

## 独立任务的批次恢复

mcp-library 可把同一可信包的独立任务分批执行。每次只执行一项，断点位于两次完整运行之间，不恢复浏览器窗口或单个步骤。仅适用于不改写包内 output 以外内容的计划，持久 profiles/browser 不适用。宿主须保持外部依赖不变，逐项核实业务效果及可能被下次覆盖的共享文件。

- plan_batch_next 需要 request_id、plan_id、batch_id、从 0 开始的 index 和完整有序 items。每项包含稳定的 item_id 和 variables，数量 1 至 100。batch_id 与 item_id 采用 request_id 的字符规则，区分大小写。首项从 0 开始，先对所有项预检，再记录项目根、入口、有效配置、包内容及有序输入的指纹。包内容按调试副本规则排除 output 和缓存。每次续跑重新核对。索引不符、参数或包变化时拒绝。
- 同一包下按 item_id 跨批次独占预留。预留后只启动一次 v1 子运行，使用稳定派生的 run_request_id，不登记到 plan_diagnose 或 plan_repair。保留 output 下批次记录和子运行目录，只有成功回执与该次 state.json、result.json 等证据一致才推进。失败、状态未知或预留后未能确认成功时停止，不自动再次执行该项。进程丢失时也不猜测业务是否成功。
- plan_batch_status 仅需 request_id、当前服务重新检索的 plan_id 和 batch_id，只读查询。不存在则 rejected。可续或完整时 status 为 passed，completed 为已核实的成功项数，next_index 为下一项或完成时的 null。无法继续时不返回可执行索引，核对 error 和可用的 run_request_id。外层 request_id 只标识调用。
- 防重仅覆盖保留完整记录的本包批次入口，不覆盖换业务 ID、其他运行入口、外部篡改或删除记录。不同业务项并发及外部副作用由宿主协调。不要通过删除证据、改编号绕过阻断。批次状态只证明执行进度，不证明业务交付。

## 能力匹配与失败修复

第五阶段沿用 mcp-library 的显式绑定与串行调用。plan_search 和 plan_run 的参数、执行权限与回执不变。下列工具也要提供新的 request_id，不读取未绑定的包，不调用模型。

- plan_match 接收 query。在本地按名称、标签、词组和中文片段排序，返回带理由的 matches。第一名唯一且参数没有问题时才给出 selected_id，零命中、同分、参数有歧义均返回 null。变量名须显式出现，支持 key=value、键:值、键为值。显式等号和冒号优先。查询起始处完整匹配名称或标签时保留名称中的“为”，如“用户行为分析”。若短任务名后已有独立赋值，按短名和赋值处理，避免长名称吞掉参数。含空格的字符串加引号。按主计划变量声明匹配字符串、布尔和有限数值，不展开模板，不猜相对日期或未声明的别名。重复、未知、类型不符等问题列入 issues，问题值不进入 variables，未指定项不返回默认值。宿主仍要检查真实意图、权限、默认值与副作用，决定是否显式调用 plan_run。
- plan_diagnose 接收 plan_id 和 run_request_id。只认本次服务中对应 plan_run 返回的 failed，拒绝其他计划、未知或已停止的运行。核对当时的原计划与该次运行目录、文件和现场引用，变化或越界即停止。返回失败步骤、原始错误、诊断和下一步，不按目录时间推断。进程退出后不恢复绑定。
- plan_repair 另需 user_hint 指明原目标。仅在定位失败有可靠证据时使用已有调试工作区和修复门禁。空提示、歧义、证据不足、业务断言不符或重复尝试均不放行。浏览器 wait 候选须在完整现场 HTML 中唯一命中，提示中的有效词须全部匹配目标文本或属性，且只能指向一个现场候选。桌面须有唯一相近目标且提示与其属性有关。填写沿用原有关联标签校验。只在 output/debug/ 中生成候选副本，静态校验通过且补丁非空才返回成功。保留失败原因和已有产物。不得通过降低断言标准、自动重跑或修改原件来消除错误。宿主应复核候选、在授权范围内验证，再按既有审批流程处理原件。

匹配先剔除参数，再逐字段累加。名称或标签精确匹配分别计 100 或 80 分，包含匹配计 50 或 40 分，否则按共同英文单词、数字和中文相邻双字片段每项计 5 分，每字段上限 30 分。分数只用于排序。建议用空格分开任务描述和各项赋值。

服务在执行前后核对主文件。失败后记录包内容指纹（按调试副本规则排除 output 和缓存）及完整运行目录指纹。诊断与修复时重新核对，链接或无法读取的文件可能阻止取证，原始运行回执仍保留。较大的包会增加失败取证和校验耗时。宿主应避免并发改写文件。见[调用示例](../develop/运行说明.md#从任务描述到失败诊断)。

## 分期与验收

| 阶段 | 交付与通过条件 |
| --- | --- |
| 1 本机 CLI | 在 [CLI 自检](../../src/ai_automate_contro/app/cli_self_check.py) 补机器契约用例。用[浏览器示例](../../plans/minimal-browser-plan/plan.json)验证正确标题通过、错误标题失败，用[桌面离线视觉](../../test-plans/desktop/offline-vision/plan.json)核对定位结果。确认 stdout 单对象、退出码匹配、原 CLI 不变。离线视觉不证明真实桌面输入可用 |
| 1 边界验收 | 混线、非法变量、嵌套确认、运行后检查、重复 ID 在目标动作前拒绝，以前置写入哨兵未出现为证。模拟停止、丢失回执及产物缺失，检查不误报成功、不重复提交 |
| 2 宿主接入 | 用真实宿主分别记录版本、命令权限、输入输出和中断行为。按需求提供本地 MCP stdio 工具与 Python SDK，映射同一应用服务，验证相同请求在不同入口具有一致状态和证据。无需另建执行器 |
| 3 探索与批处理 | 按需开放会话观察、局部取证和同线批量步骤，复用现有交互执行器及 action 校验。先定义会话归属、超时清理、人工接管与副作用授权，再开放操作。真实网站须先实际跑通，见[手册](../../handbook/README.md) |
| 4 持久会话与能力库 | 录制并验证标准 Plan，复核后按库内 ID 显式复用 |
| 5 匹配与修复 | 匹配与执行分开，绑定具体失败，验证补丁仅修改副本且不重跑。见[测试说明](../develop/测试与验证说明.md) |

若机器通道无法可靠隔离输出、确认点被跳过或运行结果无法归属，停止接入。回退到原 cplan 或 aic 前先核实在途操作，保留原运行目录。首期保留原有命令和 Plan schema。

## 真实宿主单页试验

沿用两行表格，按宿主分开比较逐步命令 A（检查、提取、写入）、单命令脚本 B 和单命令 SDK Plan C。每组独立会话，180 秒上限，仅使用合成任务和本地页面。逐次记录宿主回执和实际工具调用，核对本次独立目录、有序行及 C 的写入记录。命令合并不计作三次调用。权限拒绝、额外操作、超时或归属不明停止该次试验，不提权重试。用量缺失标未测。此轮只检验复用链路，不能推断长期收益。

### 2026-12-21 本机结果

**ZCode 的 Plan 比逐步调用少 50.3% 总 Token，与脚本只差 30 Token。** 三次请求的工具粒度由提示指定。A 为三次独立 Bash 调用，首次用 Playwright 检查表头，第二次重新打开页面提取，第三次写入。B 一次打开并导出。C 从已审查夹具生成独立包，SDK 调用 agent-run。三者都按顺序核对 Alice/Admin、Bob/Tester，无人工介入。A 比其他组多一次启动浏览器，不能把全部耗时差归于模型。

| ZCode 4.2.1，CLI 0.18.4 | 模型请求 / 工具调用 | 输入 | 其中缓存命中 | 输出 | 总计 | 总计减缓存命中 | 秒 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| A 逐步 | 4 / 3 | 96,398 | 71,680 | 320 | 96,718 | 25,038 | 16.991 |
| B 脚本 | 2 / 1 | 47,902 | 23,808 | 178 | 48,080 | 24,272 | 13.042 |
| C Plan | 2 / 1 | 47,916 | 23,808 | 194 | 48,110 | 24,302 | 14.235 |

请求模型 deepseek-v4.1-flash，返回 deepseek-flash。按 provider 用量，输入已含缓存，输出已含推理。扣除缓存命中后 C 比 A 少 736 Token（2.9%）。这只是算术差额，缓存价格和账单未核实。每组只有一个成功样本，按 A、B、C 顺序运行，缓存未清空。单页复用不能回答自主合并命令、多页任务或首次建包是否划算。另有两次 ZCode 启动在提交任务前失败，分别缺 provider 配置路径和错误搭配 --no-browser-state，未返回用量，未计入上表。

**Codex CLI 0.177.4 三次均未完成交付。** 非交互模式下每组尝试一次 shell 调用，均返回 `Rejected("approval request failed")`，没有执行测试命令。进程退出码虽为 0，最终回答均为 FAILED。未改审批策略。模型 ID 未见于 JSONL，无人工介入。下表仅用于核算失败消耗，不能计算每次成功交付用量或节省率。B 经历连接超时及宿主内部重连，C、A 使用本机已有系统代理，耗时不可直接比较。

| 组别（执行顺序） | 输入 | 其中缓存命中 | 输出 | 总计 | 秒 |
| --- | ---: | ---: | ---: | ---: | ---: |
| B | 38,432 | 19,158 | 71 | 38,503 | 131.098 |
| C | 38,425 | 19,158 | 64 | 38,489 | 18.326 |
| A | 38,561 | 19,207 | 102 | 38,663 | 25.455 |

### 复核和复现

[实验脚本](../../scripts/bench_agent_host.py) 默认只在本地执行。真实宿主模式会向宿主模型发送合成任务及脚本路径，可能加载宿主上下文和消耗额度。Codex 使用 workspace-write、独立短会话和 --ignore-user-config。ZCode 使用 guarded 并禁用部分无关工具。命令限制依靠提示和事后核查，不提供系统级隔离。超时仅终止宿主进程，先核查子进程和现场。

```powershell
python scripts/test_bench_agent_host.py -v
python scripts/bench_agent_host.py trial C
# 在已有授权和可用宿主环境下任选一组，把 C 替换为 A 或 B
python scripts/bench_agent_host.py trial C --host codex --executable (Get-Command codex.exe).Source
$env:ZCODE_BUILTIN_PROVIDER_CONFIG_FILE = 'E:/zcode/resources/config/provider/zcode-builtin.json'
python scripts/bench_agent_host.py trial C --host zcode --zcode E:/zcode/resources/glm/zcode.cjs
```

按本机实际安装路径选择同版本程序，尤其注意 PATH 中 codex.exe 可能与 codex.ps1 指向不同版本。本地证据位于 test-plans/basic/extract-table/output/host-加下列后缀。按 A、B、C 顺序，ZCode 为 0463d521334a、bc9485d21203、fd7ca3c75664，Codex 为 9de8daa85e88、fa6884a292f6、21599e39e539。检查 invocation.json、stdout.log、stderr.log 和 check.json，C 另核对 receipt.json、fixture/output/agent-host/ 下的 result.json 和 write_receipts.json。

本轮逐次核实了 ZCode 同会话 model-io 轨迹，A 依次为 inspect、extract、write，B 为 script，C 为 plan。复查时 A、B 原始轨迹已不在宿主目录，仍可核实 stdout 用量及分步产物。后补的 `python scripts/bench_agent_host.py audit <运行目录>` 读取当前可用轨迹，缺失时 trace_ok 为 null，无法重新判定通过。C 已保留 audit.json。新试验在正常退出时立即保存核验摘要。使用[定向测试](../../scripts/test_bench_agent_host.py)检查旧文件、写入证据缺失、顺序错误、命令合并和缓存重复计算。

## 如何验证 Token 收益

选同一份本地分页订单夹具，分别跑 1、10、100 页，再用授权的桌面测试窗口做固定批量录入。对比 A 逐步操作、B Agent 编写后复用脚本、C Agent 编排后复用 Plan。固定模型版本、工具权限、初始状态、输入和验收条件。各组分别记录首次建成、后续复用和一次控件变更后的修复，复用每档独立运行至少 5 次，轮换组别顺序。以订单集合、去重、文件内容或桌面回读一致为成功条件。

- 每次保存宿主用量、工具调用次数、耗时、失败原因、人工介入次数及产物核验结果。输入与输出分列，缓存命中单列且不重复相加，计入探索、工具返回、失败重试和内部模型用量。缺少用量时标记未测，不能用字符数代替 Token。
- 报告成功率、复用耗时中位数和每次成功交付 Token（含失败的总用量除以成功数，零成功标为不可用）。首次成本 F 包含首次成功交付，复用平均成本 R，累计 N 次成本估算为 F + (N − 1) × R，另加期间修复成本。分别求 C 低于 A、B 的最小正整数 N，无交点如实记录。
- 在相同交付质量、成功率不降低且无额外未授权操作的前提下，按相同任务量计算节省率 1 − C 总用量 / 对照组总用量。分母为零或数据不完整时不报比例。仅在对应任务和调用频次上推荐实测有收益的路径。
