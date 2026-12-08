"""Small, fail-closed policy and timing guards for EDA API calls."""

from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Any


class WatchdogTimeoutError(TimeoutError):
    """An EDA operation exceeded its allowed wall-clock duration."""


class WatchdogPolicyError(RuntimeError):
    """JavaScript source contains an operation that requires operator approval."""


@dataclass
class WatchdogEvent:
    api_name: str
    duration_ms: float
    timed_out: bool
    popup_risk: bool
    allowed: bool
    detail: str


_FORBIDDEN_CALLS = (
    "placeComponentWithMouse",
    "placeFootprintWithMouse",
    "placePcbOrder",
    "placeComponentsOrder",
)
_CALL_RE = re.compile(r"(?:\.\s*|\b)([A-Za-z_$][\w$]*)\s*\(")
_BRACKET_CALL_RE = re.compile(
    r"\[\s*(['\"])([A-Za-z_$][\w$]*)\1\s*\]\s*\("
)
_WRITE_RE = re.compile(
    r"(?:\.\s*|\b)(?:write|writeFile|writeTextFile|save|saveAs|saveDocument|output|export)"
    r"\s*\([^;)]*\.(?:esch2|epcb2)\b",
    re.IGNORECASE,
)


def _mask_js(js_code: str) -> tuple[str, str]:
    """Blank comments and (in the first result) strings without changing offsets."""
    masked: list[str] = []
    visible: list[str] = []
    i = 0
    quote: str | None = None
    while i < len(js_code):
        char = js_code[i]
        following = js_code[i + 1] if i + 1 < len(js_code) else ""
        if quote is not None:
            masked.append("\n" if char == "\n" else " ")
            visible.append(char)
            if char == "\\" and following:
                masked.append("\n" if following == "\n" else " ")
                visible.append(following)
                i += 2
                continue
            if char == quote:
                quote = None
        elif char in ("'", '"', "`"):
            quote = char
            masked.append(" ")
            visible.append(char)
        elif char == "/" and following == "/":
            while i < len(js_code) and js_code[i] != "\n":
                masked.append(" ")
                visible.append(" ")
                i += 1
            continue
        elif char == "/" and following == "*":
            masked.extend("  ")
            visible.extend("  ")
            i += 2
            while i < len(js_code):
                if js_code[i:i + 2] == "*/":
                    masked.extend("  ")
                    visible.extend("  ")
                    i += 2
                    break
                replacement = "\n" if js_code[i] == "\n" else " "
                masked.append(replacement)
                visible.append(replacement)
                i += 1
            continue
        else:
            masked.append(char)
            visible.append(char)
        i += 1
    return "".join(masked), "".join(visible)


def _closing_paren(source: str, opening: int) -> int | None:
    depth = 0
    for index in range(opening, len(source)):
        if source[index] == "(":
            depth += 1
        elif source[index] == ")":
            depth -= 1
            if depth == 0:
                return index
    return None


def _arguments(source: str, opening: int, closing: int) -> list[str]:
    arguments: list[str] = []
    start = opening + 1
    depth = 0
    for index in range(start, closing):
        char = source[index]
        if char in "([{":
            depth += 1
        elif char in ")]}":
            depth -= 1
        elif char == "," and depth == 0:
            arguments.append(source[start:index].strip())
            start = index + 1
    arguments.append(source[start:closing].strip())
    return arguments


class ApiWatchdog:
    def __init__(
        self,
        default_timeout_s: float = 60.0,
        footprint_source_timeout_s: float = 5.0,
        import_changes_timeout_s: float = 15.0,
        autoroute_timeout_s: float = 120.0,
    ) -> None:
        self.default_timeout_s = default_timeout_s
        self.footprint_source_timeout_s = footprint_source_timeout_s
        self.import_changes_timeout_s = import_changes_timeout_s
        self.autoroute_timeout_s = autoroute_timeout_s
        self.events: list[WatchdogEvent] = []

    def guard_js_source(self, js_code: str) -> None:
        """Reject modal-prone placement and unforced imports before execution.

        This is a source policy check, not a JavaScript sandbox. Callers must
        still run the EDA client as a least-privileged user.
        """
        if not isinstance(js_code, str):
            raise WatchdogPolicyError("JavaScript source must be a string")
        masked, visible = _mask_js(js_code)
        calls = {match.group(1) for match in _CALL_RE.finditer(masked)}
        calls.update(match.group(2) for match in _BRACKET_CALL_RE.finditer(visible))
        forbidden = sorted(calls.intersection(_FORBIDDEN_CALLS))
        if forbidden:
            raise WatchdogPolicyError(
                "operator approval required for: " + ", ".join(forbidden)
            )
        if _WRITE_RE.search(visible):
            raise WatchdogPolicyError(
                "direct .esch2/.epcb2 writes are forbidden; use the EDA document API"
            )

        for match in _CALL_RE.finditer(masked):
            if match.group(1) != "importChanges":
                continue
            opening = masked.find("(", match.start())
            closing = _closing_paren(masked, opening)
            if closing is None:
                raise WatchdogPolicyError("unterminated importChanges() call")
            arguments = _arguments(masked, opening, closing)
            if len(arguments) < 2 or arguments[1] != "true":
                raise WatchdogPolicyError(
                    "importChanges() requires force=true as its second argument"
                )
        if any(match.group(2) == "importChanges" for match in _BRACKET_CALL_RE.finditer(visible)):
            raise WatchdogPolicyError(
                "importChanges() requires a statically visible force=true second argument"
            )

    def record(
        self,
        api_name: str,
        duration_ms: float,
        timed_out: bool,
        popup_risk: bool,
        allowed: bool,
        detail: Any,
    ) -> WatchdogEvent:
        event = WatchdogEvent(
            api_name=api_name,
            duration_ms=duration_ms,
            timed_out=timed_out,
            popup_risk=popup_risk,
            allowed=allowed,
            detail=str(detail),
        )
        self.events.append(event)
        return event


__all__ = ["ApiWatchdog", "WatchdogEvent", "WatchdogPolicyError", "WatchdogTimeoutError"]
