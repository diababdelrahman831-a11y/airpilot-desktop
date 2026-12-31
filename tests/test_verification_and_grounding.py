"""Unit tests for early-exit await_stable, 400-char screen summary, grounding detectors, and fresh-frame gating."""

from __future__ import annotations

from airpilot_desktop.models import CapturedFrame, Rect, UiElement
from airpilot_desktop.screen_engine import ScreenEngine
from airpilot_desktop.verification import MAX_SUMMARY_CHARS, ScreenGrounding, await_stable


def test_await_stable_exits_early_on_two_consistent_readings() -> None:
    now = [0.0]
    samples = [None, "chrome:YouTube", "chrome:YouTube"]
    idx = [0]

    def observe() -> str | None:
        v = samples[min(idx[0], len(samples) - 1)]
        idx[0] += 1
        return v

    def fake_sleep(sec: float) -> None:
        now[0] += sec

    result = await_stable(observe, timeout_ms=2000.0, interval_ms=50.0, sleep_fn=fake_sleep, clock_fn=lambda: now[0])
    assert result == "chrome:YouTube"
    # Exited in 100ms instead of burning full 2000ms
    assert now[0] < 0.25


def test_screen_summary_strict_400_char_cap_and_password_omission() -> None:
    els = [
        UiElement(1, "Edit", "Secret123", Rect(0, 0, 100, 30), is_password=True),
        *[
            UiElement(i + 2, "Button", f"Long descriptive button label number {i} on Windows", Rect(0, 0, 100, 30))
            for i in range(40)
        ],
    ]
    summary = ScreenGrounding.format_screen_summary("chrome.exe", screenshot_fresh=True, elements=els)
    assert summary.startswith("win=chrome.exe img=fresh | ")
    assert len(summary) <= MAX_SUMMARY_CHARS
    assert "Secret123" not in summary


def test_grounding_catches_no_tool_and_unverified_tool_claims_but_allows_honest_failure() -> None:
    assert ScreenGrounding.is_action_claim_without_tool("افتح كروم", "تم فتحته دلوقتي", turn_had_tool_call=False) is True
    assert ScreenGrounding.is_action_claim_without_tool("افتح كروم", "تم فتحته دلوقتي", turn_had_tool_call=True) is False
    assert ScreenGrounding.is_action_claim_without_tool("افتح تطبيق وهمي", "التطبيق غير موجود", turn_had_tool_call=False) is False

    assert ScreenGrounding.is_unverified_tool_action_claim("تم تشغيل الفيديو", turn_had_tool_call=True, last_tool_verified=False) is True
    assert ScreenGrounding.is_unverified_tool_action_claim("تم تشغيل الفيديو", turn_had_tool_call=True, last_tool_verified=True) is False
    assert ScreenGrounding.is_unverified_tool_action_claim("الفيديو ما اشتغلش، غير مؤكد", turn_had_tool_call=True, last_tool_verified=False) is False


def test_screen_engine_never_returns_stale_frame_and_deduplicates_unchanged_frames() -> None:
    engine = ScreenEngine()
    assert engine.image_format == "JPEG"
    stale = CapturedFrame(b"\xff\xd8old", "image/jpeg", 640, 360, Rect(0, 0, 1920, 1080), timestamp_ms=1000, visual_hash=0b1010)
    engine._latest = stale
    engine.capture = lambda monitor_index=1: stale  # type: ignore[method-assign]

    # Must return None when only a stale frame (< after_ms) exists
    assert engine.capture_fresh_frame(after_ms=2000, timeout_ms=40) is None

    # Deduplication sends first frame, suppresses identical frame, sends on UI change or force=True
    assert engine.should_send_frame(stale, ui_fingerprint="fp1", force=False) is True
    assert engine.should_send_frame(stale, ui_fingerprint="fp1", force=False) is False
    assert engine.should_send_frame(stale, ui_fingerprint="fp2", force=False) is True
    assert engine.should_send_frame(stale, ui_fingerprint="fp2", force=True) is True


def test_screen_engine_default_capture_outputs_valid_jpeg() -> None:
    engine = ScreenEngine()
    frame = engine.capture()
    assert frame is not None
    assert frame.mime_type == "image/jpeg"
    assert frame.image_bytes.startswith(b"\xff\xd8")
