"""Phase 1 (v0.1) local smoke-test CLI: tests DPI, mss, UIA (<=400ms), SafetyGate, UIPI, WTS lock, and Executor."""

from __future__ import annotations

import json
import time

from airpilot_desktop.audio_policy import HalfDuplexGate, resample_pcm16
from airpilot_desktop.dpi import init_dpi_context
from airpilot_desktop.executor import WindowsExecutor
from airpilot_desktop.models import Rect, UiElement, WindowInfo
from airpilot_desktop.safety_gate import SafetyGate
from airpilot_desktop.screen_lock import WtsSessionLockMonitor


def main() -> None:
    dpi = init_dpi_context()
    lock_monitor = WtsSessionLockMonitor()
    wts_registered = lock_monitor.start()

    try:
        executor = WindowsExecutor(lock_guard=lock_monitor.guard)

        # 1. Live mss + UIA read_screen on the real active Windows 11 foreground window
        t0 = time.perf_counter()
        read_res = executor.execute("read_screen")
        read_ms = round((time.perf_counter() - t0) * 1000.0, 1)
        frame = executor.screen.latest_frame

        # 1b. Live UIA extraction check on Windows Taskbar (Shell_TrayWnd) without stealing focus
        import ctypes
        from airpilot_desktop.uia_engine import _ComUiaNode, walk_tree_bounded
        tray_hwnd = int(ctypes.windll.user32.FindWindowW("Shell_TrayWnd", None) or 0)
        tray_elements = []
        tray_ms = 0.0
        tray_timed_out = False
        if tray_hwnd and executor.uia._uia is not None:
            t_tray = time.perf_counter()
            tray_root = executor.uia._uia.ElementFromHandle(tray_hwnd)
            if tray_root is not None:
                tray_elements, tray_ms, tray_timed_out = walk_tree_bounded(
                    _ComUiaNode(tray_root, executor.uia._walker, t_tray + 0.4),
                    timeout_ms=400.0,
                )

        # 1c. Live executor grounding + HITL checks (zero side effects)
        missing_res = executor.execute("find_and_tap", {"label": "NonExistentButton404"}).to_tool_response()
        sensitive_res = executor.execute("open_settings", {"section": "defender"}).to_tool_response()

        # 2. Live SafetyGate checks (zero side effects)
        gate = SafetyGate(confirm_handler=None)  # fail-closed HITL
        pw_el = UiElement(1, "Edit", "Password", Rect(0, 0, 200, 40), editable=True, is_password=True)
        pw_verdict = gate.evaluate("tap_and_type", target_element=pw_el, typed_text="x")
        bank_win = WindowInfo(1, "CIB Online Banking - Google Chrome", "chrome.exe", 999, Rect(0, 0, 1920, 1080))
        bank_verdict = gate.evaluate("find_and_tap", window=bank_win, target_label="Transfer")
        send_verdict = gate.evaluate("find_and_tap", target_label="Send Email")
        send_allowed, send_err = gate.enforce("Send Email", send_verdict)
        del_verdict = gate.evaluate("delete_file", target_label="report.docx")
        del_allowed, del_err = gate.enforce("Delete file", del_verdict)

        # 3. Audio policy sanity check (48kHz -> 16kHz + speaker vs headset gate)
        pcm48 = b"\x00\x01" * 960  # 20ms at 48kHz
        pcm16 = resample_pcm16(pcm48, 48_000, 16_000)
        audio_gate = HalfDuplexGate("Speakers (Realtek(R) Audio)", tail_ms=400.0)
        speaker_gate_on = audio_gate.gate_enabled
        audio_gate.set_output_device("Headset (WH-1000XM4 Hands-Free)")
        headset_gate_on = audio_gate.gate_enabled

        report = {
            "dpi": {
                "awareness_enabled": dpi.awareness_enabled,
                "mode": dpi.mode,
                "scale_factor": dpi.scale_factor,
                "virtual_bounds": [
                    dpi.virtual_bounds.left,
                    dpi.virtual_bounds.top,
                    dpi.virtual_bounds.right,
                    dpi.virtual_bounds.bottom,
                ],
            },
            "wts_lock_monitor": {
                "registered": wts_registered,
                "currently_locked": lock_monitor.guard.is_locked,
            },
            "live_read_screen": {
                "status": read_res.status.value,
                "verified": read_res.verified,
                "screenshot_fresh": read_res.screenshot_fresh,
                "frame_bytes": len(frame.image_bytes) if frame else 0,
                "frame_dims": [frame.width, frame.height] if frame else [0, 0],
                "frame_mime": frame.mime_type if frame else "",
                "active_window": read_res.active_window,
                "active_title": read_res.active_title,
                "visible_elements_count": read_res.visible_elements_count,
                "screen_summary_len": len(read_res.screen_summary),
                "screen_summary": read_res.screen_summary,
                "total_ms": read_ms,
                "detail": read_res.detail,
            },
            "live_uia_taskbar_probe": {
                "elements_found": len(tray_elements),
                "elapsed_ms": round(tray_ms, 1),
                "timed_out": tray_timed_out,
                "sample_elements": [
                    {
                        "id": e.id,
                        "type": e.control_type,
                        "label": e.label,
                        "bounds": [e.bounds.left, e.bounds.top, e.bounds.right, e.bounds.bottom],
                    }
                    for e in tray_elements[:5]
                ],
            },
            "live_executor_checks": {
                "missing_button_trap": {
                    "status": missing_res["status"],
                    "verified": missing_res["verified"],
                    "do_not_claim_success": missing_res["do_not_claim_success"],
                    "reason": missing_res["reason"],
                },
                "sensitive_setting_hitl": {
                    "status": sensitive_res["status"],
                    "verified": sensitive_res["verified"],
                    "do_not_claim_success": sensitive_res["do_not_claim_success"],
                    "reason": sensitive_res["reason"],
                    "failure_reason": sensitive_res["failure_reason"],
                },
            },
            "safety_gate": {
                "is_password": pw_verdict.decision.value,
                "banking_window": bank_verdict.decision.value,
                "external_send": {"decision": send_verdict.decision.value, "allowed_without_hitl": send_allowed, "msg": send_err},
                "file_delete": {"decision": del_verdict.decision.value, "allowed_without_hitl": del_allowed, "msg": del_err},
            },
            "audio_policy": {
                "resample_48k_to_16k_bytes": {"in": len(pcm48), "out": len(pcm16)},
                "speaker_half_duplex_enabled": speaker_gate_on,
                "headset_half_duplex_enabled": headset_gate_on,
            },
        }
        print(json.dumps(report, ensure_ascii=False, indent=2))
    finally:
        lock_monitor.stop()


if __name__ == "__main__":
    main()
