# AI 编排手册入口

这个目录给 AI 创建、校验、运行和修复 JSON plan 使用。先确定执行线，再读取对应 action 文档，不要一次性读取整本手册。

## 读取顺序

1. 先读 [计划结构](./计划结构.md)，确认 plan 包、`automation_type`、变量、输出和子计划规则。
2. 根据 `automation_type` 进入 [浏览器自动化](./browser/README.md) 或 [桌面控制](./desktop/README.md)。
3. 写 step 时进入 [Action 手册索引](./actions/README.md)，只读对应执行线和通用 action。AI 终端已知动作名时可直接用 `read_action_handbook`，传入 `automation_type` 和最多 8 个动作名组成的 `actions` 数组。若返回 `next_line`，可用 `read_project_file_slice` 传对应 `path` 和 `start_line` 续读。
4. 需要最小样例时读 [第一个计划示例](./第一个计划示例.md)。

如果只是想从常见场景快速开始，先看项目功能文档里的场景模板 Cookbook。模板生成后仍按本手册修改 `plan.json`。

## 执行线规则

- 主 `plan.json` 必须写 `automation_type`，只能是 `browser` 或 `desktop`。
- 子计划默认继承主 plan 执行线；显式声明时必须和主 plan 一致。
- 浏览器网页、DOM、Playwright selector、页面网络、下载、弹窗和浏览器 storage 使用 `browser`。
- 本机 App、窗口、菜单、系统键鼠、控件树、截图、图像定位和系统权限使用 `desktop`。
- 用户意图不明确时，先确认执行线；不要靠 action 名称猜。
- `browser` plan 只能用 `actions/browser` 和 `actions/common`。
- `desktop` plan 只能用 `actions/desktop` 和 `actions/common`。

## 能力优先级

- 创建、修改或修复 plan 时，优先使用本项目已有 JSON action、runtime 能力、变量、输出、断言、控制流、浏览器 action、桌面 action 和通用 action。
- 不要为了单个需求绕过现有能力，把浏览器操作、桌面键鼠、窗口定位、文件读写、数据处理、等待、断言或取证逻辑写进 `command`、Python、PowerShell、AppleScript、JavaScript 或其他临时脚本。
- 如果现有 action 不能直接表达流程，先尝试用已有 action 组合、变量、条件、循环、等待、断言、配置、profile、`manual_confirm` 或更明确的定位信息解决。
- 跨平台差异优先收敛在同一个 action 里：应用启动和窗口查询用 app profile 的 `platforms`，单个 step 的参数差异用 [平台差异覆盖](./计划结构.md#平台差异覆盖)，基础步骤和合并后的参数都要通过校验，常见系统快捷键用 `primary` 等别名；不要为 Windows/macOS 拆出平行 action 名称。
- `command` 和外部脚本只作为最后兜底：适合调用已有 CLI、执行确定性本地命令，或处理当前安装包尚未提供专用 action 的特殊步骤。兜底脚本必须边界清楚、输出可追踪，并且不能替代已有 action 的职责。
- 临时验证写在本地调试工作区可以接受；最终可复用 plan 和示例应回到 action 编排，避免把一次性脚本固化成项目能力。

## 取证规则

- 真实网页流程不能凭描述猜 selector。最终 browser plan 前先获取页面证据。
- 真实桌面流程不能凭描述猜窗口、控件或坐标。最终 desktop plan 前先获取 `desktop_capture type=observe`、窗口列表、控件树、显式截图、图像结果或人工确认。
- 普通 action 不隐式截图。浏览器截图用 `capture type=screenshot`，桌面截图用 `desktop_capture`，失败截图必须通过 `config.failure_capture` 显式开启。
- 需要登录、验证码、二次验证、安全弹窗或权限确认时，用 `manual_confirm` 交给用户。
- macOS Accessibility、Screen Recording、Automation 权限只能触发提示、打开设置并等待用户确认，不能静默授权。

## 路径和产物

- 输入资源推荐放当前 plan 包 `resources/`；用户明确要求本机绝对路径、共享盘或外部工作目录时按用户要求写。
- plan JSON 内部路径统一使用 `/`。
- 输出 action 的 `path` 相对于当前 plan 包 `output/` 的对应分区，不能以 `output/` 开头。
- 主 `plan.json` 是唯一入口；复用流程只调用同包 `sub-plans/*-plan.json`。

## 文档地图

- `reference/config.md`: `config.json`、AI 服务、运行后检查配置。
- `reference/ai-terminal-tools.md`: AI 终端工具完整参考，覆盖全部注册工具的参数、权限、门禁、行为和示例；AI 终端工具不能写入普通 plan 的 `steps`。
- `browser/README.md`: browser 执行线入口。
- `desktop/README.md`: desktop 执行线入口。
- `actions/README.md`: action 分类索引。
- `actions/browser/`: 浏览器专属 action。
- `actions/desktop/`: 桌面专属 action。
- `actions/common/`: 两条执行线共享 action，包括文件、HTTP、数据库、本地命令、控制流和专项 AI。

常用 action 精确路径：

- `navigate`: `actions/browser/navigation/navigate.md`
- `element`: `actions/browser/interaction/element.md`
- `input`: `actions/browser/interaction/input.md`，浏览器页面级键盘、鼠标、触控和滚动
- `wait`: `actions/browser/navigation/wait.md`
- `extract`: [页面数据提取](actions/browser/data/extract.md)，含按表头定位和分页导出
- `desktop_window`: `actions/desktop/desktop_window.md`
- `desktop app profile`: `actions/desktop/app_profile.md`
- `desktop_element`: `actions/desktop/desktop_element.md`，控件定位、读取、写值、选择、表格、树、菜单、滚动容器
- `desktop_input`: `actions/desktop/desktop_input.md`
- `desktop_capture`: `actions/desktop/desktop_capture.md`，截图、状态快照、统一观察
- `desktop 定位策略`: `actions/desktop/locator_strategy.md`
- `read`: `actions/common/io/read.md`
- `write`: `actions/common/io/write.md`
- `table`: `actions/common/data/table.md`
- `http`: `actions/common/io/http.md`
- `sql`: `actions/common/io/sql.md`
- `mongo`: `actions/common/io/mongo.md`
- `redis`: `actions/common/io/redis.md`
- `command`: `actions/common/utility/command.md`
- `manual_confirm`: `actions/common/utility/manual_confirm.md`

## 文档准入规则

- 任何 action、AI 终端工具或配置参数进入 handbook 时，必须做到实现、schema/校验器、手册、验证说明四方一致；只改其中一方的内容不允许合入。
- 每个参数必须写清用途、类型、默认值、适用条件和注意事项；手册不得只写默认值或示例。
- 新增或变更能力时，同步更新对应手册章节和项目的验证说明，并在交付前运行对应的验证命令确认一致。
- 手册面向使用者和 AI 编排，保持可观察行为表达；不写实现源码路径、本地运行状态或一次性调试记录。
- 文档内链接只指向 handbook 内真实存在的文件；引用项目其他文档时用相对项目根的路径原文列出。

## 写 step 规则

- 组件名就是 step 的 `action`。
- 每个 step 必须写 `description`，用中文说明这一步具体做什么；`description` 是步骤说明字段，不替代 `action`、`type`、`name`、`selector`、`output` 等执行参数。
- 参数结构和生命周期相近的能力用同一 action 的 `type` 或少量分组字段区分，例如 `navigate`、`element`、`input`、`wait`、`extract`、`assert`、`read`、`write`、`desktop_window`。
- 同一能力跨平台仍使用同一 action；平台差异写到 `platform_overrides`、app profile 或底层别名，不新增 `mac_*`、`windows_*` 这类重复 action。
- 生命周期独立的能力保留独立 action，例如 `open_browser`、`open_desktop`、`run_sub_plan`、`trigger`、`foreach`、`retry`、`http`、`sql`、`mongo`、`redis`、`command`。
- 浏览器页面级键盘、鼠标、触控和滚动统一使用 `input` action。`swipe` 按实际起点命中目标，单次调用只发起一轮手势。
- [下载](actions/browser/utility/event.md)默认拒绝空文件。提交表单前可用 [detect_challenge](actions/browser/data/detect_challenge.md) 检查登录失效，设 `on_match=fail` 可在命中时让步骤失败。
- 浏览器中由某个 step 触发的一次性下载、文件选择器、popup、请求和响应等待，统一使用 `event` action 的不同 `type`，不要再优先新增或使用多个 `wait_for_*` action。
- 专项 AI 统一使用 `ai` action，通过 `type` 区分抽取、分类、转换和摘要。
- 变量使用 `{{变量名}}` 引用；业务变量放在 `plan.json.variables`，运行配置放在 `config.json`。
- 跨节点数据由上游 step 使用 `output` 发布，声明 `as`、可选 `from`、`type` 和 `fields`；下游直接引用发布后的变量，不需要声明输入。
