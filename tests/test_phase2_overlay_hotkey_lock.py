"""Win32 live tests for WS_EX_NOACTIVATE floating pill (no focus steal), RegisterHotKey Kill Switch, and WTS Lock Monitor."""

from __future__ import annotations

import ctypes
import sys
import time

import pytest

from airpilot_desktop.overlay_ui import FloatingPillOverlay, GlobalHotKeyListener
from airpilot_desktop.screen_lock import WtsSessionLockMonitor


@pytest.mark.skipif(sys.platform != "win32", reason="Windows-only Win32 integration check")
def test_global_hotkey_register_and_unregister() -> None:
    triggered: list[float] = []
    # Use a distinct hotkey ID so it cleanly registers and unregisters
    listener = GlobalHotKeyListener(on_trigger=triggered.append, hotkey_id=42)
    try:
        assert listener.start() is True
        assert listener.registered is True
    finally:
        listener.stop()
        assert listener.registered is False


@pytest.mark.skipif(sys.platform != "win32", reason="Windows-only Win32 integration check")
def test_floating_pill_applies_ws_ex_noactivate_and_does_not_steal_focus() -> None:
    fg_before = int(ctypes.windll.user32.GetForegroundWindow() or 0)
    pill = FloatingPillOverlay(on_stop=lambda _s, _t: None)
    try:
        assert pill.start() is True
        pill.set_status("Listening", "#22d3ee")
        pill.set_audio_badge("Speaker 400ms")
        time.sleep(0.12)
        fg_after = int(ctypes.windll.user32.GetForegroundWindow() or 0)
        assert pill.hwnd != 0
        assert pill.noactivate_applied is True
        # The pill itself MUST NOT become the foreground window
        assert fg_after != pill.hwnd
        if fg_before:
            assert fg_after == fg_before
    finally:
        pill.close()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows-only Win32 integration check")
def test_wts_session_lock_monitor_registers_cleanly() -> None:
    mon = WtsSessionLockMonitor()
    try:
        assert mon.start() is True
        assert mon.registered is True
    finally:
        mon.stop()
        assert mon.registered is False
