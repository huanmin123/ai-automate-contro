# 外部 Agent 开发交接

这是一份工作区快照和接手指南。现行行为以[外部 Agent 自动化执行设计](../functions/外部Agent自动化执行设计.md)、[核心功能设计](../functions/核心功能设计.md)和对应实现为准。末尾记录接手后的进展和仍需验证的方向（原[「上轮讨论尚未定案的方向」](#接手后的进展与仍需验证)已处理）。

## 先确认你拿到的是完整工作区

交接时的 Windows 工作目录为 `F:\python\ai-automate-contro`。本文最初写于分支 `feature/20260625`、HEAD 为 `4a709fe`，当时 `git status --short` 有 83 条记录；接手后已在 `master` 分批提交原有改动。**仅检出最初交接提交或只拿当时 git diff 会缺代码。** 优先在原工作区接手，当前基线看最新提交。换机器前由交接双方确认已授权移交的源码、测试和文档齐全。

在仓库根目录用 PowerShell 核对，以下命令只读。

```powershell
git branch --show-current
git rev-parse --short HEAD
git status --short --untracked-files=all
git diff --stat
git diff --cached --stat
@(
  'src/ai_automate_contro/app/agent_batch.py'
  'src/ai_automate_contro/plans/browser_guards.py'
  'src/ai_automate_contro/support/evidence_json.py'
  'scripts/test_agent_batch.py'
  'scripts/test_browser_guards.py'
) | ForEach-Object { if (-not (Test-Path -LiteralPath $_)) { Write-Warning "缺少 $_" } }
```

这五个文件在交接时曾未跟踪，现已提交；换机器或回退到旧提交时先核对是否齐全。还要对照完整状态清单。缺文件时先核对交接来源，避免把缺失的工作区误判为功能未开发。保留原有改动、暂存区和本地运行证据。不要执行 reset、clean、批量还原、自动提交或换分支。不要把密钥、登录态、用户数据、`.keygen/`、`profiles/`、`output/` 发给下一位 AI。复现测试可用临时包，继续真实批次须留在保有原始证据的环境中。

## 用户真正关心什么

用户原话是「我们项目把内部复杂的都处理了，ai 写 plan 只需要写非常简单的过程就行」和「先完善功能和修复问题，指标都是次要的，先不做」。目标是让 Codex、Zcode 等宿主少猜页面、少写重复步骤、少误操作。暂停 Token 对比、成本评测和付费模型实验。本次交接没有授权使用历史凭据、操作真实账户、部署或推送。

先读根目录 [AGENTS.md](../../AGENTS.md)，再按需读[运行说明](运行说明.md)、[测试与验证说明](测试与验证说明.md)和 [Plan 教程入口](../../handbook/README.md)。开发前按适用的审查和验证规则取证。改公开行为先核对设计，保持 action、静态校验、运行时、手册与测试一致。浏览器和桌面执行线隔离。无需把整个 docs 目录送进模型上下文。

## 现有能力与代码入口

源码路径均相对于 [src/ai_automate_contro](../../src/ai_automate_contro/)。`main.py` / `aic` 是 AI 终端，`cplan.py` / `cplan` 可在无模型环境下校验、执行 Plan 或启动本地 MCP 服务。

| 场景 | 已有入口 | 接手时要保留的行为 |
| --- | --- | --- |
| 首次探索网页并录制 | `app/agent_browser.py`、`app/browser_targets.py` 的 `Targets.observe/resolve/resolve_field` | 在同一浏览器里观察、操作、提取、验证、保存。引用对应观察到的节点，节点被替换后即使选择器相同也不能直接操作。保存前需要有效断言。 |
| 简化表单 | `browser_fill_form`、`browser_verify`，见[录制示例](运行说明.md#在同一浏览器中操作并保存-plan) | 已有按唯一标签整批预检、填写、原生单选下拉和显式变量绑定。预检通过不保证后续操作可回滚。换参数后仍需验证业务结果。 |
| 分页表格 | `plans/paged_table.py`、`engine/actions/paged_table.py` | 先读 `scripts/test_paged_table.py` 和 `scripts/test_paged_orders.py` 看已有场景，再判断缺口。 |
| 已审查 Plan 复用 | `app/agent_library.py`、`agent_match.py`、`agent_preflight.py`、`agent_run.py`、`agent.py` | 宿主显式绑定包。搜索、匹配、预检均不执行。确认意图和副作用后才调用执行工具。服务重启后重新查 plan_id。 |
| 失败诊断和修复 | `app/agent_repair.py`、`debug/` | 诊断有服务绑定限制。修复只生成候选副本和补丁，不自动修改原件、重跑或降低业务断言。 |
| 已有等待和断言 | `engine/actions/browser_waits.py`、`browser_assertions.py` | 已有选择器、文本、数量等待与断言。区分录制期目标引用、保存后的 Plan 定位和运行后的业务确认。 |

## 最近一轮已完成并复审通过

### 独立任务的断点恢复和防重

入口为 `cplan mcp-library` 与 `app/agent_batch.py`。见[调用示例](运行说明.md#中断后继续执行独立任务)及[恢复契约](../functions/外部Agent自动化执行设计.md#独立任务的批次恢复)。

- `plan_batch_next` 每次执行一项，首次从 0 开始。每次传同一份完整有序清单，1 至 100 项。外层 request_id 是调用编号，batch_id 标识批次，item_id 是包内跨批次防重的稳定业务编号，run_request_id 是子运行编号。更换业务编号或改走普通 plan_run 会脱离原防重范围。
- 重启后先用 `plan_batch_status` 查询。只有 passed 且 next_index 为整数时才有可继续项。passed 且 next_index 为 null 表示运行全部通过。其他状态查 error、子运行及业务现场，禁止自动重试、删标记或换编号绕过。中断时如点击已发生但回执丢失，系统无法证明业务是否成功。
- `output/batches/` 保存清单、预留和完成记录。对照 `output/agent-<run_request_id>/` 的 state.json、result.json 与回执。子运行不登记到普通 plan_diagnose / plan_repair。已核实运行成功仍需单独确认业务交付，并及时保存可能被下一项覆盖的共享产物。
- 断点在两次独立运行之间，不恢复窗口或步骤。仅用于不会改写包内 output 以外内容的任务。持久 profile 不适用。执行期间保持包、配置和外部依赖不变。指纹核对无法隔离并发外部编辑。

### 下载保护与登录失效

- [event.download](../../handbook/actions/browser/utility/event.md) 在 `engine/actions/browser_events.py` 执行。默认 min_bytes 为 1，确实允许空文件时填 0。可指定 expected_sha256。先暂存再校验，替换前失败保留旧文件，替换后发布失败不回滚。非空登录页也可能通过大小检查。
- [detect_challenge](../../handbook/actions/browser/data/detect_challenge.md) 在 `engine/actions/browser_challenge.py` 执行。Plan 须明确写规则。默认 report，on_match 设为 fail 时先发布和记录，再抛出步骤异常。放在页面稳定后、关键操作前、重试块外。外层捕获异常仍可改变流程。不会自动登录。人工确认沿用交互式浏览器流程，agent-run 预检仍限制人工确认。
- 两者共用 `plans/browser_guards.py` 与 `plans/validation_optional_fields.py`。注意曾修过的回归，文本与 URL 比较保留 str 转换，索引保留 int 转换。未指定索引时任一匹配元素可见即可命中。

## 最近验证记录

上一轮在本机使用 Python、MCP 与本地 Chromium，以下三组分别通过 6、3、6 项，两个示例通过静态校验。覆盖重启、双服务竞争、重复请求、输入变化、证据缺失或损坏、下载旧件保护、登录规则和命中后停止。没有跑全量、真实站点、付费模型或桌面端验证。这里只记录上轮结果，换环境或改代码后按影响范围重新验证。

```powershell
python scripts/test_agent_batch.py -v
python scripts/test_agent_library.py -v
python scripts/test_browser_guards.py -v
python cplan.py validate --file test-plans/basic/detect-challenge/plan.json
python cplan.py validate --file test-plans/basic/browser-parameter-coverage/plan.json
```

接手后各批改动的验证命令、结果和已知限制见[测试与验证说明](测试与验证说明.md)的回归记录。

## 接手后的进展与仍需验证

原「上轮讨论尚未定案的方向」已在后续提交落地：

1. **定位**。手册写明元素操作未写 `index` 且多命中时按 strict 规则报错、不会默认取第一个，`nth-child`/`nth-of-type` 计入隐藏兄弟；`scripts/test_browser_location.py` 锁定回放期多命中 strict、`index`、节点替换后操作新节点（现状）、隐藏元素超时、`nth-of-type` 位移和 `if` 条件的 `selector_visible` 只看首个匹配；`scripts/test_agent_browser.py` 补充同名按钮、观察后目标被隐藏或结构位移的录制用例。回放期仍不做节点身份校验，这是已接受的现状。
2. **等待**。`wait` 的 `text` / `count` 新增 `different_from` 基线排除，`mode` 增加静态枚举校验；`wait`、`assert` 手册写明残留提示的绑定输入写法和基线排除。残留提示仍可能让泛化 `contains` 断言误通过，这是已知限制。
3. **结果确认与失败排错**。失败现场保存 `failure-variables/` 变量快照并写入 `result.json`/`report.md`；`analyze_latest_run_failure` 返回 `failure_variables` 路径和 `variable_snapshots`（含 `path`、`step`、`action`、`step_name`、`variables`，最多前 5 个，匹配失败步骤优先），失败修复绑定校验引用属于本次运行目录。大结果折叠时 `variable_snapshots` 随日志尾部、事件尾部和报告正文一起省略，原文可由 `read_compression_archive` 回读。

仍需验证或后续处理：真实站点上的异步刷新、桌面执行线、运行期间失败快照写入中断时的原子写入。其余讨论包括表单扩展、弹窗与遮罩、登录态与人工接管、桌面语义操作、业务组件复用；部分能力已经存在，需要先核对覆盖范围。桌面另读 [Windows 桌面能力清单](Windows桌面能力清单.md)。

## 可直接发给接手 AI 的第一条消息

> 请读 AGENTS.md 和 docs/develop/外部Agent开发交接.md。先只读核对工作区，尤其确认文件是否齐全。沿着现有 MCP 浏览器录制、Plan 回放、业务断言三条路径，找一个最影响可靠性且可本地复现的问题。给出文件、函数、已有测试、复现办法、预期与实际差异。说明哪些能力已存在、哪些仍未验证。如果没有证据就写待验证。先不要改代码、跑全量、做成本对比、调用付费模型或使用真实账号。等我确认具体范围后再按项目规则推进。
