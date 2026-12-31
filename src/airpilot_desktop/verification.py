"""Post-action verification (early-exit await_stable) and strict anti-hallucination grounding."""

from __future__ import annotations

import re
import time
from typing import Callable, TypeVar

from airpilot_desktop.models import UiElement, UiSnapshot

T = TypeVar("T")

MAX_SUMMARY_CHARS = 400

_ACTION_REQUEST_HINT = re.compile(
    r"(?i)(?:\b(open|launch|tap|click|press|search|play|scroll|swipe|type|turn\s+on|turn\s+off|close|minimize|maximize)\b|"
    r"افتح|شغل|شغّل|اضغط|دوس|ابحث|دور|دوّر|اكتب|اقفل|قفل|صغر|كبر|انزل|اطلع|ادخل|غير|غيّر)"
)

_ACTION_CLAIM_HINT = re.compile(
    r"(?i)(?:\b(done|opened|i\s+opened|launched|tapped|clicked|playing\s+now|turned\s+on|turned\s+off|completed|sent)\b|"
    r"(?:^|[\s،.!?؟])(تم|فتحت|فتحته|اتفتح|شغلت|شغلته|شغّلت|شغّلته|اشتغل|عملتها|ضغطت|دست|بحثت|كتبت|بعت|اتبعت)(?:$|[\s،.!?؟]))"
)

_NEGATED_CLAIM_HINT = re.compile(
    r"(?i)(?:\b(not\s+installed|could\s+not|cannot|can't|unable|failed|not\s+found|not\s+visible|"
    r"not\s+confirmed|unconfirmed|didn't\s+play|did\s+not\s+play|blocked|denied|elevated)\b|"
    r"مش\s+موجود|غير\s+موجود|ليس\s+مثبت|غير\s+مثبت|ما\s*قدرتش|مقدرتش|فشل|غير\s+واضح|مش\s+ظاهر|"
    r"لم\s+يتم|ما\s*اشتغلش|مشتغلش|ما\s*اتفتحش|ما\s*فتحش|لم\s+يشتغل|لم\s+يفتح|غير\s+مؤكد|محجوب)"
)


def snapshot_changed(before: UiSnapshot | None, after: UiSnapshot) -> bool:
    if before is None:
        return True
    if after.window.hwnd != before.window.hwnd:
        return True
    if after.window.process_name.lower() != before.window.process_name.lower():
        return True
    if after.window.title != before.window.title:
        return True
    return bool(after.elements) and after.fingerprint() != before.fingerprint()


_APP_TITLE_HINTS: dict[str, tuple[str, ...]] = {
    "calculator": ("calculator", "الحاسبة", "الآلة الحاسبة", "rechner"),
    "notepad": ("notepad", "المفكرة", "editor"),
    "chrome": ("chrome", "google chrome"),
    "msedge": ("edge", "microsoft edge"),
    "mspaint": ("paint", "الرسام"),
    "code": ("visual studio code", "vs code"),
}


def proves_action(
    action_type: str,
    before: UiSnapshot | None,
    after: UiSnapshot,
    expected_process: str | None = None,
    expected_title_contains: str | None = None,
) -> bool:
    """Strictly verify whether `after` proves that `action_type` succeeded."""
    if after.window.uipi_blocked:
        return False
    if expected_process:
        exp = expected_process.lower()
        proc_l = after.window.process_name.lower()
        title_l = after.window.title.lower()
        title_hints = _APP_TITLE_HINTS.get(exp, (exp,))
        proc_match = exp in proc_l
        uwp_title_match = (
            ("applicationframehost" in proc_l or "calculator" in proc_l or proc_l != (before.window.process_name.lower() if before else ""))
            and any(h in title_l for h in title_hints)
        )
        if not (proc_match or uwp_title_match):
            return False
    if expected_title_contains:
        if expected_title_contains.lower() not in after.window.title.lower():
            return False
    if action_type == "open_app" and expected_process:
        return True
    if action_type == "open_settings":
        t_low = after.window.title.lower()
        return (
            "applicationframehost" in after.window.process_name.lower()
            or "settings" in t_low
            or "einstellungen" in t_low
            or "الإعدادات" in after.window.title
        )
    return snapshot_changed(before, after)


def await_stable(
    observe: Callable[[], T | None],
    timeout_ms: float = 2000.0,
    interval_ms: float = 80.0,
    sleep_fn: Callable[[float], None] = time.sleep,
    clock_fn: Callable[[], float] = time.perf_counter,
) -> T | None:
    """
    Early-exit stability wait: returns immediately after two consecutive equal non-None observations,
    instead of sleeping a fixed duration.
    """
    deadline = clock_fn() + (timeout_ms / 1000.0)
    last = observe()
    while clock_fn() < deadline:
        sleep_fn(interval_ms / 1000.0)
        nxt = observe()
        if nxt is not None and nxt == last:
            return nxt
        last = nxt
    return None


class ScreenGrounding:
    """Strict grounding utilities (parity with AirPilot Plus v1.2)."""

    @staticmethod
    def format_screen_summary(
        active_window: str,
        screenshot_fresh: bool,
        elements: tuple[UiElement, ...] | list[UiElement],
        max_chars: int = MAX_SUMMARY_CHARS,
    ) -> str:
        header = f"win={active_window or 'unknown'} img={'fresh' if screenshot_fresh else 'stale'}"
        if max_chars <= len(header):
            return header[:max_chars]

        seen: set[str] = set()
        parts = [header]
        cur_len = len(header)
        added = 0
        for el in elements:
            if el.is_password:
                continue
            raw = " ".join(el.label.split()).strip()
            if not raw or raw in seen:
                continue
            seen.add(raw)
            item = (raw[:47] + "…") if len(raw) > 48 else raw
            sep = " | " if added == 0 else "; "
            if cur_len + len(sep) + len(item) > max_chars:
                break
            parts.append(sep + item)
            cur_len += len(sep) + len(item)
            added += 1

        if added == 0 and cur_len + 14 <= max_chars:
            parts.append(" | (no labels)")
        return "".join(parts)

    @staticmethod
    def is_action_claim_without_tool(
        user_utterance: str,
        assistant_text: str,
        turn_had_tool_call: bool,
    ) -> bool:
        if turn_had_tool_call or not user_utterance.strip() or not assistant_text.strip():
            return False
        if not _ACTION_REQUEST_HINT.search(user_utterance):
            return False
        if _NEGATED_CLAIM_HINT.search(assistant_text):
            return False
        return bool(_ACTION_CLAIM_HINT.search(assistant_text))

    @staticmethod
    def is_unverified_tool_action_claim(
        assistant_text: str,
        turn_had_tool_call: bool,
        last_tool_verified: bool,
    ) -> bool:
        if not turn_had_tool_call or last_tool_verified or not assistant_text.strip():
            return False
        if _NEGATED_CLAIM_HINT.search(assistant_text):
            return False
        return bool(_ACTION_CLAIM_HINT.search(assistant_text))
