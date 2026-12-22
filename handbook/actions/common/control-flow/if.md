# if

## 用途

根据条件决定执行 `then` 还是 `else` 里的步骤。

## 必填字段

- `action`: 固定写成 `if`
- `condition`: 条件对象

## 可选字段

- `then`: 条件成立时执行的步骤数组。省略或为空数组时，条件成立不执行任何分支步骤。
- `else`: 条件不成立时执行的步骤数组。省略或为空数组时，条件不成立不执行任何分支步骤。

两个分支都省略是合法 plan：`if` 只求值 `condition` 并记录结果日志，然后继续执行后续步骤。

## 条件对象

`condition` 可写布尔值，或带 `type` 的对象（省略 `type` 按 `truthy`）：

- `truthy`: `value` 为真时成立。
- `equals` / `not_equals`: 比较 `left` 与 `right`。
- `contains`: `container` 包含 `value`。
- `exists`: 变量 `name` 已存在。
- `all` / `any` / `not`: 组合 `conditions` / `condition`。
- `selector_exists`: `browser` 当前 `page`（可用 `page` 指定页面）上的 `selector` 至少匹配到一个元素。
- `selector_visible`: 同上的 `selector` 指向的元素可见。可写整数 `index`（从 `0` 开始）指定其中一个；不写 `index` 时只检查第一个匹配元素，不检查其余匹配元素，也不会因多命中报错。`detect_challenge` 规则中的同名 `selector_visible` 不写 `index` 时任一匹配元素可见即命中，与本条件只看首个匹配元素不同。

## 示例

```json
{
  "action": "if",
  "condition": {
    "type": "equals",
    "left": "{{mode}}",
    "right": "debug"
  },
  "then": [
    {
      "action": "print",
      "message": "当前是调试模式"
    }
  ],
  "else": [
    {
      "action": "print",
      "message": "当前不是调试模式"
    }
  ]
}
```
