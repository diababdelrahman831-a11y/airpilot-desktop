"""Shared domain models for AirPilot Desktop."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


@dataclass(frozen=True)
class Rect:
    left: int
    top: int
    right: int
    bottom: int

    @property
    def width(self) -> int:
        return max(0, self.right - self.left)

    @property
    def height(self) -> int:
        return max(0, self.bottom - self.top)

    @property
    def center_x(self) -> int:
        return self.left + self.width // 2

    @property
    def center_y(self) -> int:
        return self.top + self.height // 2

    def contains(self, x: int, y: int) -> bool:
        return self.left <= x <= self.right and self.top <= y <= self.bottom


@dataclass(frozen=True)
class UiElement:
    id: int
    control_type: str
    name: str
    bounds: Rect
    automation_id: str = ""
    class_name: str = ""
    clickable: bool = False
    editable: bool = False
    focused: bool = False
    is_password: bool = False
    enabled: bool = True

    @property
    def label(self) -> str:
        return self.name.strip() or self.automation_id.strip()


@dataclass(frozen=True)
class WindowInfo:
    hwnd: int
    title: str
    process_name: str
    pid: int
    bounds: Rect
    elevated: bool = False
    uipi_blocked: bool = False
    url_hint: str = ""


@dataclass(frozen=True)
class UiSnapshot:
    window: WindowInfo
    elements: tuple[UiElement, ...]
    captured_at_ms: int
    elapsed_ms: float
    timed_out: bool = False

    def fingerprint(self) -> str:
        head = "|".join(f"{e.control_type}:{e.label[:24]}:{e.bounds.left},{e.bounds.top}" for e in self.elements[:20])
        return f"{self.window.process_name.lower()}#{self.window.hwnd}#{self.window.title[:48]}#{len(self.elements)}#{head}"


@dataclass(frozen=True)
class CapturedFrame:
    image_bytes: bytes
    mime_type: str
    width: int
    height: int
    monitor_bounds: Rect
    timestamp_ms: int
    visual_hash: int


class SafetyDecision(str, Enum):
    ALLOW = "ALLOW"
    CONFIRM = "CONFIRM"
    DENY = "DENY"


@dataclass(frozen=True)
class SafetyVerdict:
    decision: SafetyDecision
    reason: str
    category: str = "general"


class ActionStatus(str, Enum):
    VERIFIED_OK = "VERIFIED_OK"
    FAILED_UNVERIFIED = "FAILED_UNVERIFIED"


@dataclass
class ActionResult:
    ok: bool
    verified: bool
    detail: str
    reason: str = ""
    mutates_screen: bool = True
    screen_changed: bool = False
    screenshot_fresh: bool = False
    active_window: str = "unknown"
    active_title: str = ""
    screen_summary: str = ""
    visible_elements_count: int = 0
    uia_elapsed_ms: float = 0.0
    ui_elements: list[dict[str, Any]] = field(default_factory=list)

    @property
    def status(self) -> ActionStatus:
        return ActionStatus.VERIFIED_OK if (self.ok and self.verified) else ActionStatus.FAILED_UNVERIFIED

    def to_tool_response(self) -> dict[str, Any]:
        failed = not (self.ok and self.verified)
        trimmed_elements = self.ui_elements[:8] if failed else self.ui_elements[:30]
        screen_state = "loading_or_minimal_ui" if self.visible_elements_count <= 2 else "ready"
        if failed:
            payload: dict[str, Any] = {
                "status": ActionStatus.FAILED_UNVERIFIED.value,
                "ok": self.ok,
                "verified": False,
                "do_not_claim_success": True,
                "reason": self.reason or "VERIFICATION_FAILED",
                "failure_reason": self.detail,
                "instruction": (
                    "ACTION FAILED OR UNVERIFIED. Do NOT claim success or say تم / فتحته / شغلته / Done. "
                    "Report the exact failure honestly."
                ),
            }
            if not self.ok:
                payload["error"] = self.detail
        else:
            payload = {
                "status": ActionStatus.VERIFIED_OK.value,
                "ok": True,
                "verified": True,
                "detail": self.detail,
            }
        payload.update(
            {
                "screenshot_fresh": self.screenshot_fresh,
                "active_window": self.active_window,
                "active_title": self.active_title,
                "screen_changed": self.screen_changed,
                "screen_summary": self.screen_summary,
                "visible_elements_count": self.visible_elements_count,
                "uia_elapsed_ms": round(self.uia_elapsed_ms, 2),
                "screen_state": screen_state,
                "ui_elements": trimmed_elements,
            }
        )
        if not self.screenshot_fresh and self.mutates_screen:
            payload["grounding_note"] = "No fresh screenshot captured; rely ONLY on screen_summary and ui_elements."
        elif self.visible_elements_count <= 2:
            payload["grounding_note"] = "Window is still loading or minimal; do NOT guess unseen content."
        return payload
