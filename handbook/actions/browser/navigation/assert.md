# assert

## 用途

统一处理断言。断言失败会中断当前 plan，并触发失败现场采集。

## 必填字段

- `action`: 固定写成 `assert`
- `type`: 断言类型
- `browser`: 浏览器会话名

## 类型说明

| type | 必填字段 | 默认 mode |
| --- | --- | --- |
| `selector` | `selector` | 无 |
| `text` | `selector`、`expected` | `equals` |
| `value` | `selector`、`expected` | `equals` |
| `url` | `expected` | `contains` |
| `count` | `selector`、`expected` | `equals` |
| `attribute` | `selector`、`attribute`、`expected` | `equals` |
| `css` | `selector`、`property`、`expected` | `equals` |
| `checked` | 定位字段 | 无 |
| `unchecked` | 定位字段 | 无 |
| `enabled` | 定位字段 | 无 |
| `disabled` | 定位字段 | 无 |
| `visible` | 定位字段 | 无 |
| `hidden` | 定位字段 | 无 |
| `title` | `expected` | `contains` |

## 可选字段

- `mode`: `text` / `value` / `attribute` / `css` / `title` 支持 `equals`、`contains`、`not_contains`；`url` 支持 `contains`、`equals`、`not_contains`；`count` 支持 `equals`、`gte`、`lte`
- `state`: 仅 `type: selector` 有效，默认 `visible`
- `frame_selector`: iframe 选择器
- `frame_name`: 通过 frame name 定位
- `frame_url`: 通过完整 frame URL 定位
- `frame_url_contains`: 通过 URL 片段定位
- `frame_index`: 通过 `page.frames` 顺序定位，从 `0` 开始
- `index`: 选择器匹配多个元素时选择第几个

## 示例

```json
{
  "action": "assert",
  "type": "text",
  "browser": "main",
  "selector": "#submit-btn",
  "expected": "进入控制台"
}
```

断言属性：

```json
{
  "action": "assert",
  "type": "attribute",
  "browser": "main",
  "selector": "#status",
  "attribute": "data-state",
  "expected": "ready"
}
```

## 残留提示与本次输入关联

`assert type=text` 读取页面当前文本并立即比较，不会等待文本出现。页面在上一次提交后残留的“提交成功”类提示不会自动消失，`contains` 这类泛化文本断言无法区分本次结果与上次残留。

确认业务结果时，让断言绑定本次输入：先 `wait` 等待包含本次单号的文本，再 `extract` 提取留档，最后断言页面文本包含本次输入变量。注意 `contains` 是子串判断：本次单号是残留单号的子串时（例如本次 `ORD-2`、残留 `已提交:ORD-20`）仍会误通过，需要唯一匹配时用 `equals`。

```json
[
  {
    "action": "wait",
    "type": "text",
    "browser": "main",
    "selector": "#status",
    "text": "{{order_id}}",
    "mode": "contains",
    "timeout_ms": 5000
  },
  {
    "action": "extract",
    "type": "text",
    "browser": "main",
    "selector": "#status",
    "output": { "as": "status_text" }
  },
  {
    "action": "assert",
    "type": "text",
    "browser": "main",
    "selector": "#status",
    "expected": "{{order_id}}",
    "mode": "contains"
  }
]
```

页面提示不包含本次单号时，`wait` 超时失败而不是误通过。失败现场会保存 `output/<run>/failure-variables/` 变量快照，核对本次输入时优先读取它；页面实际文本见 `failure-html/` 和 `failure-page-state/`。需要等页面离开旧值时，用 `wait` 的 `different_from`，见 [wait](wait.md) 的基线排除。
