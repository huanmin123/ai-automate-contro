# ai-automate-contro

**把重复的网页操作和数据处理写成 JSON 流程，随时从命令行重跑。**

比如，每周登录后台、下载订单表、去掉重复记录，再生成 Excel 报表。你可以让 AI 帮你编写和调试流程，也可以直接编辑 `plan.json`。流程保存后，用 `cplan` 就能重复执行。没有 AI 步骤的流程无需配置模型。

[快速开始](#快速开始) · [示例流程](./plans/minimal-browser-plan/plan.json) · [组件手册](./handbook/README.md) · [开发文档](./docs/README.md) · [外部 Agent 接入](./docs/develop/运行说明.md#外部-agent-同步运行)

## 快速开始

先用 Python 和 Playwright 检查一个本地网页。示例随仓库提供，无需网站账号或 API 密钥。

在仓库根目录打开 PowerShell，使用 Python 3.11 或更高版本安装项目和 Chromium。

```powershell
python -m pip install -e .
python -m playwright install chromium
```

校验并运行示例。

```powershell
python .\cplan.py validate --file .\plans\minimal-browser-plan\plan.json
python .\cplan.py run --file .\plans\minimal-browser-plan\plan.json
```

浏览器在后台运行，不会弹出窗口。[示例步骤](./plans/minimal-browser-plan/sub-plans/open-demo-plan.json)会打开[本地页面](./plans/minimal-browser-plan/resources/demo.html)，检查页面上的标题是否为 `Minimal Plan`。检查通过后，你会在 `plans/minimal-browser-plan/output/` 下本次运行的子目录里看到 `result.json`。

```json
{
  "title": "Minimal Plan",
  "status": "passed"
}
```

## 创建自己的流程

每个流程放在一个独立目录里，称为 **plan 包**。`plan.json` 是入口，`resources/` 放输入文件，`output/` 保存每次运行的结果和日志。

### 从模板开始

内置模板覆盖网页登录与表格提取、浏览器下载、Excel 清洗、API 数据导出到 Excel、SQLite 导入导出等场景。下面以 Excel 清洗报表为例。

```powershell
cplan template list
cplan template show excel-cleaning-report
cplan create --template excel-cleaning-report --path .\plans\excel-cleaning-demo
cplan validate --file .\plans\excel-cleaning-demo\plan.json
```

打开生成的 `plan.json`，按自己的数据修改输入文件和处理步骤，再用 `cplan run --file .\plans\excel-cleaning-demo\plan.json` 执行。

### 让 AI 帮你编写和调试

按[配置说明](./handbook/reference/config.md)设置 `ai_services.default`，然后运行 `aic`（或 `python .\main.py`）打开 AI 终端。可以直接描述输入、处理规则和期望的结果。

> 读取订单表 orders.xlsx，按订单号去重，按地区汇总销售额，输出 summary.xlsx。把这个流程保存下来，方便我下周再跑。

遇到登录或验证码时，在流程打开的浏览器窗口里完成操作，再回到终端确认。修复已有流程时，AI 会先在调试工作区生成补丁，等你用 `/approve` 批准后再应用。

**分享前请检查文件。** 本地日志、截图、会话导出和配置可能保留账号、密钥、Cookie 或业务数据原文，项目不会自动脱敏。

## 继续阅读

| 想做什么 | 从这里开始 |
| --- | --- |
| 手写第一个流程 | [第一个计划示例](./handbook/第一个计划示例.md) · [计划结构与子计划](./handbook/计划结构.md) |
| 查找网页操作、文件读写、表格处理和 AI 组件 | [组件手册](./handbook/README.md) |
| 配置模型、运行目录和 plan 集合 | [配置参考](./handbook/reference/config.md) |
| 查看命令、调试流程或排查运行问题 | [运行说明](./docs/develop/运行说明.md) |
| 参与开发 | [架构总览](./docs/architecture/架构总览.md) · [测试与验证](./docs/develop/测试与验证说明.md) |

## 交流

欢迎加入 QQ 群 **1092426012** 交流使用问题。群内不定期发放免费 Token。
