"""Local request estimates. These are independent of provider usage and billing."""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from typing import Any

from langchain_core.messages import BaseMessage, HumanMessage, SystemMessage, ToolMessage, convert_to_messages
from langchain_core.messages.utils import count_tokens_approximately


TOKENS_PER_IMAGE = 1024


class ContextWindowExceeded(ValueError):
    """The request cannot fit in the configured model window."""


@dataclass(frozen=True)
class ContextBudget:
    context_window_tokens: int = 128_000
    max_output_tokens: int = 4096
    reasoning_effort: str | None = None

    @classmethod
    def from_config(cls, config: dict[str, Any]) -> ContextBudget:
        if "reasoning_effort" in config and config["reasoning_effort"] is None:
            raise ValueError("reasoning_effort 不能为 null。")
        return cls(**{key: config[key] for key in cls.__dataclass_fields__ if key in config})

    def __post_init__(self):
        if self.reasoning_effort not in (None, "none", "minimal", "low", "medium", "high", "xhigh"):
            raise ValueError("reasoning_effort 必须为 none、minimal、low、medium、high 或 xhigh。")
        for name in ("context_window_tokens", "max_output_tokens"):
            value = getattr(self, name)
            if type(value) is not int or value <= 0:
                raise ValueError(f"{name} 必须是正整数。")
        if self.max_output_tokens >= self.context_window_tokens:
            raise ValueError("max_output_tokens 必须小于 context_window_tokens。")

    def check_payload(self, messages, extra: dict | None = None) -> None:
        formatting = SystemMessage(content=json.dumps(extra, ensure_ascii=False)) if extra else None
        self.estimate(formatting, [], convert_to_messages(messages)).check()

    def estimate(self, system, tools, messages: list[BaseMessage]) -> RequestEstimate:
        return RequestEstimate(
            window=self.context_window_tokens,
            reserved_tokens=self.max_output_tokens,
            system_tokens=count_tokens_approximately([system]) if system is not None else 0,
            tool_tokens=count_tokens_approximately([], tools=tools),
            history_tokens=count_tokens_approximately(messages, tokens_per_image=0),
            image_tokens=sum(message_image_count(m) for m in messages) * TOKENS_PER_IMAGE,
        )

    def cutoff(self, messages: list[BaseMessage], keep_tokens: int) -> int:
        """Retain the current user turn and avoid separating calls from tool replies."""
        latest = next((i for i in reversed(range(len(messages))) if isinstance(messages[i], HumanMessage)), 0)
        start = len(messages)
        for message in reversed(messages):
            keep_tokens -= count_tokens_approximately([message], tokens_per_image=0)
            keep_tokens -= message_image_count(message) * TOKENS_PER_IMAGE
            if keep_tokens < 0:
                break
            start -= 1
        start = min(start, latest)
        while start and isinstance(messages[start], ToolMessage):
            start -= 1
        return start


def message_image_count(message: BaseMessage) -> int:
    # Import lazily because image attachment storage uses the session archive root.
    from ai_automate_contro.ai.image_attachments import IMAGE_ATTACHMENTS_METADATA_KEY

    attachments = message.additional_kwargs.get(IMAGE_ATTACHMENTS_METADATA_KEY)
    if isinstance(attachments, list) and attachments:
        return len(attachments)
    if not isinstance(message.content, list):
        return 0
    return sum(isinstance(block, dict) and block.get("type") in ("image", "image_url")
               for block in message.content)


@dataclass(frozen=True)
class RequestEstimate:
    window: int
    reserved_tokens: int
    system_tokens: int
    tool_tokens: int
    history_tokens: int
    image_tokens: int

    @property
    def available(self) -> int:
        return self.window - self.reserved_tokens - self.system_tokens - self.tool_tokens

    @property
    def total_tokens(self) -> int:
        return self.window - self.available + self.history_tokens + self.image_tokens

    @property
    def trigger(self) -> int:
        return max(1, self.available // 2)

    @property
    def keep(self) -> int:
        return max(1, self.available // 4)

    def check(self) -> None:
        if self.total_tokens > self.window:
            raise ContextWindowExceeded(
                f"上下文窗口不足，估算 {self.total_tokens} 超过窗口 {self.window} token。"
                f"系统 {self.system_tokens}，工具 {self.tool_tokens}，历史 {self.history_tokens}，"
                f"图片 {self.image_tokens}，输出预留 {self.reserved_tokens}。"
            )

    def snapshot(self) -> dict[str, int]:
        return dict(asdict(self), total_tokens=self.total_tokens,
                    auto_compress_trigger_tokens=self.trigger, post_compress_keep_tokens=self.keep)
