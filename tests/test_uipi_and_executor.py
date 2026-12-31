"""Unit tests for UIPI elevation blocking (ELEVATED_WINDOW_BLOCKED) and WindowsExecutor verification contracts."""

from __future__ import annotations

import os
import sys

from airpilot_desktop.executor import WindowsExecutor
from airpilot_desktop.models import ActionStatus, CapturedFrame, Rect, UiElement, UiSnapshot, WindowInfo
from airpilot_desktop.safety_gate import SafetyGate
from airpilot_desktop.screen_lock import SessionLockGuard, WTS_SESSION_LOCK
from airpilot_desktop.uipi import ELEVATED_WINDOW_BLOCKED, check_pid_elevation, is_current_process_elevated


class _StubUia:
    def __init__(self, snapshots: list[UiSnapshot]) -> None:
        self._snaps = list(snapshots)
        self._idx = 0

    def extract_active_window(self) -> UiSnapshot:
        snap = self._snaps[min(self._idx, len(self._snaps) - 1)]
        self._idx += 1
        return snap


class _StubScreen:
    def __init__(self, return_frame: bool = True) -> None:
        self._return = return_frame

    def capture_fresh_frame(self, after_ms: int, timeout_ms: int = 250, monitor_index: int = 1) -> CapturedFrame | None:
        if not self._return:
            return None
        return CapturedFrame(b"webp", "image/webp", 1280, 720, Rect(0, 0, 1920, 1080), after_ms + 5, 12345)


class _StubDriver:
    def __init__(self) -> None:
        self.clicks: list[tuple[int, int]] = []
        self.launched: list[str] = []
        self.uris: list[str] = []

    def click(self, physical_x: int, physical_y: int, virtual_bounds: Rect) -> bool:
        self.clicks.append((physical_x, physical_y))
        return True

    def scroll(self, delta: int) -> bool:
        return True

    def type_unicode(self, text: str, press_enter: bool = False) -> bool:
        return True

    def launch_app(self, command: str) -> bool:
        self.launched.append(command)
        return True

    def open_uri(self, uri: str) -> bool:
        self.uris.append(uri)
        return True


def _snap(
    hwnd: int = 1,
    proc: str = "notepad.exe",
    title: str = "Untitled - Notepad",
    elements: tuple[UiElement, ...] = (),
    uipi_blocked: bool = False,
) -> UiSnapshot:
    win = WindowInfo(
        hwnd=hwnd,
        title=title,
        process_name=proc,
        pid=1234,
        bounds=Rect(0, 0, 1200, 800),
        elevated=uipi_blocked,
        uipi_blocked=uipi_blocked,
    )
    return UiSnapshot(window=win, elements=elements, captured_at_ms=1000, elapsed_ms=12.0)


def test_elevated_admin_window_returns_failed_unverified_with_uipi_reason() -> None:
    elevated = _snap(proc="Taskmgr.exe", title="Task Manager", uipi_blocked=True)
    driver = _StubDriver()
    ex = WindowsExecutor(
        uia=_StubUia([elevated]),
        screen=_StubScreen(),
        safety=SafetyGate(),
        lock_guard=SessionLockGuard(initially_locked=False),
        driver=driver,
        verify_timeout_ms=200.0,
        verify_interval_ms=10.0,
    )
    res = ex.execute("find_and_tap", {"label": "End task"})
    payload = res.to_tool_response()

    assert res.status == ActionStatus.FAILED_UNVERIFIED
    assert payload["status"] == "FAILED_UNVERIFIED"
    assert payload["verified"] is False
    assert payload["do_not_claim_success"] is True
    assert payload["reason"] == ELEVATED_WINDOW_BLOCKED
    assert driver.clicks == []  # Never silently attempted input


def test_locked_workstation_refuses_actions_immediately() -> None:
    guard = SessionLockGuard(initially_locked=False)
    guard.on_wts_event(WTS_SESSION_LOCK)
    driver = _StubDriver()
    ex = WindowsExecutor(
        uia=_StubUia([_snap()]),
        screen=_StubScreen(),
        safety=SafetyGate(),
        lock_guard=guard,
        driver=driver,
    )
    res = ex.execute("open_app", {"query": "notepad"})
    payload = res.to_tool_response()
    assert payload["status"] == "FAILED_UNVERIFIED"
    assert payload["reason"] == "SCREEN_LOCKED"
    assert driver.launched == []


def test_verified_open_app_and_failed_response_trims_ui_elements() -> None:
    before = _snap(hwnd=1, proc="explorer.exe", title="Desktop")
    many_els = tuple(UiElement(i, "Button", f"Btn {i}", Rect(0, i * 20, 100, i * 20 + 18), clickable=True) for i in range(1, 25))
    after = _snap(hwnd=2, proc="notepad.exe", title="Untitled - Notepad", elements=many_els)
    driver = _StubDriver()

    ex = WindowsExecutor(
        uia=_StubUia([before, after, after]),
        screen=_StubScreen(),
        safety=SafetyGate(),
        lock_guard=SessionLockGuard(initially_locked=False),
        driver=driver,
        verify_timeout_ms=200.0,
        verify_interval_ms=10.0,
    )
    ok_res = ex.execute("open_app", {"query": "المفكرة"})
    ok_payload = ok_res.to_tool_response()
    assert ok_payload["status"] == "VERIFIED_OK"
    assert ok_payload["verified"] is True
    assert ok_payload["screenshot_fresh"] is True
    assert driver.launched == ["notepad.exe"]

    # Missing element returns FAILED_UNVERIFIED and trims ui_elements to <= 8
    ex_fail = WindowsExecutor(
        uia=_StubUia([after]),
        screen=_StubScreen(),
        safety=SafetyGate(),
        lock_guard=SessionLockGuard(initially_locked=False),
        driver=driver,
    )
    fail_res = ex_fail.execute("find_and_tap", {"label": "NonExistentButton404"})
    fail_payload = fail_res.to_tool_response()
    assert fail_payload["status"] == "FAILED_UNVERIFIED"
    assert fail_payload["do_not_claim_success"] is True
    assert len(fail_payload["ui_elements"]) <= 8


def test_real_win32_current_pid_elevation_query_is_64bit_safe() -> None:
    if sys.platform != "win32":
        return
    self_elev = is_current_process_elevated()
    check = check_pid_elevation(os.getpid(), self_elevated=self_elev)
    assert check.pid == os.getpid()
    assert check.blocked is False
