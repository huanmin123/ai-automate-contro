# extract

## 用途

统一从页面元素中提取数据并保存为变量。

## 必填字段

- `action`: 固定写成 `extract`
- `type`: 提取类型
- `browser`: 浏览器会话名
- `selector`: 用于需要元素定位的类型。paged_table 按表头定位，不能传 selector
- `output.as`: 保存变量名

除表格行提取外，元素定位支持 `selector`、frame 定位和语义定位字段：`role` + `name`、`text`、`label`、`placeholder`、`alt_text`、`title`、`test_id`。

frame 定位支持：

- `frame_selector`: 通过 iframe 元素 selector 进入 frame
- `frame_name`: 通过 frame name 定位
- `frame_url`: 通过完整 frame URL 定位
- `frame_url_contains`: 通过 URL 片段定位
- `frame_index`: 通过 `page.frames` 顺序定位，从 `0` 开始

## 类型说明

| type | 额外字段 | 结果 |
| --- | --- | --- |
| `text` | 无 | 元素文本 |
| `value` | 无 | 输入框值 |
| `attribute` | `attribute` | 指定属性值 |
| `html` | 无 | 元素内部 HTML |
| `count` | 无 | 匹配数量 |
| `all_texts` | 可选 `skip_empty` | 所有文本数组 |
| `all_values` | 无 | 所有输入值数组 |
| `table` | `row_selector` | 表格行数据 |
| `paged_table` | `headers`、`next_selector`、`expected_rows` | 全部分页的字典数组 |
| `frames` | 可选 frame 过滤字段 | 当前页面 frame 列表 |
| `url` | 无 | 当前页面 URL |
| `title` | 无 | 当前页面标题 |
| `bounding_box` | 无 | 元素位置和尺寸 |
| `css` | `property` | 元素计算样式属性值 |
| `aria_snapshot` | 可选 `depth`、`mode`、`timeout` | 元素的 Playwright ARIA snapshot |

`aria_snapshot.mode` 只能写 `default` 或 `ai`。需要更适合模型阅读的快照时用 `ai`，不要写旧示例或其他库里可能出现的 `interesting`。

如果目标数据已经是页面里的可见列表、表格、文本块或一组同类元素，优先使用 `extract.table`、`extract.all_texts`、`extract.text` 或配合 `script.evaluate` 做确定性提取，不要先把整页文本扔给 `ai` action 重新猜一遍。

## 分页表格导出

先从真实页面确认列名、总行数和翻页控件，并确保当前处于第一页。以下两步可直接用于[本地订单示例](../../../../test-plans/basic/paged-table/plan.json)中的浏览器会话。

```json
[
  {
    "action": "extract", "type": "paged_table", "browser": "main",
    "headers": ["订单号", "城市"], "next_selector": "#next", "expected_rows": 3,
    "output": {"as": "orders"}
  },
  {"action": "write", "type": "json", "path": "orders.json", "value": "{{orders}}"}
]
```

- headers 按顺序精确匹配主文档唯一的普通 HTML 表格。表头和数据取 innerText 并去首尾空白。列名非空、不重复，表头为一行 thead/th，数据为等宽的 tbody/td。只接收非空页，不支持 frame、合并单元格、嵌套表格、tfoot、虚拟滚动和隐藏行。
- next_selector 必须唯一命中可见的下一页控件。只选已确认可点击的目标，不要用序号绕开歧义。末页控件须保留并有原生禁用状态或 aria-disabled="true"。控件消失不算完成。
- expected_rows 为正整数，指所有数据行总数，不含表头。可用已有变量传入页面给出的总数。按页保序，重复行原样保留，相同整页视为卡页或回环。只有行数相等且下一页禁用时才发布结果。行数已足不会再点击，禁用但行数不足会继续等待。未知总数请先获取可靠总数，单页读取仍用 table。
- max_pages 默认为 100。timeout_ms 默认为每页 15000 毫秒，包含前往该页的点击。两者均须为正整数。每页至少间隔 100 毫秒连续三次观测内容和按钮状态一致才接受。适用于整页原子更新，或加载时暂留旧页、清空、列宽不符的场景。等宽占位数据、分段追加及持续变化可能误判，不适用。
- 每次翻页只发出一次点击。超时、超限、歧义或回环时停止，按运行目录中的 events.jsonl 查 paged table accepted 事件的 page、rows、total 和失败现场。不会把部分行发布给后续 write，也不会清除旧导出文件。重跑前先核对页面状态。可将后续写入换为现有 CSV 或 Excel 动作。

## 示例

```json
{
  "action": "extract",
  "type": "attribute",
  "browser": "main",
  "selector": "#username",
  "attribute": "placeholder",
  "output": {"as": "username_placeholder"}
}
```

提取 iframe 内元素文本：

```json
{
  "action": "extract",
  "type": "text",
  "browser": "main",
  "frame_selector": "#content-frame",
  "selector": "#result",
  "output": {"as": "frame_result"}
}
```

通过 frame name 定位：

```json
{
  "action": "extract",
  "type": "text",
  "browser": "main",
  "frame_name": "details-frame",
  "selector": "#result",
  "output": {"as": "frame_result"}
}
```

提取 frame 列表：

```json
{
  "action": "extract",
  "type": "frames",
  "browser": "main",
  "output": {"as": "frames"}
}
```

提取表格：

```json
{
  "action": "extract",
  "type": "table",
  "browser": "main",
  "row_selector": "tbody tr",
  "cell_selector": "td",
  "output": {"as": "rows"}
}
```

提取无障碍快照：

```json
{
  "action": "extract",
  "type": "aria_snapshot",
  "browser": "main",
  "selector": "body",
  "depth": 4,
  "output": {"as": "aria_snapshot"}
}
```
