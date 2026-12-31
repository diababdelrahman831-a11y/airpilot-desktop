"""Local Windows 11 action executor with DPI-unified input, UIPI guard, lock guard, SafetyGate, and verification."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import os
import subprocess
import sys
import time
import urllib.parse
from typing import Any, Callable, Protocol
import webbrowser

from airpilot_desktop.dpi import CoordinateMapper, get_scale_factor_for_hwnd, get_virtual_screen_bounds, init_dpi_context
from airpilot_desktop.models import ActionResult, CapturedFrame, Rect, UiElement, UiSnapshot
from airpilot_desktop.safety_gate import SafetyGate
from airpilot_desktop.screen_engine import ScreenEngine
from airpilot_desktop.screen_lock import SessionLockGuard, is_workstation_locked_sync
from airpilot_desktop.uia_engine import UiaEngine
from airpilot_desktop.uipi import ELEVATED_WINDOW_BLOCKED, check_hwnd_elevation
from airpilot_desktop.verification import ScreenGrounding, _APP_TITLE_HINTS, await_stable, proves_action, snapshot_changed

_APP_ALIASES: dict[str, tuple[str, str]] = {
    # alias -> (command/executable, expected_process_substring)
    "notepad": ("notepad.exe", "notepad"),
    "المفكرة": ("notepad.exe", "notepad"),
    "calculator": ("calc.exe", "calculator"),
    "calc": ("calc.exe", "calculator"),
    "الحاسبة": ("calc.exe", "calculator"),
    "الآلة الحاسبة": ("calc.exe", "calculator"),
    "chrome": ("chrome", "chrome"),
    "كروم": ("chrome", "chrome"),
    "edge": ("msedge", "msedge"),
    "إيدج": ("msedge", "msedge"),
    "explorer": ("explorer.exe", "explorer"),
    "الملفات": ("explorer.exe", "explorer"),
    "paint": ("mspaint.exe", "mspaint"),
    "الرسام": ("mspaint.exe", "mspaint"),
    "code": ("code", "code"),
    "vscode": ("code", "code"),
    "vs code": ("code", "code"),
}

_SETTINGS_URIS: dict[str, str] = {
    "settings": "ms-settings:",
    "الإعدادات": "ms-settings:",
    "wifi": "ms-settings:network-wifi",
    "واي فاي": "ms-settings:network-wifi",
    "bluetooth": "ms-settings:bluetooth",
    "بلوتوث": "ms-settings:bluetooth",
    "display": "ms-settings:display",
    "الشاشة": "ms-settings:display",
    "sound": "ms-settings:sound",
    "الصوت": "ms-settings:sound",
    "battery": "ms-settings:powersleep",
    "البطارية": "ms-settings:powersleep",
    "apps": "ms-settings:appsfeatures",
    "التطبيقات": "ms-settings:appsfeatures",
    "notifications": "ms-settings:notifications",
    "الإشعارات": "ms-settings:notifications",
    "privacy": "ms-settings:privacy",
    "الخصوصية": "ms-settings:privacy",
    "defender": "ms-settings:windowsdefender",
    "security": "ms-settings:windowsdefender",
    "firewall": "ms-settings:windowsdefender",
    "accounts": "ms-settings:yourinfo",
    "proxy": "ms-settings:network-proxy",
    "vpn": "ms-settings:network-vpn",
    "windowsupdate": "ms-settings:windowsupdate",
}


class InputDriver(Protocol):
    def click(self, physical_x: int, physical_y: int, virtual_bounds: Rect) -> bool: ...
    def scroll(self, delta: int) -> bool: ...
    def type_unicode(self, text: str, press_enter: bool = False) -> bool: ...
    def launch_app(self, command: str) -> bool: ...
    def open_uri(self, uri: str) -> bool: ...


# Win32 SendInput structures for DPI-accurate physical clicks & unicode typing
INPUT_MOUSE = 0
INPUT_KEYBOARD = 1
MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_WHEEL = 0x0800
MOUSEEVENTF_ABSOLUTE = 0x8000
MOUSEEVENTF_VIRTUALDESK = 0x4000
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004
VK_RETURN = 0x0D


class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [("mi", _MOUSEINPUT), ("ki", _KEYBDINPUT)]


class _INPUT(ctypes.Structure):
    _fields_ = [("type", wintypes.DWORD), ("u", _INPUT_UNION)]


class Win32InputDriver:
    """Native Win32 SendInput driver using Per-Monitor DPI v2 physical coordinates."""

    def click(self, physical_x: int, physical_y: int, virtual_bounds: Rect) -> bool:
        if sys.platform != "win32":
            return False
        mapper = CoordinateMapper(virtual_bounds, virtual_bounds=virtual_bounds)
        ax, ay = mapper.physical_to_sendinput_abs(physical_x, physical_y)
        move = _INPUT(
            type=INPUT_MOUSE,
            u=_INPUT_UNION(mi=_MOUSEINPUT(ax, ay, 0, MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK, 0, 0)),
        )
        down = _INPUT(type=INPUT_MOUSE, u=_INPUT_UNION(mi=_MOUSEINPUT(0, 0, 0, MOUSEEVENTF_LEFTDOWN, 0, 0)))
        up = _INPUT(type=INPUT_MOUSE, u=_INPUT_UNION(mi=_MOUSEINPUT(0, 0, 0, MOUSEEVENTF_LEFTUP, 0, 0)))
        arr = (_INPUT * 3)(move, down, up)
        sent = ctypes.windll.user32.SendInput(3, ctypes.byref(arr), ctypes.sizeof(_INPUT))
        return sent == 3

    def scroll(self, delta: int) -> bool:
        if sys.platform != "win32":
            return False
        ev = _INPUT(type=INPUT_MOUSE, u=_INPUT_UNION(mi=_MOUSEINPUT(0, 0, delta & 0xFFFFFFFF, MOUSEEVENTF_WHEEL, 0, 0)))
        sent = ctypes.windll.user32.SendInput(1, ctypes.byref(ev), ctypes.sizeof(_INPUT))
        return sent == 1

    def type_unicode(self, text: str, press_enter: bool = False) -> bool:
        if sys.platform != "win32":
            return False
        events: list[_INPUT] = []
        for ch in text:
            code = ord(ch)
            events.append(_INPUT(type=INPUT_KEYBOARD, u=_INPUT_UNION(ki=_KEYBDINPUT(0, code, KEYEVENTF_UNICODE, 0, 0))))
            events.append(
                _INPUT(type=INPUT_KEYBOARD, u=_INPUT_UNION(ki=_KEYBDINPUT(0, code, KEYEVENTF_UNICODE | KEYEVENTF_KEYUP, 0, 0)))
            )
        if press_enter:
            events.append(_INPUT(type=INPUT_KEYBOARD, u=_INPUT_UNION(ki=_KEYBDINPUT(VK_RETURN, 0, 0, 0, 0))))
            events.append(_INPUT(type=INPUT_KEYBOARD, u=_INPUT_UNION(ki=_KEYBDINPUT(VK_RETURN, 0, KEYEVENTF_KEYUP, 0, 0))))
        if not events:
            return True
        arr = (_INPUT * len(events))(*events)
        sent = ctypes.windll.user32.SendInput(len(events), ctypes.byref(arr), ctypes.sizeof(_INPUT))
        return sent == len(events)

    def launch_app(self, command: str) -> bool:
        try:
            if sys.platform == "win32":
                try:
                    ctypes.windll.user32.AllowSetForegroundWindow(0xFFFFFFFF)
                except Exception:
                    pass
            subprocess.Popen([command], shell=False)
            return True
        except FileNotFoundError:
            try:
                os.startfile(command)  # type: ignore[attr-defined]
                return True
            except Exception:
                return False
        except Exception:
            return False

    def open_uri(self, uri: str) -> bool:
        try:
            if sys.platform == "win32":
                try:
                    ctypes.windll.user32.AllowSetForegroundWindow(0xFFFFFFFF)
                except Exception:
                    pass
            if uri.startswith("ms-settings:"):
                os.startfile(uri)  # type: ignore[attr-defined]
                return True
            return bool(webbrowser.open(uri, new=2))
        except Exception:
            return False

    def focus_matching_window(
        self,
        expected_process: str | None = None,
        expected_title_contains: str | None = None,
        is_browser_uri: bool = False,
        is_settings: bool = False,
    ) -> bool:
        """
        Bring a newly launched top-level window past Windows 11 Foreground Lock when the voice agent
        runs in a background process. Strictly skips elevated (UIPI) windows.
        """
        if sys.platform != "win32":
            return False
        import psutil

        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        fg_hwnd = int(user32.GetForegroundWindow() or 0)
        matched_hwnd = 0
        browser_procs = {"chrome.exe", "msedge.exe", "firefox.exe", "brave.exe", "opera.exe"}
        title_hints = _APP_TITLE_HINTS.get((expected_process or "").lower(), ((expected_process or "").lower(),)) if expected_process else ()

        WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

        def _enum_cb(hwnd: int, _lparam: int) -> bool:
            nonlocal matched_hwnd
            if not user32.IsWindowVisible(wintypes.HWND(hwnd)):
                return True
            length = int(user32.GetWindowTextLengthW(wintypes.HWND(hwnd)))
            if length <= 0:
                return True
            buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(wintypes.HWND(hwnd), buf, len(buf))
            title = buf.value.strip()
            title_l = title.lower()

            pid_val = wintypes.DWORD(0)
            user32.GetWindowThreadProcessId(wintypes.HWND(hwnd), ctypes.byref(pid_val))
            pid = int(pid_val.value)
            if pid <= 0:
                return True
            try:
                proc_l = psutil.Process(pid).name().lower()
            except Exception:
                return True

            if is_settings:
                ok = (
                    "systemsettings" in proc_l
                    or ("applicationframehost" in proc_l and any(k in title_l for k in ("settings", "einstellungen", "الإعدادات")))
                )
            elif is_browser_uri:
                ok = proc_l in browser_procs and (
                    not expected_title_contains or expected_title_contains.lower() in title_l
                )
            elif expected_process:
                exp = expected_process.lower()
                ok = (exp in proc_l) or any(h and h in title_l for h in title_hints)
            else:
                ok = False

            if ok:
                matched_hwnd = int(hwnd)
                return False
            return True

        cb = WNDENUMPROC(_enum_cb)
        user32.EnumWindows(cb, 0)
        if not matched_hwnd or matched_hwnd == fg_hwnd:
            return matched_hwnd == fg_hwnd and matched_hwnd != 0

        if check_hwnd_elevation(matched_hwnd).blocked:
            return False

        SW_RESTORE = 9
        SW_SHOW = 5
        fg_tid = int(user32.GetWindowThreadProcessId(wintypes.HWND(fg_hwnd), None) or 0) if fg_hwnd else 0
        target_tid = int(user32.GetWindowThreadProcessId(wintypes.HWND(matched_hwnd), None) or 0)
        cur_tid = int(kernel32.GetCurrentThreadId())

        attached_fg = False
        attached_tgt = False
        try:
            if fg_tid and fg_tid != cur_tid:
                attached_fg = bool(user32.AttachThreadInput(wintypes.DWORD(cur_tid), wintypes.DWORD(fg_tid), True))
            if target_tid and target_tid != cur_tid and target_tid != fg_tid:
                attached_tgt = bool(user32.AttachThreadInput(wintypes.DWORD(cur_tid), wintypes.DWORD(target_tid), True))
            if user32.IsIconic(wintypes.HWND(matched_hwnd)):
                user32.ShowWindow(wintypes.HWND(matched_hwnd), SW_RESTORE)
            else:
                user32.ShowWindow(wintypes.HWND(matched_hwnd), SW_SHOW)
            user32.BringWindowToTop(wintypes.HWND(matched_hwnd))
            user32.SetForegroundWindow(wintypes.HWND(matched_hwnd))
            return int(user32.GetForegroundWindow() or 0) == matched_hwnd
        except Exception:
            return False
        finally:
            if attached_tgt:
                user32.AttachThreadInput(wintypes.DWORD(cur_tid), wintypes.DWORD(target_tid), False)
            if attached_fg:
                user32.AttachThreadInput(wintypes.DWORD(cur_tid), wintypes.DWORD(fg_tid), False)


def find_best_element(query: str, elements: tuple[UiElement, ...] | list[UiElement]) -> UiElement | None:
    q = query.strip().lower()
    if not q:
        return None
    exact = [e for e in elements if e.label.lower() == q or e.automation_id.lower() == q]
    if exact:
        return next((e for e in exact if e.clickable or e.editable), exact[0])
    partial = [e for e in elements if q in e.label.lower() or q in e.automation_id.lower()]
    if partial:
        return next((e for e in partial if e.clickable or e.editable), partial[0])
    return None


class WindowsExecutor:
    """Executes verified desktop actions with strict UIPI, lock-screen, DPI, and HITL safety enforcement."""

    def __init__(
        self,
        uia: UiaEngine | None = None,
        screen: ScreenEngine | None = None,
        safety: SafetyGate | None = None,
        lock_guard: SessionLockGuard | None = None,
        driver: InputDriver | None = None,
        verify_timeout_ms: float = 2000.0,
        verify_interval_ms: float = 80.0,
    ) -> None:
        self.dpi = init_dpi_context()
        self.uia = uia or UiaEngine()
        self.screen = screen or ScreenEngine()
        self.safety = safety or SafetyGate()
        self.lock_guard = lock_guard or SessionLockGuard(initially_locked=is_workstation_locked_sync())
        self.driver = driver or Win32InputDriver()
        self.verify_timeout_ms = verify_timeout_ms
        self.verify_interval_ms = verify_interval_ms
        self._last_snapshot: UiSnapshot | None = None

    def _serialize_elements(self, elements: tuple[UiElement, ...]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for e in elements:
            out.append(
                {
                    "id": e.id,
                    "type": e.control_type,
                    "label": "[PASSWORD]" if e.is_password else e.label,
                    "clickable": e.clickable,
                    "editable": e.editable,
                    "bounds": [e.bounds.left, e.bounds.top, e.bounds.right, e.bounds.bottom],
                }
            )
        return out

    def _build_result(
        self,
        ok: bool,
        verified: bool,
        detail: str,
        reason: str = "",
        mutates_screen: bool = True,
        screen_changed: bool = False,
        snapshot: UiSnapshot | None = None,
        frame: CapturedFrame | None = None,
    ) -> ActionResult:
        snap = snapshot or self._last_snapshot
        active_win = snap.window.process_name if snap else "unknown"
        active_title = snap.window.title if snap else ""
        elements = snap.elements if snap else ()
        fresh = frame is not None
        summary = ScreenGrounding.format_screen_summary(active_win, fresh, elements)
        return ActionResult(
            ok=ok,
            verified=verified,
            detail=detail,
            reason=reason,
            mutates_screen=mutates_screen,
            screen_changed=screen_changed,
            screenshot_fresh=fresh,
            active_window=active_win,
            active_title=active_title,
            screen_summary=summary,
            visible_elements_count=len(elements),
            uia_elapsed_ms=snap.elapsed_ms if snap else 0.0,
            ui_elements=self._serialize_elements(elements),
        )

    def execute(self, action_type: str, args: dict[str, Any] | None = None) -> ActionResult:
        params = args or {}

        # 1. Hard Lock-Screen Check (Win+L)
        if self.lock_guard.is_locked:
            return self._build_result(
                ok=False,
                verified=False,
                detail="Workstation is locked (Win+L). Action refused.",
                reason="SCREEN_LOCKED",
                mutates_screen=False,
            )

        before = self.uia.extract_active_window()
        self._last_snapshot = before

        # 2. Hard UIPI Elevation Guard for UI-interacting actions
        ui_actions = {"find_and_tap", "tap_and_type", "tap_point", "type_text", "scroll", "press_hotkey"}
        if action_type in ui_actions and before.window.uipi_blocked:
            return self._build_result(
                ok=False,
                verified=False,
                detail=f"Cannot control elevated (Administrator) window '{before.window.title or before.window.process_name}'.",
                reason=ELEVATED_WINDOW_BLOCKED,
                mutates_screen=False,
                snapshot=before,
            )

        # 3. Read-only screen inspection
        if action_type == "read_screen":
            verdict = self.safety.evaluate("read_screen", window=before.window)
            allowed, err = self.safety.enforce("Read active screen", verdict)
            if not allowed:
                return self._build_result(ok=False, verified=False, detail=err, reason="SAFETY_BLOCKED", mutates_screen=False, snapshot=before)
            frame = self.screen.capture_fresh_frame(after_ms=int(time.time() * 1000) - 50, timeout_ms=250)
            return self._build_result(
                ok=True,
                verified=True,
                detail=f"Read window '{before.window.title}' ({len(before.elements)} elements, {before.elapsed_ms:.1f}ms, timed_out={before.timed_out})",
                mutates_screen=False,
                snapshot=before,
                frame=frame,
            )

        # Resolve target element if needed for SafetyGate evaluation
        target_el: UiElement | None = None
        target_label = str(params.get("label", ""))
        typed_text = str(params.get("text", ""))
        command_or_url = str(params.get("url", params.get("command", params.get("query", ""))))
        settings_section = str(params.get("section", ""))

        if action_type in {"find_and_tap", "tap_and_type"}:
            target_el = find_best_element(target_label, before.elements)
            if target_el is None:
                return self._build_result(
                    ok=False,
                    verified=False,
                    detail=f"No visible UI element matching '{target_label}' in active window.",
                    reason="ELEMENT_NOT_FOUND",
                    mutates_screen=False,
                    snapshot=before,
                )
        elif action_type == "tap_point":
            vb = get_virtual_screen_bounds()
            scale = get_scale_factor_for_hwnd(before.window.hwnd)
            mapper = CoordinateMapper(vb, virtual_bounds=vb, scale_factor=scale)
            px, py = mapper.norm1000_to_physical(float(params.get("x", 0)), float(params.get("y", 0)))
            target_el = next((e for e in before.elements if e.bounds.contains(px, py)), None)

        # 4. SafetyGate + HITL Enforcement
        verdict = self.safety.evaluate(
            action_type=action_type,
            window=before.window,
            target_element=target_el,
            target_label=target_label,
            typed_text=typed_text,
            command_or_url=command_or_url,
            settings_section=settings_section,
        )
        allowed, err = self.safety.enforce(f"{action_type}({params})", verdict)
        if not allowed:
            return self._build_result(
                ok=False,
                verified=False,
                detail=err,
                reason="SAFETY_BLOCKED" if verdict.decision.value == "DENY" else "CONFIRMATION_REQUIRED",
                mutates_screen=False,
                snapshot=before,
            )

        # 5. Dispatch Action
        dispatched_at_ms = int(time.time() * 1000)
        expected_proc: str | None = None
        expected_title: str | None = None
        ok = False
        detail = ""

        if action_type == "open_app":
            query = str(params.get("query", "")).strip()
            cmd, expected_proc = _APP_ALIASES.get(query.lower(), (query, query.lower().removesuffix(".exe")))
            ok = self.driver.launch_app(cmd)
            detail = f"Launched '{query}'" if ok else f"Could not launch app '{query}'"
        elif action_type == "open_settings":
            sec = settings_section.strip().lower() or "settings"
            uri = _SETTINGS_URIS.get(sec)
            if not uri:
                return self._build_result(
                    ok=False,
                    verified=False,
                    detail=f"Unsupported settings section '{sec}'.",
                    reason="UNSUPPORTED_SETTING",
                    mutates_screen=False,
                    snapshot=before,
                )
            ok = self.driver.open_uri(uri)
            detail = f"Opened Windows Settings ({sec})" if ok else f"Failed to open Settings ({sec})"
        elif action_type == "open_url":
            url = str(params.get("url", "")).strip()
            parsed = urllib.parse.urlparse(url)
            if parsed.scheme not in {"http", "https"} or not parsed.netloc:
                return self._build_result(
                    ok=False,
                    verified=False,
                    detail=f"Rejected unsafe or invalid URL '{url}'.",
                    reason="UNSAFE_URL",
                    mutates_screen=False,
                    snapshot=before,
                )
            ok = self.driver.open_uri(url)
            detail = f"Opened URL {url}" if ok else f"Failed to open URL {url}"
        elif action_type == "web_search":
            query = str(params.get("query", "")).strip()
            url = "https://www.google.com/search?q=" + urllib.parse.quote_plus(query)
            ok = self.driver.open_uri(url)
            detail = f"Opened web search for '{query}'" if ok else "Web search failed"
        elif action_type == "search_youtube":
            query = str(params.get("query", "")).strip()
            url = "https://www.youtube.com/results?search_query=" + urllib.parse.quote_plus(query)
            ok = self.driver.open_uri(url)
            expected_title = "youtube"
            detail = f"Opened YouTube search for '{query}'" if ok else "YouTube search failed"
        elif action_type == "find_and_tap" and target_el is not None:
            vb = get_virtual_screen_bounds()
            ok = self.driver.click(target_el.bounds.center_x, target_el.bounds.center_y, vb)
            detail = f"Clicked '{target_el.label}'" if ok else f"Click failed on '{target_el.label}'"
        elif action_type == "tap_and_type" and target_el is not None:
            vb = get_virtual_screen_bounds()
            clicked = self.driver.click(target_el.bounds.center_x, target_el.bounds.center_y, vb)
            if clicked:
                time.sleep(0.05)
                ok = self.driver.type_unicode(typed_text, press_enter=bool(params.get("press_enter", True)))
            detail = f"Typed into '{target_el.label}'" if ok else f"Failed to type into '{target_el.label}'"
        elif action_type == "tap_point":
            vb = get_virtual_screen_bounds()
            scale = get_scale_factor_for_hwnd(before.window.hwnd)
            mapper = CoordinateMapper(vb, virtual_bounds=vb, scale_factor=scale)
            px, py = mapper.norm1000_to_physical(float(params.get("x", 0)), float(params.get("y", 0)))
            ok = self.driver.click(px, py, vb)
            detail = f"Clicked physical ({px},{py})" if ok else "Click failed"
        elif action_type == "scroll":
            direction = str(params.get("direction", "down")).lower()
            steps = max(1, min(10, int(params.get("count", 3))))
            delta = -120 * steps if direction == "down" else 120 * steps
            ok = self.driver.scroll(delta)
            detail = f"Scrolled {direction} ({steps})" if ok else "Scroll failed"
        else:
            return self._build_result(
                ok=False,
                verified=False,
                detail=f"Unsupported action '{action_type}'.",
                reason="UNSUPPORTED_ACTION",
                mutates_screen=False,
                snapshot=before,
            )

        if not ok:
            return self._build_result(ok=False, verified=False, detail=detail, reason="DISPATCH_FAILED", snapshot=before)

        # 6. Post-action stability verification (early-exit)
        verified_snap: list[UiSnapshot] = []
        nav_actions = {"open_app", "open_settings", "open_url", "web_search", "search_youtube"}
        is_nav = action_type in nav_actions
        is_browser_uri = action_type in {"open_url", "web_search", "search_youtube"}
        focus_fn = getattr(self.driver, "focus_matching_window", None)
        focus_attempts = [0]

        def observe_proof() -> str | None:
            snap = self.uia.extract_active_window()
            if snap.window.uipi_blocked:
                return None
            if proves_action(action_type, before, snap, expected_proc, expected_title):
                verified_snap.clear()
                verified_snap.append(snap)
                if is_nav:
                    # Browser/UWP titles mutate while loading (URL -> page title); key on proven window identity
                    return f"{snap.window.hwnd}:{snap.window.process_name.lower()}:{expected_title or expected_proc or action_type}"
                return f"{snap.window.hwnd}:{snap.window.process_name.lower()}:{snap.window.title}"
            # If Windows Foreground Lock opened the launched app/browser behind the active window, bring it forward
            if is_nav and callable(focus_fn) and focus_attempts[0] < 3:
                focus_attempts[0] += 1
                focus_fn(
                    expected_process=expected_proc,
                    expected_title_contains=expected_title,
                    is_browser_uri=is_browser_uri,
                    is_settings=(action_type == "open_settings"),
                )
            return None

        verify_budget = max(self.verify_timeout_ms, 3000.0) if is_nav else self.verify_timeout_ms
        proof = await_stable(
            observe_proof,
            timeout_ms=verify_budget,
            interval_ms=self.verify_interval_ms,
        )
        after = verified_snap[0] if verified_snap else self.uia.extract_active_window()
        self._last_snapshot = after
        fresh_frame = self.screen.capture_fresh_frame(after_ms=dispatched_at_ms, timeout_ms=250)

        if after.window.uipi_blocked:
            return self._build_result(
                ok=False,
                verified=False,
                detail=f"Target switched to elevated window '{after.window.title or after.window.process_name}'.",
                reason=ELEVATED_WINDOW_BLOCKED,
                snapshot=after,
                frame=fresh_frame,
            )

        if proof is None:
            return self._build_result(
                ok=False,
                verified=False,
                detail=f"No confirmed UI change for '{action_type}'. Do not claim success.",
                reason="NO_CONFIRMED_UI_CHANGE",
                screen_changed=False,
                snapshot=after,
                frame=fresh_frame,
            )

        return self._build_result(
            ok=True,
            verified=True,
            detail=f"{detail}. Observed {after.window.process_name} ('{after.window.title}')",
            screen_changed=snapshot_changed(before, after),
            snapshot=after,
            frame=fresh_frame,
        )
