"""Floating Always-on-Top Win32 WS_EX_NOACTIVATE pill overlay, HITL confirm dialog, and global Kill Switch hotkey."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import queue
import sys
import threading
import time
from typing import Callable

from airpilot_desktop.models import SafetyVerdict

GWL_EXSTYLE = -20
WS_EX_TOPMOST = 0x00000008
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_NOACTIVATE = 0x08000000

HWND_TOPMOST = wintypes.HWND(-1)
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOACTIVATE = 0x0010
SWP_FRAMECHANGED = 0x0020
SWP_SHOWWINDOW = 0x0040

WM_HOTKEY = 0x0312
WM_QUIT = 0x0012
MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004
MOD_NOREPEAT = 0x4000
VK_SPACE = 0x20


def apply_noactivate_styles(hwnd: int) -> tuple[bool, int]:
    """
    Apply Win32 WS_EX_NOACTIVATE | WS_EX_TOPMOST | WS_EX_TOOLWINDOW to a window handle
    so displaying or clicking the floating pill NEVER steals focus from the active app.
    """
    if sys.platform != "win32" or not hwnd:
        return False, 0
    user32 = ctypes.windll.user32
    is_64 = ctypes.sizeof(ctypes.c_void_p) == 8
    get_long = user32.GetWindowLongPtrW if is_64 else user32.GetWindowLongW
    set_long = user32.SetWindowLongPtrW if is_64 else user32.SetWindowLongW
    get_long.argtypes = [wintypes.HWND, ctypes.c_int]
    get_long.restype = ctypes.c_ssize_t
    set_long.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_ssize_t]
    set_long.restype = ctypes.c_ssize_t
    user32.SetWindowPos.argtypes = [
        wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.UINT
    ]
    user32.SetWindowPos.restype = wintypes.BOOL

    current = int(get_long(wintypes.HWND(hwnd), GWL_EXSTYLE))
    desired = current | WS_EX_NOACTIVATE | WS_EX_TOPMOST | WS_EX_TOOLWINDOW
    set_long(wintypes.HWND(hwnd), GWL_EXSTYLE, desired)
    user32.SetWindowPos(
        wintypes.HWND(hwnd),
        HWND_TOPMOST,
        0,
        0,
        0,
        0,
        SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_FRAMECHANGED,
    )
    verified = int(get_long(wintypes.HWND(hwnd), GWL_EXSTYLE))
    ok = (verified & WS_EX_NOACTIVATE) != 0 and (verified & WS_EX_TOPMOST) != 0
    return ok, verified


class GlobalHotKeyListener:
    """Global Win32 RegisterHotKey Kill Switch (default: Ctrl+Shift+Space) working regardless of active app."""

    def __init__(
        self,
        on_trigger: Callable[[float], None],
        modifiers: int = MOD_CONTROL | MOD_SHIFT | MOD_NOREPEAT,
        vk_code: int = VK_SPACE,
        hotkey_id: int = 1,
    ) -> None:
        self._on_trigger = on_trigger
        self.modifiers = modifiers
        self.vk_code = vk_code
        self.hotkey_id = hotkey_id
        self._thread: threading.Thread | None = None
        self._thread_id: int = 0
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
        self._thread = threading.Thread(target=self._loop, name="AirPilotKillHotkey", daemon=True)
        self._thread.start()
        self._ready.wait(timeout=2.0)
        return self._registered

    def stop(self) -> None:
        if sys.platform != "win32":
            return
        tid = self._thread_id
        if tid:
            try:
                user32 = ctypes.windll.user32
                user32.PostThreadMessageW.argtypes = [wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
                user32.PostThreadMessageW.restype = wintypes.BOOL
                user32.PostThreadMessageW(wintypes.DWORD(tid), WM_QUIT, 0, 0)
            except Exception:
                pass
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=1.5)
        self._thread_id = 0
        self._registered = False

    def _loop(self) -> None:
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        kernel32.GetCurrentThreadId.restype = wintypes.DWORD
        user32.RegisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.UINT, wintypes.UINT]
        user32.RegisterHotKey.restype = wintypes.BOOL
        user32.UnregisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int]
        user32.UnregisterHotKey.restype = wintypes.BOOL

        self._thread_id = int(kernel32.GetCurrentThreadId())
        # Ensure message queue exists before RegisterHotKey
        msg = wintypes.MSG()
        user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 0)

        self._registered = bool(user32.RegisterHotKey(None, self.hotkey_id, self.modifiers, self.vk_code))
        self._ready.set()
        if not self._registered:
            return

        try:
            while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                if msg.message == WM_HOTKEY and int(msg.wParam) == self.hotkey_id:
                    triggered_at = time.perf_counter()
                    try:
                        self._on_trigger(triggered_at)
                    except Exception:
                        pass
        finally:
            user32.UnregisterHotKey(None, self.hotkey_id)
            self._registered = False


class FloatingPillOverlay:
    """
    Always-on-top compact pill UI with Win32 WS_EX_NOACTIVATE (zero focus steal),
    Red Stop button, live mode badge, and thread-safe HITL confirmation prompt.
    """

    def __init__(
        self,
        on_stop: Callable[[str, float], None],
        hotkey_label: str = "Ctrl+Shift+Space",
    ) -> None:
        self._on_stop = on_stop
        self._hotkey_label = hotkey_label
        self._queue: queue.Queue[tuple[str, tuple[object, ...]]] = queue.Queue()
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()
        self._hwnd: int = 0
        self._noactivate_applied: bool = False
        self._closed = False

    @property
    def hwnd(self) -> int:
        return self._hwnd

    @property
    def noactivate_applied(self) -> bool:
        return self._noactivate_applied

    def start(self) -> bool:
        if self._thread and self._thread.is_alive():
            return True
        self._closed = False
        self._ready.clear()
        self._thread = threading.Thread(target=self._run_tk, name="AirPilotOverlayUI", daemon=True)
        self._thread.start()
        return self._ready.wait(timeout=3.0)

    def set_status(self, text: str, color: str = "#22d3ee") -> None:
        if not self._closed:
            self._queue.put(("status", (text, color)))

    def set_audio_badge(self, text: str) -> None:
        if not self._closed:
            self._queue.put(("badge", (text,)))

    def ask_confirmation(self, summary: str, verdict: SafetyVerdict, timeout_sec: float = 25.0) -> bool:
        """Fail-closed HITL confirmation modal triggered only on SafetyDecision.CONFIRM."""
        if self._closed:
            return False
        done = threading.Event()
        box = [False]
        self._queue.put(("confirm", (summary, verdict.reason, box, done)))
        done.wait(timeout=timeout_sec)
        return box[0]

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._queue.put(("close", ()))
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=1.5)

    def _run_tk(self) -> None:
        import gc
        import tkinter as tk

        fg_before = int(ctypes.windll.user32.GetForegroundWindow() or 0) if sys.platform == "win32" else 0
        root = tk.Tk()
        root.withdraw()
        root.overrideredirect(True)
        root.configure(bg="#111827")

        width, height = 360, 48
        screen_w = root.winfo_screenwidth()
        x = max(12, screen_w - width - 20)
        y = 18
        root.geometry(f"{width}x{height}+{x}+{y}")

        frame = tk.Frame(root, bg="#111827", highlightbackground="#334155", highlightthickness=1)
        frame.pack(fill="both", expand=True)

        dot = tk.Canvas(frame, width=12, height=12, bg="#111827", highlightthickness=0)
        dot_id = dot.create_oval(2, 2, 10, 10, fill="#22d3ee", outline="")
        dot.pack(side="left", padx=(10, 6))

        status_lbl = tk.Label(frame, text="Connecting…", fg="#f8fafc", bg="#111827", font=("Segoe UI", 9, "bold"))
        status_lbl.pack(side="left")

        badge_lbl = tk.Label(frame, text="", fg="#94a3b8", bg="#111827", font=("Segoe UI", 8))
        badge_lbl.pack(side="left", padx=(8, 4))

        def handle_stop_click(_event: object = None) -> None:
            t0 = time.perf_counter()
            self._on_stop("red_button", t0)

        stop_btn = tk.Button(
            frame,
            text="■ Stop",
            command=handle_stop_click,
            bg="#dc2626",
            fg="#ffffff",
            activebackground="#b91c1c",
            activeforeground="#ffffff",
            relief="flat",
            bd=0,
            padx=10,
            pady=2,
            font=("Segoe UI", 9, "bold"),
            cursor="hand2",
            takefocus=False,
        )
        stop_btn.pack(side="right", padx=(4, 8), pady=6)

        root.update_idletasks()
        try:
            raw_hwnd = int(root.winfo_id())
            if sys.platform == "win32":
                user32 = ctypes.windll.user32
                parent = int(user32.GetParent(wintypes.HWND(raw_hwnd)) or 0)
                self._hwnd = parent if parent else raw_hwnd
                self._noactivate_applied, _ = apply_noactivate_styles(self._hwnd)
                user32.SetWindowPos(
                    wintypes.HWND(self._hwnd),
                    HWND_TOPMOST,
                    x,
                    y,
                    width,
                    height,
                    SWP_SHOWWINDOW | SWP_NOACTIVATE | SWP_FRAMECHANGED,
                )
                if fg_before and int(user32.GetForegroundWindow() or 0) == self._hwnd:
                    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
                    user32.SetForegroundWindow.restype = wintypes.BOOL
                    user32.SetForegroundWindow(wintypes.HWND(fg_before))
            else:
                root.deiconify()
        except Exception:
            self._noactivate_applied = False
            root.deiconify()

        self._ready.set()

        def poll_queue() -> None:
            try:
                while True:
                    kind, payload = self._queue.get_nowait()
                    if kind == "status":
                        text, color = payload
                        status_lbl.configure(text=str(text))
                        dot.itemconfig(dot_id, fill=str(color))
                    elif kind == "badge":
                        badge_lbl.configure(text=str(payload[0]))
                    elif kind == "confirm":
                        summary, reason, box, done = payload
                        dlg = tk.Toplevel(root)
                        dlg.title("AirPilot Safety Confirmation")
                        dlg.attributes("-topmost", True)
                        dlg.configure(bg="#0f172a")
                        dlg.geometry("440x185+160+160")
                        dlg.deiconify()
                        dlg.lift()
                        try:
                            dlg.focus_force()
                        except Exception:
                            pass

                        tk.Label(
                            dlg,
                            text="تأكيد إجراء حسّاس (HITL)",
                            fg="#fbbf24",
                            bg="#0f172a",
                            font=("Segoe UI", 11, "bold"),
                        ).pack(pady=(12, 4))
                        tk.Label(
                            dlg,
                            text=f"{summary}\n{reason}",
                            fg="#e2e8f0",
                            bg="#0f172a",
                            wraplength=390,
                            justify="center",
                            font=("Segoe UI", 9),
                        ).pack(padx=12, pady=4)

                        btns = tk.Frame(dlg, bg="#0f172a")
                        btns.pack(pady=10)

                        def decide(ans: bool) -> None:
                            box[0] = ans
                            done.set()
                            dlg.destroy()

                        tk.Button(btns, text="موافق (Allow)", bg="#16a34a", fg="#fff", padx=14, command=lambda: decide(True)).pack(side="left", padx=8)
                        tk.Button(btns, text="رفض (Deny)", bg="#dc2626", fg="#fff", padx=14, command=lambda: decide(False)).pack(side="left", padx=8)
                        dlg.protocol("WM_DELETE_WINDOW", lambda: decide(False))
                    elif kind == "close":
                        root.quit()
                        return
            except queue.Empty:
                pass
            if not self._closed:
                root.after(40, poll_queue)

        root.after(40, poll_queue)
        try:
            root.mainloop()
        except Exception:
            pass
        finally:
            try:
                root.destroy()
            except Exception:
                pass
            # Release all Tk/Tcl references on the same thread that created the interpreter
            del stop_btn, badge_lbl, status_lbl, dot, frame, root
            gc.collect()
