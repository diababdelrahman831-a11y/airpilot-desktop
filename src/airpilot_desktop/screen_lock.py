"""Windows lock-screen detection via WTSRegisterSessionNotification (Win+L -> 0-byte mic cutoff)."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import sys
import threading
from typing import Callable

WM_WTSSESSION_CHANGE = 0x02B1
WM_CLOSE = 0x0010
WM_DESTROY = 0x0002
NOTIFY_FOR_THIS_SESSION = 0

WTS_SESSION_LOGON = 0x5
WTS_SESSION_LOGOFF = 0x6
WTS_SESSION_LOCK = 0x7
WTS_SESSION_UNLOCK = 0x8
WTS_REMOTE_DISCONNECT = 0x4
WTS_CONSOLE_DISCONNECT = 0x2

LOCKING_EVENTS = frozenset({
    WTS_SESSION_LOCK,
    WTS_SESSION_LOGOFF,
    WTS_REMOTE_DISCONNECT,
    WTS_CONSOLE_DISCONNECT,
})
UNLOCKING_EVENTS = frozenset({
    WTS_SESSION_UNLOCK,
    WTS_SESSION_LOGON,
})

DESKTOP_SWITCHDESKTOP = 0x0100


def is_workstation_locked_sync() -> bool:
    """Synchronous check for initial lock state using OpenInputDesktop."""
    if sys.platform != "win32":
        return False
    user32 = ctypes.windll.user32
    user32.OpenInputDesktop.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    user32.OpenInputDesktop.restype = wintypes.HANDLE
    hdesk = user32.OpenInputDesktop(0, False, DESKTOP_SWITCHDESKTOP)
    if not hdesk:
        return True
    user32.CloseDesktop(hdesk)
    return False


class SessionLockGuard:
    """Thread-safe lock-screen state machine that guarantees instant 0-byte mic cutoff on Win+L."""

    def __init__(self, initially_locked: bool = False) -> None:
        self._lock = threading.Lock()
        self._locked = initially_locked
        self._listeners: list[Callable[[bool], None]] = []

    @property
    def is_locked(self) -> bool:
        with self._lock:
            return self._locked

    @property
    def media_allowed(self) -> bool:
        return not self.is_locked

    def subscribe(self, callback: Callable[[bool], None]) -> None:
        with self._lock:
            self._listeners.append(callback)

    def on_wts_event(self, event_code: int) -> bool:
        """Process a WM_WTSSESSION_CHANGE wParam event code. Returns current locked state."""
        new_locked: bool | None = None
        if event_code in LOCKING_EVENTS:
            new_locked = True
        elif event_code in UNLOCKING_EVENTS:
            new_locked = False
        if new_locked is None:
            return self.is_locked

        listeners: list[Callable[[bool], None]] = []
        changed = False
        with self._lock:
            if self._locked != new_locked:
                self._locked = new_locked
                changed = True
                listeners = list(self._listeners)
        if changed:
            for cb in listeners:
                try:
                    cb(new_locked)
                except Exception:
                    pass
        return new_locked


class WtsSessionLockMonitor:
    """Background message-only window registered with WTSRegisterSessionNotification."""

    def __init__(self, guard: SessionLockGuard | None = None) -> None:
        self.guard = guard or SessionLockGuard(initially_locked=is_workstation_locked_sync())
        self._thread: threading.Thread | None = None
        self._hwnd: int = 0
        self._ready = threading.Event()
        self._registered = False

    @property
    def registered(self) -> bool:
        return self._registered

    def start(self) -> bool:
        if sys.platform != "win32":
            return False
        if self._thread and self._thread.is_alive():
            return self._registered
        self._ready.clear()
        self._thread = threading.Thread(target=self._run_loop, name="AirPilotWtsLockMonitor", daemon=True)
        self._thread.start()
        self._ready.wait(timeout=2.0)
        return self._registered

    def stop(self) -> None:
        if sys.platform != "win32":
            return
        hwnd = self._hwnd
        if hwnd:
            try:
                ctypes.windll.user32.PostMessageW(wintypes.HWND(hwnd), WM_CLOSE, 0, 0)
            except Exception:
                pass
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.0)
        self._hwnd = 0
        self._registered = False

    def _run_loop(self) -> None:
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        wtsapi32 = ctypes.windll.wtsapi32

        WNDPROCTYPE = ctypes.WINFUNCTYPE(
            ctypes.c_ssize_t,
            wintypes.HWND,
            wintypes.UINT,
            wintypes.WPARAM,
            wintypes.LPARAM,
        )

        class WNDCLASSEXW(ctypes.Structure):
            _fields_ = [
                ("cbSize", wintypes.UINT),
                ("style", wintypes.UINT),
                ("lpfnWndProc", WNDPROCTYPE),
                ("cbClsExtra", ctypes.c_int),
                ("cbWndExtra", ctypes.c_int),
                ("hInstance", wintypes.HINSTANCE),
                ("hIcon", wintypes.HICON),
                ("hCursor", wintypes.HANDLE),
                ("hbrBackground", wintypes.HBRUSH),
                ("lpszMenuName", wintypes.LPCWSTR),
                ("lpszClassName", wintypes.LPCWSTR),
                ("hIconSm", wintypes.HICON),
            ]

        user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        user32.DefWindowProcW.restype = ctypes.c_ssize_t
        user32.CreateWindowExW.argtypes = [
            wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
            ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
            wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID,
        ]
        user32.CreateWindowExW.restype = wintypes.HWND
        user32.DestroyWindow.argtypes = [wintypes.HWND]
        user32.DestroyWindow.restype = wintypes.BOOL
        user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        user32.PostMessageW.restype = wintypes.BOOL
        user32.UnregisterClassW.argtypes = [wintypes.LPCWSTR, wintypes.HINSTANCE]
        user32.UnregisterClassW.restype = wintypes.BOOL
        kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
        kernel32.GetModuleHandleW.restype = wintypes.HMODULE
        wtsapi32.WTSRegisterSessionNotification.argtypes = [wintypes.HWND, wintypes.DWORD]
        wtsapi32.WTSRegisterSessionNotification.restype = wintypes.BOOL
        wtsapi32.WTSUnRegisterSessionNotification.argtypes = [wintypes.HWND]
        wtsapi32.WTSUnRegisterSessionNotification.restype = wintypes.BOOL

        def wnd_proc(hwnd: int, msg: int, wparam: int, lparam: int) -> int:
            if msg == WM_WTSSESSION_CHANGE:
                self.guard.on_wts_event(int(wparam))
                return 0
            if msg == WM_CLOSE:
                user32.DestroyWindow(wintypes.HWND(hwnd))
                return 0
            if msg == WM_DESTROY:
                user32.PostQuitMessage(0)
                return 0
            return int(user32.DefWindowProcW(hwnd, msg, wparam, lparam))

        proc_ref = WNDPROCTYPE(wnd_proc)
        class_name = f"AirPilotWtsLock_{threading.get_ident()}"
        hinst = kernel32.GetModuleHandleW(None)
        wc = WNDCLASSEXW()
        wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
        wc.lpfnWndProc = proc_ref
        wc.hInstance = hinst
        wc.lpszClassName = class_name

        atom = user32.RegisterClassExW(ctypes.byref(wc))
        if not atom:
            self._ready.set()
            return

        HWND_MESSAGE = wintypes.HWND(-3)
        hwnd = user32.CreateWindowExW(0, class_name, "AirPilotLock", 0, 0, 0, 0, 0, HWND_MESSAGE, None, hinst, None)
        if not hwnd:
            user32.UnregisterClassW(class_name, hinst)
            self._ready.set()
            return

        self._hwnd = int(hwnd)
        wtsapi32.WTSRegisterSessionNotification.argtypes = [wintypes.HWND, wintypes.DWORD]
        wtsapi32.WTSRegisterSessionNotification.restype = wintypes.BOOL
        self._registered = bool(wtsapi32.WTSRegisterSessionNotification(wintypes.HWND(hwnd), NOTIFY_FOR_THIS_SESSION))
        self._ready.set()

        msg = wintypes.MSG()
        try:
            while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
        finally:
            if self._registered:
                wtsapi32.WTSUnRegisterSessionNotification(wintypes.HWND(hwnd))
            user32.UnregisterClassW(class_name, hinst)
            self._registered = False
