from __future__ import annotations

from typing import Any

from ai_automate_contro.engine.output_contract import publish_step_output
from ai_automate_contro.plans.browser_guards import check_challenge_options


def detect_challenge(executor: Any, step: dict[str, Any]) -> None:
    check_challenge_options(step, rendered=True)
    target_page = executor._page(step)
    matches: list[dict[str, Any]] = []
    for rule in step["rules"]:
        rule_type = rule.get("type", "selector_visible")
        label = rule.get("label", rule_type)
        matched = False

        if rule_type == "selector_visible":
            locator = target_page.locator(rule["selector"])
            if "index" in rule:
                matched = locator.nth(int(rule["index"])).is_visible()
            else:
                matched = any(locator.nth(i).is_visible() for i in range(locator.count()))
        elif rule_type == "selector_exists":
            matched = target_page.locator(rule["selector"]).count() > 0
        elif rule_type == "text_contains":
            locator = target_page.locator(rule.get("selector", "body"))
            if locator.count() > 0:
                matched = str(rule["text"]) in locator.first.inner_text()
        elif rule_type == "url_contains":
            matched = str(rule["value"]) in target_page.url

        if matched:
            matches.append(
                {
                    "label": label,
                    "type": rule_type,
                    "selector": rule.get("selector"),
                    "text": rule.get("text"),
                    "value": rule.get("value"),
                }
            )

    result = {
        "matched": bool(matches),
        "labels": [item["label"] for item in matches],
        "matches": matches,
    }
    publish_step_output(executor, step, result, action="detect_challenge")
    executor.state.logger.log(
        "info",
        "challenge detected",
        matched=result["matched"],
        labels=result["labels"],
        output=step.get("output", {}),
    )
    if matches and step.get("on_match", "report") == "fail":
        raise RuntimeError(f"detect_challenge 命中验证规则：{result['labels']}")
