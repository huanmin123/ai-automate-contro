"""Bind direct fill timeouts to the executed plan and the complete failure DOM."""
from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
import json
import os
from pathlib import Path
import re
from typing import Any

from playwright.sync_api import Page, TimeoutError as PlaywrightTimeoutError


_SIMPLE_ID = re.compile(r"#[A-Za-z][A-Za-z0-9_-]*")
_FILL_FIELDS = {"action", "type", "browser", "selector", "value", "description", "name"}
_SENSITIVE = re.compile(
    r"password|passwd|passcode|pwd|secret|token|api[\s_-]*key|otp|one[\s_-]*time|captcha|"
    r"verification[\s_-]*code|security[\s_-]*code|pin\b|cvv|cvc|credit[\s_-]*card|card[\s_-]*number|"
    r"\bcc-|密码|口令|密钥|令牌|验证码|动态码|安全码|卡号|信用卡|身份证",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class FillRun:
    started_at: str
    plan_sha256: str
    selectors: dict[int, str]

    @classmethod
    def from_plan(cls, plan: dict[str, Any], started_at: str) -> FillRun | None:
        selectors = {}
        for index, step in enumerate(plan.get("steps", []), 1):
            if step.get("action") != "element" or step.get("type") != "fill" or not step.keys() <= _FILL_FIELDS:
                continue
            selector = step.get("selector")
            if isinstance(selector, str) and _SIMPLE_ID.fullmatch(selector):
                if not any(_SENSITIVE.search(str(step.get(key, ""))) for key in _FILL_FIELDS):
                    selectors[index] = selector
        if not selectors:
            return None
        encoded = json.dumps(plan, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        return cls(started_at, sha256(encoded).hexdigest(), selectors)

    def collect(
        self, page: Page, html_path: Path, step: dict[str, Any], number: int,
        snapshot: dict[str, Any], error: BaseException | None,
    ) -> dict[str, str] | None:
        current = snapshot.get("current_step") or {}
        old = self.selectors.get(number)
        if (
            not old or old != step.get("selector")
            or current.get("step") != number or current.get("top_level_step") != number
            or not isinstance(error, PlaywrightTimeoutError)
            or not str(error).startswith("Locator.fill:")
            or "locator resolved to" in str(error)
            or page.context.pages != [page]
        ):
            return None

        # Playwright selectors also include open shadow trees, unlike the saved HTML.
        if page.locator(old).count() or page.locator(f'[name="{old[1:]}"]').count() != 1:
            return None
        candidate = page.evaluate(_FIND_INPUT, old[1:])
        if not candidate or _SENSITIVE.search(candidate["hints"]):
            return None
        selector = candidate["selector"]
        if not _SIMPLE_ID.fullmatch(selector) or selector == old:
            return None
        target = page.locator(selector)
        if (
            target.count() != 1 or page.get_by_label(candidate["label"], exact=True).count() != 1
            or not target.is_visible() or not target.is_editable(timeout=500)
        ):
            return None
        html = html_path.read_bytes()
        if candidate["html"] != page.content() or candidate["html"].replace("\n", os.linesep).encode("utf-8") != html:
            return None
        return {
            "old_selector": old,
            "selector": selector,
            "label": candidate["label"],
            "plan_sha256": self.plan_sha256,
            "html_sha256": sha256(html).hexdigest(),
            "started_at": self.started_at,
        }


_FIND_INPUT = r"""
name => {
    const matches = document.getElementsByName(name);
    const input = matches[0];
    if (matches.length !== 1 || !(input instanceof HTMLInputElement) ||
        !input.id || (input.getAttribute('type') ?? 'text').toLowerCase() !== 'text' ||
        input.matches(':disabled, :read-only') || (input.getAttribute('role') ?? 'textbox') !== 'textbox' ||
        input.labels.length !== 1 || input.closest('[inert], [hidden], [aria-hidden="true"]') ||
        input.hasAttribute('aria-labelledby') || input.hasAttribute('aria-label')) return null;

    const label = input.labels[0];
    const text = label.textContent.trim().replace(/\s+/g, ' ');
    if (!text || label.control !== input ||
        [...label.querySelectorAll('input,select,textarea,button')].some(el => el !== input)) return null;
    const sameText = [...document.querySelectorAll('label')].filter(
        el => el.textContent.trim().replace(/\s+/g, ' ') === text);
    if (sameText.length !== 1) return null;
    return {
        selector: '#' + input.id, label: text,
        html: (document.doctype ? new XMLSerializer().serializeToString(document.doctype) : '') +
            document.documentElement.outerHTML,
        hints: [input.id, input.name, input.autocomplete, input.placeholder, input.title, text].join(' ')
    };
}
"""
