# config.json

## 用途

`config.json` 只保存 plan 运行配置，不保存业务变量。业务变量请写在 `plan.json` 的 `variables` 字段。

`config.json` 支持字符串外的 `//` 行注释；运行时会先移除注释再按 JSON 对象读取。不支持 `/* ... */` 块注释。

## 位置

- `<plan-root>/config.json`: 当前 plan 集合级配置，`plan-root` 来自运行根的 `plan.config.plan_roots`。
- `plan-package/config.json`: 当前 plan 包局部配置。

局部配置会覆盖集合级配置。嵌套对象递归合并；数组、字符串、数字、布尔值和 `null` 由局部值整体覆盖。

## 环境变量引用

`config.json` 的任意值可以使用完整值环境变量引用，运行时会解析为环境变量内容：

```json
{
  "connections": {
    "crm_pg": {
      "type": "postgresql",
      "dsn": {
        "env": "CRM_POSTGRES_DSN"
      }
    }
  }
}
```

支持写法：

- `{"env": "NAME"}`
- `{"env": "NAME", "default": "value"}`
- `"env:NAME"`
- `"$env:NAME"`
- `"${NAME}"`

没有设置环境变量且没有 `default` 时解析为空字符串。需要连接数据库的本机真实配置建议放在 `local/database-services.json`，公开示例用环境变量引用。

## post_run_inspection

控制浏览器步骤通过后、清理会话前的人工检查。默认关闭。

```json
{
  "post_run_inspection": {
    "enabled": true,
    "prompt": "检查完毕后输入 y 继续/确认，输入 n 停止/拒绝: "
  }
}
```

字段：

- `enabled` 为 `true` 且步骤通过、仍有浏览器会话时，执行器调用入口提供的确认处理器。确认通过后继续收尾，拒绝则运行失败。没有处理器时记录警告并继续清理，不会等待。
- `prompt`: 字符串。可选，等待用户确认时显示的提示文案；无 AI 命令行运行时只接受 `y` 或 `n`。

需要查看窗口时，在 `open_browser` 中设置 `headed: true`，从支持交互确认的入口运行。无界面模式同样可能等待确认，但看不到窗口。无人值守时不要依赖人工确认，脚本模式 `ai ask` 等待超时会停止。

步骤失败或已关闭所有会话时跳过人工检查。若运行仍通过且调用方提供了浏览器观察回调，执行器会在清理前调用它。提前关闭的会话无法再供观察。

## failure_capture

控制失败现场是否自动保存截图。默认不保存失败截图；需要截图时必须显式开启配置。

```json
{
  "failure_capture": {
    "browser_screenshot": false,
    "desktop_screenshot": false
  }
}
```

字段：

- `browser_screenshot`: 布尔值。默认 `false`。为 `true` 时，浏览器步骤失败会写入 `output/<run>/failure-screenshots/`。
- `desktop_screenshot`: 布尔值。默认 `false`。为 `true` 时，桌面步骤失败会写入 `output/<run>/failure-desktop-screenshots/`。

无论是否开启截图，任何 action 失败都会保存 `failure-html/`、`failure-page-state/` 和 `failure-variables/`（失败时刻的变量快照，包含 step、action、step_name 与全部变量值）；桌面失败仍会保存 `failure-desktop-state/`。

## desktop.ocr

`desktop.ocr` 已移除。`config.json` 中出现该字段会校验失败，错误为“desktop.ocr 已移除；桌面自动化不再支持 OCR 配置”。

桌面线不支持 `desktop_vision type=locate_text`，也不读取 Tesseract、pytesseract 或语言包配置。需要文字读取时使用控件树、应用接口、文件读取或人工确认。

## desktop.run_mutex

控制同一项目内 desktop plan 的运行互斥。默认启用；同一时间只允许一个 desktop plan 控制当前项目的真实桌面资源。

```json
{
  "desktop": {
    "run_mutex": {
      "enabled": true,
      "scope": "project",
      "on_conflict": "fail",
      "wait_timeout_seconds": 0,
      "stale_after_seconds": 7200
    }
  }
}
```

字段：

- `enabled`: 布尔值。默认 `true`。
- `scope`: `project` 或 `plan_package`。默认 `project`。
- `on_conflict`: `fail` 或 `wait`。默认 `fail`；冲突时直接失败，避免静默等待。
- `wait_timeout_seconds`: 非负整数。`on_conflict=wait` 时最多等待秒数。
- `stale_after_seconds`: 正整数。用于锁文件诊断信息，不绕过有效系统锁。

## desktop.foreground_protection

控制真实键鼠输入前的窗口激活和前台复查。默认启用；plan 通常不需要额外写“把窗口提到最前”的步骤。

```json
{
  "desktop": {
    "foreground_protection": {
      "enabled": true,
      "strict": true,
      "activation_attempts": 3,
      "retry_delay_ms": 80,
      "cache_ttl_ms": 1500
    }
  }
}
```

字段：

- `enabled`: 布尔值。默认 `true`。
- `strict`: 布尔值。默认 `true`；目标窗口无法成为前台时真实输入失败。
- `activation_attempts`: 正整数。默认 `3`。
- `retry_delay_ms`: 非负整数。默认 `80`。
- `cache_ttl_ms`: 非负整数。默认 `1500`。同一目标窗口连续真实输入时，在该时间窗内复用上一次前台校验结果，减少重复 `focus/active-window` 开销；设为 `0` 可关闭缓存。

调参建议：

- 默认值偏保守，适合跨窗口、弹窗多、用户可能中途抢焦点的流程。
- 单窗口连续操作，例如聊天工具搜索联系人、粘贴消息、回车发送，通常可以设为 `8000` 到 `10000`，避免每个键鼠动作都重新做窗口聚焦和 active window 复查。
- 缓存只复用已经成功的目标窗口校验，不跳过首次真实输入前的前台保护。
- 如果计划中有跨窗口点击、系统弹层、文件对话框、付款/删除/发送前确认等高风险动作，不要为了速度盲目拉长缓存；应在跨窗口步骤前重新等待/聚焦/断言目标窗口。
- 优化耗时时先看 `events.jsonl`：`guard_mode=restore_focus_verify` 是完整校验，`guard_mode=cached_restore_focus_verify` 是缓存命中，`guard_cache_age_ms` 能判断 TTL 是否过短。

## desktop_profiles

配置桌面 App/窗口定位预设。plan 中用 `profile` 引用，见 [desktop app profile](../actions/desktop/app_profile.md)。

```json
{
  "desktop_profiles": {
    "chat": {
      "platforms": {
        "windows": {
          "launch": {
            "command": "C:/apps/mock-chat.exe"
          },
          "window_query": {
            "process_name": "mock-chat.exe",
            "title_contains": "Mock Chat"
          },
          "defaults": {
            "wait_for_window": true,
            "focus": true,
            "window_timeout_ms": 10000
          }
        },
        "macos": {
          "launch": {
            "app": "Mock Chat"
          },
          "window_query": {
            "app": "Mock Chat",
            "title_contains": "Mock Chat"
          },
          "defaults": {
            "wait_for_window": true,
            "focus": true,
            "window_timeout_ms": 10000
          }
        }
      }
    }
  }
}
```

字段：

- `launch`: 可选，提供 `app`、`path`、`command`、`args`。
- `window_query`: 可选，提供 `title`、`title_contains`、`title_regex`、`app`、`process`、`process_name`、`class_name`、`window_id`、`match_index`。
- `defaults`: 可选，提供常用默认参数，例如 `wait_for_window`、`focus`、`timeout_ms`、`window_timeout_ms`、`interval_ms`。
- `platforms`: 可选，按平台保存差异配置；平台键支持 `windows`/`win32`/`win64` 和 `macos`/`darwin`/`mac`/`osx`。plan 中仍引用同一个 `profile` 名称。
- `platforms.windows` / `platforms.macos`: 可选，按平台覆盖 profile。

step 上显式字段优先级高于 profile。

## ai_services

专项 AI 组件和 AI 终端使用的模型服务配置。

```json
{
  "ai_services": {
    "default": {
      "provider": "openai-compatible",
      "api": "chat_completions",
      "base_url": "https://your-openai-compatible-endpoint/v1",
      "model": "your-model",
      "api_key_env": "OPENAI_API_KEY",
      "stream": true,
      "timeout_seconds": 90,
      "strict_schema": true,
      "response_format": "json_schema"
    }
  }
}
```

配置可以直接写 `api_key`，也可以通过 `api_key_env` 读取环境变量。

浏览器表单输入预检发现缺口时，`review_plan_quality` 返回 `required_fill_inputs`。普通 AI 终端的 `run_plan` 可按本次授权用 `variable_overrides` 补齐，缺键时在派发前停止。独立验收禁止临时覆盖，须先准备自足计划。浏览器验收应核对目标网址、页面和期望内容，Windows 桌面验收应核对目标窗口、进程和控件。仅提交已授权的计划，保留目标页面或窗口到运行结束。以整轮验收裁决为准，单次工具成功和模型自述都不能证明验收通过。

AI 终端工作计划随当前线程保存，可用 `/plan` 查看。一次模型回复只提交一次完整计划，空列表清空。更新失败时保留上次计划。

对单一工具操作，可在当前工作计划步骤中填写 `complete_on` 对象，例如 `{"tool":"validate_plan","plan_path":"plans/demo/plan.json"}`。仅支持 `validate_plan`、`review_plan_quality` 和 `run_plan`，只有在创建或替换工作计划的同一线程、同一轮中，当前进行中的步骤匹配本批唯一调用、绑定路径与请求和结果指向同一计划且操作明确成功时，才会自动推进。业务验收和人工确认应单列，不能自动完成。

每个服务的模型能力只设置 `context_window_tokens`（默认 128000）、`max_output_tokens`（默认 4096）和可选 `reasoning_effort`（none、minimal、low、medium、high、xhigh）。前两项为正整数，最大输出须小于窗口，同时用于预留和实际请求。思考级别省略时不发送，显式设置时应用不再补默认温度。显式温度仍交给 SDK，部分模型的 SDK 会调整温度。请按服务支持的参数填写。旧的输出预留和图片估算键不再生效。热态 `/status` 展示三项设置和最近一次主请求的窗口估算。

AI 终端按当前任务选择工具组，默认提供核心工具、计划和执行工具。选组成功后从下一次请求生效，按当次实际工具列表估算上下文。切换工具组不会执行计划或批准补丁。

历史工具结果带 `_folded` 时，用 `read_compression_archive` 传入其中的 `arguments` 读取原始 JSON 字符串。压缩恢复记录中的超长用户文本和补丁结果也可按 `arguments` 分页读取。模式为 `tool_result`，`result_id` 标识当前线程中的原文。终端自动注入线程，CLI 需要指定 `thread_id`。按 Unicode 码点从 `offset=0` 开始，`limit` 默认 2048，范围 1 到 4096。按 `next_offset` 继续并顺序拼接 `text`，末页为 null。起点等于 `total_chars` 时返回空页，超出时报错。不要重复执行原操作来补齐内容。

终端和专项 AI 不计价、不统计使用量。模型服务返回的原始响应按本地证据约定保存，运行、轮次和工具调用标识用于验收与中断恢复。
