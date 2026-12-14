"""Normalize Playwright Codegen's documented Python output without executing it."""

from __future__ import annotations

import ast
import re
from typing import Any

from recording.privacy import safe_flow_name, safe_identifier, safe_text, safe_url


SUPPORTED_ACTIONS = frozenset({
    "click",
    "dblclick",
    "check",
    "uncheck",
    "fill",
    "press",
    "select_option",
    "hover",
    "focus",
    "clear",
})
SUPPORTED_ASSERTIONS = frozenset({
    "to_be_visible",
    "to_be_hidden",
    "to_be_enabled",
    "to_be_disabled",
    "to_be_checked",
    "to_be_editable",
    "to_have_text",
    "to_contain_text",
    "to_have_value",
    "to_have_attribute",
    "to_have_count",
    "to_have_url",
    "to_have_title",
})
_SAFE_KEYS = {
    "Enter",
    "Tab",
    "Escape",
    "Space",
    "ArrowUp",
    "ArrowDown",
    "ArrowLeft",
    "ArrowRight",
    "Backspace",
    "Delete",
}
_LOCATOR_METHODS = {
    "get_by_role",
    "get_by_label",
    "get_by_text",
    "get_by_placeholder",
    "get_by_test_id",
    "locator",
    "frame_locator",
    "nth",
}


class CodegenParseError(ValueError):
    """Codegen output could not be safely normalized."""


def parse_codegen_python(source: str, flow_name: str) -> dict[str, Any]:
    """Return ordered, sanitized steps from Playwright's generated Python."""
    display_name, _slug = safe_flow_name(flow_name)
    try:
        tree = ast.parse(source)
    except SyntaxError as error:
        raise CodegenParseError("Generated Playwright source is invalid.") from error

    visitor = _ActionVisitor()
    visitor.visit(tree)
    return {
        "formatVersion": 1,
        "captureBackend": "playwright-codegen",
        "flowName": display_name,
        "steps": visitor.steps,
        "captureGaps": visitor.gaps,
        "counts": {"steps": len(visitor.steps)},
    }


class _ActionVisitor(ast.NodeVisitor):
    def __init__(self) -> None:
        self.steps: list[dict[str, Any]] = []
        self.gaps: list[dict[str, Any]] = []

    def visit_Await(self, node: ast.Await) -> None:
        if isinstance(node.value, ast.Call):
            self._record_call(node.value)
        self.generic_visit(node)

    def _record_call(self, call: ast.Call) -> None:
        if not isinstance(call.func, ast.Attribute):
            return
        method = call.func.attr
        if method == "goto":
            self._record_navigation(call)
        elif method in SUPPORTED_ACTIONS:
            self._record_action(call, method)
        elif method in SUPPORTED_ASSERTIONS:
            self._record_assertion(call, method)
        elif _is_page_or_locator(call.func.value):
            self._gap(call, "unsupported-action")

    def _record_navigation(self, call: ast.Call) -> None:
        if not isinstance(call.func, ast.Attribute):
            return
        page = _page_name(call.func.value)
        if page is None or not call.args:
            self._gap(call, "navigation-target-unavailable")
            return
        destination = safe_url(_literal_string(call.args[0]))
        if destination is None:
            self._gap(call, "navigation-destination-redacted")
        self.steps.append(
            {
                "stepId": len(self.steps) + 1,
                "kind": "navigation",
                "pageId": page,
                "destination": destination,
                "destinationRedacted": destination is None,
                "observedOutcome": "not-captured",
                "timing": "not-provided-by-codegen",
                "line": call.lineno,
            }
        )

    def _record_action(self, call: ast.Call, action: str) -> None:
        if not isinstance(call.func, ast.Attribute):
            return
        try:
            target = _resolve_locator(call.func.value)
        except _UnsupportedLocator:
            self._gap(call, "unsupported-locator")
            return
        if target is None:
            self._gap(call, "page-target-unavailable")
            return
        if not target["locator"]["segments"]:
            self._gap(call, "unqualified-page-action")
            return
        step: dict[str, Any] = {
            "stepId": len(self.steps) + 1,
            "kind": "action",
            "action": action,
            "pageId": target["pageId"],
            "framePath": target["framePath"],
            "locator": target["locator"],
            "locatorStatus": (
                "redacted" if target["locatorRedacted"] else "captured"
            ),
            "observedOutcome": "not-captured",
            "timing": "not-provided-by-codegen",
            "line": call.lineno,
        }
        if action == "fill":
            step["valueOmitted"] = True
        elif action == "select_option":
            step["selectionOmitted"] = True
        elif action == "press":
            key = _keyword_string(call, "key")
            if key is None and call.args:
                key = _literal_string(call.args[0])
            if key in _SAFE_KEYS:
                step["key"] = key
            else:
                step["keyOmitted"] = True
        self.steps.append(step)
        if target["locatorRedacted"]:
            self._gap(call, "locator-content-redacted")

    def _record_assertion(self, call: ast.Call, assertion: str) -> None:
        if not isinstance(call.func, ast.Attribute):
            return
        subject = call.func.value
        if (
            not isinstance(subject, ast.Call)
            or not isinstance(subject.func, ast.Name)
            or subject.func.id != "expect"
            or not subject.args
        ):
            return
        try:
            target = _resolve_locator(subject.args[0])
        except _UnsupportedLocator:
            self._gap(call, "unsupported-assertion-locator")
            return
        if target is None:
            self._gap(call, "assertion-target-unavailable")
            return
        self.steps.append(
            {
                "stepId": len(self.steps) + 1,
                "kind": "assertion",
                "assertion": assertion,
                "pageId": target["pageId"],
                "framePath": target["framePath"],
                "locator": target["locator"],
                "locatorStatus": (
                    "redacted" if target["locatorRedacted"] else "captured"
                ),
                "expectedValueOmitted": bool(call.args),
                "observedOutcome": "not-captured",
                "timing": "not-provided-by-codegen",
                "line": call.lineno,
            }
        )
        if target["locatorRedacted"]:
            self._gap(call, "assertion-locator-content-redacted")

    def _gap(self, node: ast.AST, reason: str) -> None:
        self.gaps.append(
            {
                "line": getattr(node, "lineno", None),
                "reason": reason,
            }
        )


class _UnsupportedLocator(Exception):
    pass


def _resolve_locator(node: ast.AST) -> dict[str, Any] | None:
    page_id = _page_name(node)
    if page_id is not None:
        return {
            "pageId": page_id,
            "framePath": [],
            "locator": {"segments": []},
            "locatorRedacted": False,
        }
    if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
        raise _UnsupportedLocator

    method = node.func.attr
    if method not in _LOCATOR_METHODS:
        raise _UnsupportedLocator
    parent = _resolve_locator(node.func.value)
    if parent is None:
        return None
    result = {
        "pageId": parent["pageId"],
        "framePath": list(parent["framePath"]),
        "locator": {
            "segments": list(parent["locator"]["segments"]),
        },
        "locatorRedacted": parent["locatorRedacted"],
    }

    if method == "frame_locator":
        selector = _literal_string(node.args[0]) if node.args else None
        safe_selector = _safe_selector(selector)
        if safe_selector is None:
            result["framePath"].append({"selectorOmitted": True})
            result["locatorRedacted"] = True
        else:
            result["framePath"].append({"selector": safe_selector})
    elif method == "nth":
        index = _literal_int(node.args[0]) if node.args else None
        result["locator"]["segments"].append(
            {
                "strategy": "index",
                "index": index,
                "positionDependent": True,
            }
        )
        result["locatorRedacted"] |= index is None
    else:
        segment, redacted = _locator_segment(method, node)
        result["locator"]["segments"].append(segment)
        result["locatorRedacted"] |= redacted
    return result


def _locator_segment(method: str, call: ast.Call) -> tuple[dict[str, Any], bool]:
    if method == "get_by_role":
        role = safe_identifier(_literal_string(call.args[0]) if call.args else None, 48)
        name = safe_text(_keyword_string(call, "name"), 100)
        segment: dict[str, Any] = {"strategy": "role"}
        if role:
            segment["role"] = role
        else:
            segment["roleOmitted"] = True
        if name:
            segment["name"] = name
            exact = _keyword_bool(call, "exact")
            if exact is not None:
                segment["exact"] = exact
        elif _keyword(call, "name") is not None:
            segment["nameOmitted"] = True
        return segment, not role or (
            _keyword(call, "name") is not None and name is None
        )

    if method in {"get_by_label", "get_by_text", "get_by_placeholder"}:
        value = safe_text(_literal_string(call.args[0]) if call.args else None, 100)
        segment = {"strategy": method.removeprefix("get_by_")}
        if value:
            segment["value"] = value
            exact = _keyword_bool(call, "exact")
            if exact is not None:
                segment["exact"] = exact
        else:
            segment["valueOmitted"] = True
        return segment, value is None

    if method == "get_by_test_id":
        value = safe_identifier(
            _literal_string(call.args[0]) if call.args else None, 64
        )
        return (
            {
                "strategy": "test-id",
                **({"value": value} if value else {"valueOmitted": True}),
            },
            value is None,
        )

    selector = _literal_string(call.args[0]) if call.args else None
    safe_selector = _safe_selector(selector)
    return (
        {
            "strategy": "css",
            **(
                {"value": safe_selector}
                if safe_selector
                else {"valueOmitted": True}
            ),
        },
        safe_selector is None,
    )


def _safe_selector(value: str | None) -> str | None:
    """Keep simple structural CSS, never arbitrary attribute or text values."""
    if value is None or len(value) > 180:
        return None
    selector = value.strip()
    if not selector or selector != value:
        return None
    identifier = r"[A-Za-z_][A-Za-z0-9_-]*"
    simple = re.fullmatch(
        rf"(?P<tag>[A-Za-z][A-Za-z0-9_-]*)?"
        rf"(?P<tokens>(?:[.#]{identifier})*)",
        selector,
    )
    attribute = re.fullmatch(
        rf"\[(?P<name>id|name|type|role|data-testid|data-test|data-qa)"
        rf"(?:=\"(?P<double>{identifier})\"|'(?P<single>{identifier})'"
        rf"|(?P<bare>{identifier}))?\]",
        selector,
    )
    if simple and (simple.group("tag") or simple.group("tokens")):
        values = [simple.group("tag")] if simple.group("tag") else []
        values.extend(re.findall(rf"[.#]({identifier})", simple.group("tokens")))
        if all(safe_identifier(item) for item in values):
            return selector
    if attribute:
        values = [
            attribute.group(name)
            for name in ("name", "double", "single", "bare")
            if attribute.group(name)
        ]
        if all(safe_identifier(item) for item in values):
            return selector
    return None


def _page_name(node: ast.AST) -> str | None:
    if not isinstance(node, ast.Name) or not re.fullmatch(r"page[0-9]*", node.id):
        return None
    return safe_identifier(node.id, 32)


def _is_page_or_locator(node: ast.AST) -> bool:
    if _page_name(node) is not None:
        return True
    if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
        return False
    return node.func.attr in _LOCATOR_METHODS and _is_page_or_locator(
        node.func.value
    )


def _keyword(call: ast.Call, name: str) -> ast.AST | None:
    return next((item.value for item in call.keywords if item.arg == name), None)


def _keyword_string(call: ast.Call, name: str) -> str | None:
    return _literal_string(_keyword(call, name))


def _keyword_bool(call: ast.Call, name: str) -> bool | None:
    value = _keyword(call, name)
    if isinstance(value, ast.Constant) and isinstance(value.value, bool):
        return value.value
    return None


def _literal_string(node: ast.AST | None) -> str | None:
    if not isinstance(node, ast.Constant) or not isinstance(node.value, str):
        return None
    return node.value


def _literal_int(node: ast.AST | None) -> int | None:
    if (
        not isinstance(node, ast.Constant)
        or isinstance(node.value, bool)
        or not isinstance(node.value, int)
    ):
        return None
    return node.value if 0 <= node.value < 10_000 else None
