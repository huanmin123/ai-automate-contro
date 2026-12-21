# detect_challenge

## 用途

检测页面是否进入验证状态，例如验证码、真人验证、多因素认证提示或其他登录阻断页面。

组件按页面当前状态判断，结果包含 `matched`、`labels` 和 `matches`。它不会自动登录或绕过验证。

## 必填字段

- `action`: 固定写成 `detect_challenge`
- `browser`: 浏览器会话名
- `output.as`: 发布检测结果的变量名
- `rules`: 检测规则数组

## 可选字段

- `page`: 指定页面名
- `on_match` 默认为 `report`。设为 `fail` 时，任一规则命中会先发布并记录结果，再让步骤失败。建议在页面稳定后、提交或下载前检查。放在重试范围外，避免重放前面的操作。若外层捕获异常，须明确处理失败。

## 规则类型

- `selector_visible` 为默认类型，任一匹配元素可见即命中。可用整数 `index` 指定其中一个，0 表示首项，-1 表示末项。
- `selector_exists`: 元素存在
- `text_contains`: 指定元素文本包含目标文本
- `url_contains`: 当前 URL 包含目标文本

## 登录失效时停止

将示例中的登录路径换成站点实际使用的路径。

```json
{"action":"detect_challenge","browser":"demo","on_match":"fail",
 "rules":[{"type":"url_contains","value":"/login","label":"login_required"}],
 "output":{"as":"login_check"}}
```

## 示例

```json
{
  "action": "detect_challenge",
  "browser": "demo",
  "output": {"as": "challenge"},  "rules": [
    {
      "type": "selector_visible",
      "selector": "#verification-panel",
      "label": "verification_panel"
    },
    {
      "type": "text_contains",
      "selector": "body",
      "text": "验证码",
      "label": "captcha_text"
    }
  ]
}
```

## 推荐处理方式

- 在正式站点遇到验证时，优先让自动化正常尝试页面提供的验证流程；需要用户操作时，使用 `open_browser.headed=true` 加 `manual_confirm` 做同一个 Playwright 浏览器窗口内的人工交接。
- 需要长期复用同一个 plan 包的登录态时，优先让 `open_browser.use_profile=true` 使用 plan 包内唯一的 `profiles/browser/`。人工通过后，Cookie、localStorage、IndexedDB 等状态会随 profile 保留。
- 需要把状态导出成文件时，再用 `capture` + `type: storage_state` 保存登录态，后续 plan 可用 `open_browser.storage_state_path` 导入。
