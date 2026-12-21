from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from playwright.sync_api import ElementHandle, Page


_VISIBLE = """el => {
    if (!(el instanceof HTMLElement) || el.getRootNode() !== document ||
        el.matches('input:is([type=password], [type=file], [type=hidden])') ||
        !el.checkVisibility({opacityProperty: true, visibilityProperty: true})) return false;
    const rect = el.getBoundingClientRect();
    return rect.width > 0 && rect.height > 0;
}"""

# Snapshot each description and its actual node in one turn of the page's event loop.
_OBSERVE = r"""({offset, limit}) => {
    const visible = """ + _VISIBLE + r""";
    const clip = value => String(value ?? '').replace(/\s+/g, ' ').trim().slice(0, 160);
    function summary(el) {
        if (el.matches('input,textarea,select') || el.querySelector('textarea,select')) return '';
        return clip(el.innerText);
    }
    function selectorFor(el) {
        const tag = el.localName;
        for (const key of ['id', 'data-testid', 'data-test', 'data-cy', 'name', 'aria-label', 'placeholder']) {
            const value = el.getAttribute(key);
            if (!value || !/^[\w .:-]{1,160}$/u.test(value)) continue;
            const selector = key === 'id' ? '#' + CSS.escape(value) : tag + '[' + key + '="' + value + '"]';
            if (document.querySelectorAll(selector).length === 1) return selector;
        }
        const path = [];
        for (let node = el; node; node = node.parentElement) {
            let index = 1;
            for (let prev = node.previousElementSibling; prev; prev = prev.previousElementSibling)
                if (prev.localName === node.localName) index++;
            path.unshift(CSS.escape(node.localName) + ':nth-of-type(' + index + ')');
        }
        return path.join(' > ');
    }
    const data = {elements: [], has_more: false};
    const result = {data};
    const query = 'input,select,textarea,button,a,h1,h2,h3,h4,h5,h6,p,output,[role],[id]';
    for (const el of document.querySelectorAll(query)) {
        if (!visible(el)) continue;
        if (offset > 0) { offset--; continue; }
        if (data.elements.length === limit) { data.has_more = true; break; }
        const label = el.labels?.[0];
        const item = {
            selector: selectorFor(el), tag: el.localName, type: el.type || '',
            id: clip(el.id), name: clip(el.getAttribute('name')), role: el.getAttribute('role') || '',
            label: clip(el.getAttribute('aria-label') || (label && visible(label) ? summary(label) : '')),
            placeholder: clip(el.getAttribute('placeholder')),
            text: summary(el),
            disabled: el.matches(':disabled')
        };
        if (el.matches('select')) {
            item.options = Array.from(el.options).slice(0, 12).map(opt =>
                ({label: clip(opt.label), value: opt.value.slice(0, 160)}));
        }
        result[data.elements.length] = el;
        data.elements.push(item);
    }
    return result;
}"""

_MATCH = """(nodes, {node, type, role}) => {
    const visible = """ + _VISIBLE + """;
    return nodes.length === 1 && nodes[0] === node && visible(node) &&
        (node.type || '') === type && (node.getAttribute('role') || '') === role;
}"""

# Match the full page first, then bind the unique result to an observed handle.
# Playwright's select_option(value=...) also matches option labels.
_MATCH_FIELD = """(nodes, {observed, value}) => {
    const visible = """ + _VISIBLE + """;
    if (nodes.length !== 1) return {error: '标签没有唯一匹配项'};
    const node = nodes[0];
    const target = observed.find(item => item.node === node);
    if (!target || !visible(node) || node.type !== target.type ||
        (node.getAttribute('role') || '') !== target.role)
        return {error: '控件未观察、不可见或已变化'};
    if (node.matches(':disabled, [readonly], [aria-readonly="true" i]') ||
        node.closest('[inert], [aria-disabled="true" i]'))
        return {error: '控件已禁用或只读'};
    if (node instanceof HTMLSelectElement) {
        if (node.multiple) return {error: '不支持多选下拉框'};
        const matches = Array.from(node.options).filter(opt => opt.value === value || opt.label === value);
        if (matches.length !== 1 || matches[0].value !== value || matches[0].matches(':disabled'))
            return {error: '下拉选项值不存在、不唯一或已禁用'};
    }
    return {ref: target.ref};
}"""

_TEXT_TYPES = {"text", "search", "email", "url", "tel"}
_FILL_TYPES = {
    *_TEXT_TYPES, "number", "date", "month", "week",
    "time", "datetime-local", "range", "color",
}


@dataclass
class _Target:
    handle: ElementHandle
    selector: str
    tag: str
    type: str
    role: str

    def supports(self, op: str) -> bool:
        if op in {"click", "text"}:
            return True
        if op == "value":
            return self.tag in {"input", "select", "textarea"}
        if op == "fill":
            return self.tag == "textarea" or (self.tag == "input" and self.type in _FILL_TYPES)
        if op == "select":
            return self.tag == "select"
        if op in {"check", "uncheck"}:
            return self.tag == "input" and (self.type == "checkbox" or (op == "check" and self.type == "radio"))
        return False


class Targets:
    def __init__(self) -> None:
        self._targets: dict[str, _Target] = {}

    def clear(self) -> None:
        targets, self._targets = self._targets, {}
        for target in targets.values():
            target.handle.dispose()

    def observe(self, page: Page, request_id: str, offset: int = 0, limit: int = 20) -> dict[str, Any]:
        if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 40:
            raise ValueError("offset 必须为非负整数，limit 必须为 1 至 40 的整数")
        self.clear()
        snapshot = page.evaluate_handle(_OBSERVE, {"offset": offset, "limit": limit})
        try:
            props = snapshot.get_properties()
            try:
                data = props["data"].json_value()
            finally:
                props["data"].dispose()
            for index, item in enumerate(data["elements"]):
                ref = f"{request_id}:{index + 1}"
                handle = props[str(index)].as_element()
                selector = item.pop("selector")
                if handle is None or "{{" in selector:
                    raise ValueError("无法绑定页面目标")
                self._targets[ref] = _Target(handle, selector, item["tag"], item["type"], item["role"])
                item["role"] = item["role"][:160]
                data["elements"][index] = {"ref": ref, **{k: v for k, v in item.items() if v}}
            return data
        finally:
            snapshot.dispose()

    def resolve(self, page: Page, ref: str, op: str) -> tuple[str, ElementHandle]:
        target = self._targets.get(ref)
        if not target:
            raise ValueError("无效或已过期的 ref，请重新观察")
        if not target.supports(op):
            raise ValueError(f"当前目标不支持 {op}")
        expected = {"node": target.handle, "type": target.type, "role": target.role}
        if not page.locator(target.selector).evaluate_all(_MATCH, expected):
            raise ValueError("目标不唯一、不可见或已变化，请重新观察")
        return target.selector, target.handle

    def resolve_field(self, page: Page, label: str, value: str) -> tuple[str, str, ElementHandle]:
        if not label.strip():
            raise ValueError("表单标签不能为空")
        observed = [
            dict(ref=ref, node=target.handle, type=target.type, role=target.role)
            for ref, target in self._targets.items()
        ]
        result = page.get_by_label(label, exact=True).evaluate_all(_MATCH_FIELD, dict(observed=observed, value=value))
        if "error" in result:
            raise ValueError(f"表单字段 {label!r}：{result['error']}")
        ref = result["ref"]
        target = self._targets[ref]
        if target.tag == "select":
            return ref, "select", target.handle
        if target.tag == "textarea" or (target.tag == "input" and target.type in _TEXT_TYPES):
            return ref, "fill", target.handle
        raise ValueError(f"表单字段 {label!r} 不是文本输入框、文本域或单选下拉框")
