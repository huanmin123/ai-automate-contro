# wait

## 用途

统一处理等待。

## 必填字段

- `action`: 固定写成 `wait`
- `browser`: 浏览器会话名

## 类型说明

| type | 必填字段 | 说明 |
| --- | --- | --- |
| `time` | 无 | 固定等待，默认类型 |
| `selector` | `selector` | 等待元素状态 |
| `url` | `url` | 等待 URL 匹配 |
| `text` | `selector`、`text` | 等待文本匹配 |
| `count` | `selector`、`expected` | 等待元素数量匹配 |
| `load_state` | `state` | 等待页面加载状态 |
| `element_state` | `state` 和定位条件 | 用语义定位或 `selector` 等待元素状态 |
| `function` | `js` | 等待页面 JS 条件返回真值 |

没有 `type: timeout`。固定等 2 秒应写 `type: time` 加 `seconds: 2`，条件等待不要用固定等待代替。

包含 `selector`、`url`、`text`、`expected`、`state` 或 `js` 的等待必须显式写非 `time` 的 `type`。这样可以避免把本来想写成条件等待的步骤静默执行成固定等待。

## 选择等待条件

`selector` 默认等到 `visible`。`element_state` 必须显式传 `state`。这两种等待只支持以下状态。

- `attached` 表示元素已在 DOM 中，`detached` 表示已移出 DOM。
- `visible` 表示元素可见，`hidden` 在元素不可见或已移出 DOM 时都能满足。

可见的控件仍可能禁用或只读。`enabled` 和 `editable` 不能作为这两种等待的 `state`。先完成解锁控件的前置操作，再用 `element` 的 `click` 或 `fill`，两者默认会自动等待操作条件满足。若业务结果异步更新，应等到预期文本或状态出现再读取。

## 可选字段

- `seconds`: 仅 `type: time` 有效，默认 `1`
- `state`: `selector` / `text` 使用，默认 `visible`
- `mode`: `text` 支持 `contains`、`equals`；`count` 支持 `equals`、`gte`、`lte`
- `different_from`: 仅 `text` / `count` 使用，排除旧值。条件成立且当前值不等于它才通过；操作前先 `extract` 旧值，操作后再引用，见“基线排除”
- `timeout_ms`: `text`、`count`、`function` 读取该字段，默认 `15000`，超时抛出断言错误；`selector`、`element_state`、`url`、`load_state` 不读取该字段，按会话默认超时执行（由 `open_browser.timeout_ms` 设置，默认 `15000`）
- `index`: `selector` / `text` / `element_state` 使用，当选择器匹配多个元素时选择第几个
- `frame_selector`: iframe 选择器
- `frame_name`: 通过 frame name 定位
- `frame_url`: 通过完整 frame URL 定位
- `frame_url_contains`: 通过 URL 片段定位
- `frame_index`: 通过 `page.frames` 顺序定位，从 `0` 开始
- `arg`: `type: function` 的 JS 参数

超时行为细节：`text` 先等元素进入目标状态（会话默认超时），再在 `timeout_ms` 内轮询文本内容；`count` 在 `timeout_ms` 内轮询元素数量；`function` 把 `timeout_ms` 直接传给 Playwright `wait_for_function`。

## 示例

```json
{
  "action": "wait",
  "type": "selector",
  "browser": "main",
  "selector": "input[autocomplete='username']"
}
```

等待网络空闲：

```json
{
  "action": "wait",
  "type": "load_state",
  "browser": "main",
  "state": "networkidle"
}
```

等待 JS 条件：

```json
{
  "action": "wait",
  "type": "function",
  "browser": "main",
  "js": "() => window.appReady === true"
}
```

```json
{
  "action": "wait",
  "type": "text",
  "browser": "main",
  "selector": "#submit-btn",
  "text": "进入控制台",
  "mode": "equals"
}
```

## 基线排除

`text` / `count` 等待在值满足条件时立即通过。页面还显示上一次的旧数据、旧数据又满足条件时，等待无法证明新数据已经到达。需要排除旧值时用 `different_from`：操作前提取当前值作为基线，操作后等待“条件成立，且当前值已不等于基线”。

```json
[
  {
    "action": "extract",
    "type": "text",
    "browser": "main",
    "selector": "#result-summary",
    "output": { "as": "summary_before" }
  },
  {
    "action": "element",
    "type": "click",
    "browser": "main",
    "selector": "#search"
  },
  {
    "action": "wait",
    "type": "text",
    "browser": "main",
    "selector": "#result-summary",
    "text": "条",
    "mode": "contains",
    "different_from": "{{summary_before}}",
    "timeout_ms": 5000
  }
]
```

- `different_from` 可以是字符串、数字或模板变量，随步骤一起渲染。布尔、`null`、列表和对象在步骤开始时直接报错；基线为空字符串或纯空白时字段不生效。
- `text` 比较去除首尾空白后的文本。`count` 把基线转成整数后比较，基线写整数或整数字符串，`"3.9"` 这类字符串会报错；小数字面量按 `expected` 同样方式取整。
- `count` 不要配 `mode: equals`：期望值等于基线时永远超时，不等于基线时字段多余。`different_from` 只在 `gte` / `lte` 且基线落在满足条件一侧时起作用；刷新前后数量相同的场景改用文本绑定。
- 同一份输入重复提交时，页面内容合法地保持不变，等待必然超时。`foreach` 等循环里每次操作前都要重新提取基线，只提取一次会一直拿到旧值。
- 基线排除只证明“已离开旧值”，不证明“内容正确”。确认业务结果仍要绑定本次输入，见 [assert](assert.md)。

超时信息会带上 `different_from` 的值，并说明最后一次采样是“仍等于基线”还是“不匹配期望”。

## 建议

- 优先使用 `selector`、`url`、`text`、`count`、`element_state`、`function` 这类条件等待，让流程等真实页面状态，不等固定时间。
- `type: time` 只适合短动画、节流、人工观察或没有稳定条件的兜底。真实业务流程里不要用长 sleep 代替 selector、接口响应或业务状态。
- `networkidle` 只适合没有长轮询、WebSocket、SSE、持续埋点或广告请求的页面。后台系统、聊天页、实时看板和埋点多的页面优先等目标元素、URL、文本、接口响应或 JS 状态。
- 等待超时说明定位条件不满足，不要第一反应把时间加长。先检查 locator、iframe、登录态、权限页、遮罩层、接口失败和页面是否进入了不同状态。
- 页面残留上一次提交的提示时，`text` / `count` 第一次轮询就会命中旧值并立即通过，无法证明新数据已到。确认业务结果时把等待条件绑定本次输入（例如提示文本包含本次单号），不要等“提交成功”这类泛化文本；断言同理，见 [assert](assert.md)。需要等页面离开旧值时，用 `different_from` 排除基线，见“基线排除”一节。
- 优化耗时时先看 `output/<run>/events.jsonl` 或 `run.log` 的 step 用时，再判断是导航、等待条件、接口响应、下载还是数据提取慢。
