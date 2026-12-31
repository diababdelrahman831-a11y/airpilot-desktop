"""Unit tests for SafetyGate (DENY secrets/banks + HITL CONFIRM) and WTS Win+L SessionLockGuard."""

from __future__ import annotations

from airpilot_desktop.models import Rect, SafetyDecision, UiElement, WindowInfo
from airpilot_desktop.safety_gate import SafetyGate
from airpilot_desktop.screen_lock import (
    SessionLockGuard,
    WTS_SESSION_LOCK,
    WTS_SESSION_LOGOFF,
    WTS_SESSION_UNLOCK,
)


def _win(proc: str = "chrome.exe", title: str = "YouTube", url: str = "") -> WindowInfo:
    return WindowInfo(hwnd=101, title=title, process_name=proc, pid=4242, bounds=Rect(0, 0, 1920, 1080), url_hint=url)


def test_safety_gate_hard_denies_passwords_managers_banking_and_destructive_commands() -> None:
    gate = SafetyGate(confirm_handler=lambda _s, _v: True)

    pw_el = UiElement(1, "Edit", "Enter password", Rect(0, 0, 200, 40), editable=True, is_password=True)
    assert gate.evaluate("tap_and_type", window=_win(), target_element=pw_el, typed_text="abc").decision == SafetyDecision.DENY

    assert gate.evaluate("find_and_tap", window=_win("1password.exe", "1Password")).decision == SafetyDecision.DENY
    assert gate.evaluate("find_and_tap", window=_win("bitwarden.exe", "Bitwarden")).decision == SafetyDecision.DENY
    assert gate.evaluate("find_and_tap", window=_win("chrome.exe", "CIB Online Banking")).decision == SafetyDecision.DENY
    assert gate.evaluate("type_text", window=_win("notepad.exe", "Notes"), typed_text="rm -rf /").decision == SafetyDecision.DENY


def test_safety_gate_requires_hitl_confirm_and_fails_closed_when_unapproved() -> None:
    fail_closed_gate = SafetyGate(confirm_handler=None)

    for action, kwargs in [
        ("find_and_tap", {"window": _win("outlook.exe", "Inbox"), "target_label": "Send"}),
        ("find_and_tap", {"window": _win("chrome.exe", "WhatsApp"), "target_label": "إرسال"}),
        ("delete_file", {"window": _win("explorer.exe", "Documents"), "target_label": "Delete"}),
        ("run_command", {"window": _win("powershell.exe", "PowerShell"), "command_or_url": "Get-Process"}),
        ("type_text", {"window": _win("windowsterminal.exe", "Windows PowerShell"), "typed_text": "dir"}),
        ("open_settings", {"settings_section": "defender"}),
        ("open_settings", {"settings_section": "proxy"}),
        ("find_and_tap", {"window": _win("chrome.exe", "Checkout"), "target_label": "Pay Now"}),
    ]:
        verdict = fail_closed_gate.evaluate(action, **kwargs)
        assert verdict.decision == SafetyDecision.CONFIRM, f"Expected CONFIRM for {action} {kwargs}"
        allowed, err = fail_closed_gate.enforce(action, verdict)
        assert allowed is False
        assert "CONFIRMATION_REQUIRED" in err

    # With explicit user approval callback returning True, CONFIRM passes
    approvals: list[str] = []
    hitl_gate = SafetyGate(confirm_handler=lambda summary, _v: (approvals.append(summary) or True))
    v = hitl_gate.evaluate("open_settings", settings_section="firewall")
    assert v.decision == SafetyDecision.CONFIRM
    allowed, _ = hitl_gate.enforce("open firewall", v)
    assert allowed is True
    assert len(approvals) == 1

    # Safe actions are allowed immediately
    safe = fail_closed_gate.evaluate("open_settings", settings_section="wifi")
    assert safe.decision == SafetyDecision.ALLOW


def test_wts_session_lock_guard_cuts_media_immediately_on_win_l() -> None:
    events: list[bool] = []
    guard = SessionLockGuard(initially_locked=False)
    guard.subscribe(events.append)
    assert guard.media_allowed is True

    # Win+L triggers WTS_SESSION_LOCK -> instant 0-byte mic state
    guard.on_wts_event(WTS_SESSION_LOCK)
    assert guard.is_locked is True
    assert guard.media_allowed is False
    assert events == [True]

    # Duplicate lock event does not re-fire listeners
    guard.on_wts_event(WTS_SESSION_LOGOFF)
    assert events == [True]

    # Unlock restores media_allowed
    guard.on_wts_event(WTS_SESSION_UNLOCK)
    assert guard.is_locked is False
    assert guard.media_allowed is True
    assert events == [True, False]
