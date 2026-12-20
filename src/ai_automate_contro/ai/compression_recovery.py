"""Preserve source-backed facts separately from the model's summary."""
from __future__ import annotations

from dataclasses import dataclass, field
from hashlib import sha256
import json
from pathlib import Path
from typing import Any

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage

from ai_automate_contro.ai.context_budget import message_image_count
from ai_automate_contro.ai.terminal_message_utils import message_content_to_text
from ai_automate_contro.ai.tool_results import save_result_text


RECOVERY_KEY = "ai_terminal_recovery"
_PATCH = "apply_debug_patch_after_approval"


@dataclass
class Recovery:
    groups: list[dict[str, Any]] = field(default_factory=list)
    originals: dict[str, str] = field(default_factory=dict)

    def excerpt(self, text: str) -> dict[str, Any]:
        if len(text) <= 2048:
            return {"text": text}
        result_id = sha256(text.encode()).hexdigest()
        self.originals[result_id] = text
        return {
            "text": text[:1024] + "…[中间省略，请分页回读]…" + text[-1024:],
            "arguments": {"mode": "tool_result", "result_id": result_id, "offset": 0, "limit": 2048},
        }

    def save(self, root: Path, thread_id: str) -> None:
        for result_id, text in self.originals.items():
            save_result_text(root, thread_id, result_id, text)


def collect_recovery(
    archive_dir: Path, messages: list[BaseMessage], view: list[BaseMessage],
) -> Recovery:
    recovery = Recovery()
    entries = []
    for line, (message, visible) in enumerate(zip(messages, view, strict=True), start=1):
        if isinstance(message, HumanMessage):
            if RECOVERY_KEY in message.additional_kwargs:
                recovery.groups.extend(message.additional_kwargs[RECOVERY_KEY])
                continue
            entry = dict(kind="user", line=line, **recovery.excerpt(message_content_to_text(message.content)))
            if images := message_image_count(message):
                entry["images"] = images
            entries.append(entry)
        elif isinstance(message, AIMessage):
            for call in message.tool_calls:
                if call["name"] != _PATCH:
                    continue
                entry = dict(kind="patch", line=line, call_id=call["id"],
                             workspace=call["args"].get("workspace"), status="unknown")
                entries.append(entry)
                # IDs may be reused in subsequent calls. Only inspect this contiguous batch.
                if not call["id"] or sum(c["id"] == call["id"] for c in message.tool_calls) != 1:
                    continue
                matches = []
                for index in range(line, len(messages)):
                    reply = messages[index]
                    if not isinstance(reply, ToolMessage):
                        break
                    if reply.tool_call_id == call["id"]:
                        matches.append((index + 1, reply))
                if len(matches) == 1:
                    result_line, reply = matches[0]
                    if reply.name in (None, _PATCH):
                        entry.update(result_line=result_line, status=reply.status,
                                     **recovery.excerpt(message_content_to_text(reply.content)))
        elif isinstance(message, ToolMessage) and message.content != visible.content:
            # Only a new, verified fold may supply a reference. Ignore markers in raw tool data.
            arguments = json.loads(visible.content)["_folded"]["arguments"]
            entries.append(dict(kind="tool", line=line, name=message.name, arguments=arguments))
    if entries:
        recovery.groups.append(dict(archive_path=str(archive_dir), entries=entries))
    return recovery
