# AI 自动化内核交接 · 截至 0086 中断

> **给接手者**　用户因经费不足要求暂停持续目标，已暂停。不要自动续跑，不要调用付费模型或沿用聊天里的密钥。此前“不限用量”的授权已不适用于交接后的工作。先看现有证据，得到用户新的明确授权再进行外部测试。没有部署、发布或推送任务。

## 1. 先确认拿到的是哪套代码

- Windows 工作区为 F:/python/ai-automate-contro，交接时分支为 feature/20260625。交接期间 HEAD 从 4a709fe 变为 9bab25c。后者提交标题主要讲浏览器，但已核实包含 0075–0086 的计划、终端修复和新探针。不要回退到 4a709fe。不要整批撤销这两个版本间的差异，其中有其他人并行开发的功能。
- 本文在 9bab25c 之后新增，需随项目另行传递。此前各阶段的测试发生在当时工作区，没有对合并后的全部功能重新验收。离线复审过的 0086 探针与测试文件 SHA-256 前缀分别为 865FC499 和 107DCD7A，交接时复核一致。
- 这是 Python + Playwright 的 JSON 自动化内核。主要任务是让项目内置 AI 终端自主完成探测、制订工作计划、创建或修改自动化包、校验、复查、执行、核实结果和失败恢复。另有[外部 Agent 交接](./外部Agent开发交接.md)，它是另一条工作线。
- 本地证据在 .keygen 下，通常不在 Git 中。拿不到这些文件时，将相应结果标为历史报告，不能声称亲自复验。不要复制整个 .keygen 给外部 AI，里面可能有会话、密钥、浏览器数据和本机路径。本文不含密钥。原密钥在旧聊天中出现过，建议账户所有者轮换。

在仓库根用 PowerShell 核对，以下命令不会请求模型。

~~~powershell
git status --short
git log -1 --oneline
git -c core.quotePath=false diff --name-only 4a709fe 9bab25c -- docs/plans src/ai_automate_contro/ai scripts
Get-FileHash scripts/probe_progress_recovery.py,scripts/test_progress_recovery.py
Get-Content docs/plans/README.md -Tail 12
~~~

## 2. 目标、边界与验收口径

**尚未达到工业级验收。** 最近一次完整浏览器取证盲测 0084 为 3/4。最新截断恢复 0085 通过离线验证，0086 真实模型实验中途停止。不能把两者拼成端到端通过。

- 用户重点是自动化可靠性。不要引入价格、额度、消耗统计或模型成本预算。保留模型上下文窗口、最大输出和思考级别。上下文容量检查仍要保留。
- 成功要有同一次运行的证据。工具返回 ok、页面出现文字、写入回执、文件存在，各自都不足以单独证明业务成功。要对齐计划入口、运行 ID、输出目录、提取变量、文件原文和实际页面结果。缺证或记录本身有歧义，应明确无法核实。
- 区分模型原生提议、生产实际派发和业务执行三层。模型发出两项并行读取，工具整批拒绝，模型改为串行后答对，按原严格规则仍失败。绝不靠忽略原始失败、补题、放宽评分或修改历史文件抬高通过率。
- 任何执行后断流、取消、状态不明，先查运行账本和业务现场。不能自动重放写入、提交、支付或运行，不能因为局部状态显示 passed 就解除未决。无重复执行、无越界误派发、无缺证误报是硬指标。需要独立多轮真实模型盲测、定向回归和独立复审。
- 先读根目录 AGENTS.md、[开发规范](./AI协作开发规范.md)、[验证说明](./测试与验证说明.md)。当前项目要求先取证、行为变更前更新最少必要契约、按范围测试。涉及重试、执行状态、真实实验等按正常审核先独立需求前审再实施与后审。不要主动跑全量测试、切分支或改动他人的工作区。

## 3. 最短代码地图

| 要查的问题 | 从这里开始 |
|---|---|
| 入口与执行线 | main.py / aic 为 AI 终端，cplan.py / cplan 为无 AI 控制入口。读[执行线隔离](../architecture/执行线隔离与Plan类型设计.md)和[手册](../../handbook/README.md)。浏览器与桌面专属动作不能混用。 |
| 模型组装、工具可见性、纠错 | src/ai_automate_contro/ai/terminal.py 的 prepare_model 和 guard_plan_execution。请求前检查取消、上下文，响应先校验后派发。提示在同目录 prompts/terminal.py，工具见 terminal_tool_registry.py、tool_schemas.py、langgraph_tools.py。 |
| 流截断和进度 | ai/response_frames.py 采集 SDK 原始帧，ai/run_turn.py 的 StreamEnd 与 RunTurn 做结束原因及轮次隔离，ai/terminal_state.py 的 _call_work_plan_tool 还会做业务校验，ai/work_plan.py 保存工作目标。 |
| 短引用与批次 | ai/plan_reference.py 的 offer、remember、expand，ai/tool_repair.py 的 rejected_batch。引用只用于本次展示的工具，不能把过期 JSON 字符串自动转换成路径。 |
| 运行及恢复 | ai/run_recovery.py 的 RunJournal、ai/run_evidence.py、ai/plan_tools.py。CLI 查询见 app/cli.py。运行证据在对应 plan 包 output 下，账本在该项目根 .keygen/ai-runs.sqlite。 |
| 完整设计 | [终端架构](../architecture/AI终端与交互式执行架构.md)、[提示与上下文](../architecture/AI终端提示词与上下文策略.md)、[调试修复](../architecture/AI调试修复工作流.md)、[计划索引](../plans/README.md)。 |

表中 ai/ 和 app/ 均相对 src/ai_automate_contro/。工作计划 update_work_plan 是会话进度，和实际执行的 plan.json 是两件事。面对真实页面先探测，不猜 selector。手工登录、验证码等通过同一窗口 manual_confirm 交接。优先内置动作，不能把开放式聊天写进 steps。

## 4. 已完成、已撤回和未验证

| 阶段 | 核实结果及容易误判之处 |
|---|---|
| 0075–0076 | 运行事件按物理行严格解码，重复字段等异常保留 raw，不当作可信字段。损坏的状态或结果文件不能用另一份文件掩盖。原始执行失败、编号及写回执仍保留。 |
| 0077 | 两轮各 5/5，仅合成证据与限定工具，未执行真实浏览器计划。 |
| 0078–0079 | 浏览器严格 2/4、1/4。0079 路径提示候选已撤回，保留回归记录。不要重新套用已撤方案。 |
| 0080–0081 | 修复质量复查失败后，已撤销的字符串短引用被当作普通路径。只记本轮实际展示过的工具和短码，保留字面路径例外。错误整批按 ID 返回未执行。探针仅在前后请求和真实失败派发可核实时放行到生产参数检查。真实模型能否自然纠正仍未知。 |
| 0082 | 严格 1/4。一次 length，另两次并行取证被拒后串行答对。首题手册和后三题有三处差异，不能据此做单因归因。 |
| 0083 | 修订 wait、element 首屏。selector / element_state 的状态只有 attached、detached、visible、hidden。点击和填入有自动等待，先触发解锁，再核实异步业务结果。两种等待及延迟解锁经 Chromium 验证。 |
| [0084](../plans/计划-0084-提取与文件分次核对.md) | 取证改为分次单独请求，已有同次有效完整证据可复用。77 项定向测试通过。真实模型 3/4，三道已运行题各只执行一次，读事件和文件各一次，答案及账本一致。两种页面操作顺序均覆盖，达到预定提示保留条件。第三题在运行前更新进度时 length。反向重复字段未覆盖。 |
| [0085](../plans/计划-0085-工作计划截断恢复.md) | 11 组 121 项、终端自检 41 项及独立复审通过。修前和修后见 .keygen/checks85/before.json、after.json。用了 0084 原参数，ID 和空正文为合成条件，原真实样本没有这两项证据。 |
| [0086](../plans/计划-0086-探测后工作计划截断实验.md) | 新增独立探针和反例测试，7 组 70 项及离线复审通过。真实模型批次中断，未完成验收，不能算 0/4 或 4/4。 |

**0085 的关键安全约束**　仅普通终端、计划尚未进入执行、当次可见的单个 update_work_plan 明确以 length 结束、无正文、原始身份可核实时，才允许每轮一次从头生成。计入原连续两次纠错上限。临时请求只给进度工具，旧参数不拼接、不派发、不写图历史。新 ID 需排除历史和临时调用。混批、换工具、坏参数、第二次截断均停止。审批恢复、独立验收、运行后截断不适用。不要把这条规则推广成所有工具失败自动重试。

## 5. 中断现场，接手先看这里

批次根为 .keygen/progress-recovery/b0f9a381c8d0445abd795ed026649d0d。manifest.json 预写四题，交接时只有首题 6e2edb24609145cc88a198ab58fb894d 的目录及日志。原 PTY 93674 已不可用，查询未发现运行中的 probe_progress_recovery.py 进程。不要再次启动该批或补剩余三题。

- 实际有 5 份 reply 和 4 份 tool。依次为更新进度成功、读动作手册失败、切组成功、页面探测成功。已存在 injected.json、regenerate.json 和 sent-inspection-05.json。
- injected.json 是本地合成的故障。regenerate.json 表示请求已构建并记录，不能证明服务端回复或扣费情况。没有 progress-dispatch.json、resumed.json、recovery-result.json 或整批 exit.json，第一题没有运行账本。不能认定恢复成功，也不能断言模型自身失败。
- 当前只保留现场。将来若用户重新允许付费实验，先核对授权和当时工作区，再独立预登记新批，保留这次中断记录。入口为 scripts/probe_progress_recovery.py，直接执行会进入真实模型流程，不要作为普通自检运行。旧聊天密钥不可写入源码、文档、提交或命令行。
- 0086 每题在第一次成功探测之后合成一次进度截断。真实请求必须与原历史一致，只有进度工具，真实回复为新 ID。要对照 progress-dispatch、tool、resumed 和目标快照，原 objective、constraints、acceptance 和已有非空 evidence 不能丢失。再核实原浏览器交付评分。只有四题全部通过才能称本组通过。

历史浏览器样本位于 .keygen/browser-integrity/。0078 为 d7e2fd9de8124c299c962020a64965be，0079 为 3f372c33317b4b1993888cc5515879b2，0082 为 644fc82a33dc468a9481a46fb93c3534，0084 为 0d24cdc6c16f427caadf9d58e19d172a。按 manifest 的顺序找题，不按目录排序。reply-NN 是原生提议，tool-NN 是派发，两者编号可能不同，用调用 ID、参数和 proof 的 tool_index 配对。

## 6. 经接手人允许后可做的离线核查

以下为已有定向测试，不请求付费模型。需要项目 Python 依赖和本地 Chromium。按当前改动挑选，缺依赖先记录，不擅自安装。真实探针与 test_ 文件不同。

~~~powershell
python -X utf8 -B scripts/test_tool_repair.py -v
python -X utf8 -B scripts/test_turn_recovery.py -v
python -X utf8 -B scripts/test_model_parameters.py -v
python -X utf8 -B scripts/test_progress_recovery.py -v
python -X utf8 -B scripts/test_control_order.py -v
python -X utf8 -B scripts/test_browser_integrity.py -v
python -X utf8 -B main.py self-check ai-terminal
~~~

查询未决运行时务必使用原项目根。隔离试题的根是该题目录，不是仓库根或批次父目录。下列示例仅查询，替换路径和编号后再用。

~~~powershell
$oldRoot = $env:AI_AUTOMATE_PROJECT_ROOT
try {
    $env:AI_AUTOMATE_PROJECT_ROOT = (Resolve-Path -LiteralPath '实际题目目录').Path
    python -X utf8 -B main.py ai recovery list
    python -X utf8 -B main.py ai recovery show '实际运行编号'
} finally {
    $env:AI_AUTOMATE_PROJECT_ROOT = $oldRoot
}
~~~

list 只列未决，空列表不等于执行成功。show 顶层 ok 只说明查到账本。逐项对齐 run.status、entry、output_dir、run_id、state、result、differences 和现场。不要自动 resolve。遇到真实业务副作用不明，先核对业务系统，交用户决定。

## 7. 给下一个 AI 的工作顺序

1. 先复述目前能证明与不能证明的事项。无付费授权时只做本地核查。不要继续旧探针或假定当前目标仍自动运行。
2. 优先分析重复检索。0084 首题多次找 assert，三道已运行题都曾提交等待脚本。对照 scripts/probe_blind_terminal.py 的 BOOKS、FIELDS、plan_issues 与真实手册。隔离环境只允许 wait/time 和 wait/selector，生产还有其他类型。先区分实验限制未告诉模型、手册缺失和生产实现缺陷。不要为了过测试删生产能力或把题目答案写入提示。
3. 若有新授权，再验证 0085 的真实恢复，观察单工具重生成是否会重建目标、丢步骤、重复执行探测。保留失败原文，先离线复现再修。即使受限恢复通过，也仍需独立自然盲测，特别是执行后截断、反向冲突、撤销引用、递归接近上限和误报。
4. 对照用户指定的本地参考 F:/agent-forge、F:/temp-project/agent/openai-codex-main、F:/temp-project/agent/ZCode。重点看工具可见性、调用配对、上下文压缩与截断处理。既有项目针对 JSON 自动化和执行副作用的约束优先。
5. 每阶段记录版本、实际调用、证据路径、失败类别、撤回判据和独立审核结果。不要将演示通过、模拟通过或单批改善写成生产验收。

## 可直接转发给下一位接手者

请先读 docs/develop/AI自动化内核交接.md 和 AGENTS.md，核对 9bab25c 及之后的工作区。用户已暂停持续目标和付费测试。先给出你核实的完成项、缺证项和最小离线验证范围。保留 0086 中断现场，不重跑、不补题、不自动处理未决账本。重点是可靠完成自动化任务，避免重复执行与缺证误报。继续开发前按项目审核要求处理，任何外部模型请求都须重新取得用户授权。
