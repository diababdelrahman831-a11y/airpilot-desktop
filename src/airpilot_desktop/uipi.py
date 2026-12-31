"""Windows UIPI (User Interface Privilege Isolation) elevation detector."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
from dataclasses import dataclass
import sys

PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
TOKEN_QUERY = 0x0008
TOKEN_ELEVATION = 20
TOKEN_INTEGRITY_LEVEL = 25
ERROR_ACCESS_DENIED = 5
SECURITY_MANDATORY_HIGH_RID = 0x3000

ELEVATED_WINDOW_BLOCKED = "ELEVATED_WINDOW_BLOCKED"


class _TOKEN_ELEVATION(ctypes.Structure):
    _fields_ = [("TokenIsElevated", wintypes.DWORD)]


class _SID_AND_ATTRIBUTES(ctypes.Structure):
    _fields_ = [("Sid", ctypes.c_void_p), ("Attributes", wintypes.DWORD)]


class _TOKEN_MANDATORY_LABEL(ctypes.Structure):
    _fields_ = [("Label", _SID_AND_ATTRIBUTES)]


@dataclass(frozen=True)
class ElevationCheck:
    blocked: bool
    target_elevated: bool
    self_elevated: bool
    pid: int
    reason: str = ""


def _is_process_handle_elevated(h_proc: int) -> tuple[bool, bool]:
    """Return (elevated, access_denied) for an open process handle."""
    advapi32 = ctypes.windll.advapi32
    kernel32 = ctypes.windll.kernel32
    advapi32.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
    advapi32.OpenProcessToken.restype = wintypes.BOOL
    advapi32.GetTokenInformation.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    advapi32.GetTokenInformation.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    h_token = wintypes.HANDLE()
    if not advapi32.OpenProcessToken(wintypes.HANDLE(h_proc), TOKEN_QUERY, ctypes.byref(h_token)):
        err = kernel32.GetLastError()
        return (err == ERROR_ACCESS_DENIED), (err == ERROR_ACCESS_DENIED)
    try:
        elev = _TOKEN_ELEVATION()
        ret_len = wintypes.DWORD(0)
        if advapi32.GetTokenInformation(
            h_token,
            TOKEN_ELEVATION,
            ctypes.byref(elev),
            ctypes.sizeof(elev),
            ctypes.byref(ret_len),
        ):
            if elev.TokenIsElevated != 0:
                return True, False

        # Fallback: check TokenIntegrityLevel RID >= HIGH_RID (0x3000)
        needed = wintypes.DWORD(0)
        advapi32.GetTokenInformation(h_token, TOKEN_INTEGRITY_LEVEL, None, 0, ctypes.byref(needed))
        if needed.value > 0:
            buf = ctypes.create_string_buffer(needed.value)
            if advapi32.GetTokenInformation(
                h_token,
                TOKEN_INTEGRITY_LEVEL,
                buf,
                needed.value,
                ctypes.byref(needed),
            ):
                tml = ctypes.cast(buf, ctypes.POINTER(_TOKEN_MANDATORY_LABEL)).contents
                advapi32.GetSidSubAuthorityCount.argtypes = [ctypes.c_void_p]
                advapi32.GetSidSubAuthorityCount.restype = ctypes.POINTER(ctypes.c_ubyte)
                advapi32.GetSidSubAuthority.argtypes = [ctypes.c_void_p, wintypes.DWORD]
                advapi32.GetSidSubAuthority.restype = ctypes.POINTER(wintypes.DWORD)
                count_ptr = advapi32.GetSidSubAuthorityCount(tml.Label.Sid)
                if count_ptr and count_ptr.contents.value > 0:
                    rid_ptr = advapi32.GetSidSubAuthority(tml.Label.Sid, count_ptr.contents.value - 1)
                    if rid_ptr and rid_ptr.contents.value >= SECURITY_MANDATORY_HIGH_RID:
                        return True, False
        return False, False
    finally:
        kernel32.CloseHandle(h_token)


def is_current_process_elevated() -> bool:
    if sys.platform != "win32":
        return False
    kernel32 = ctypes.windll.kernel32
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    elevated, _ = _is_process_handle_elevated(kernel32.GetCurrentProcess())
    return elevated


def check_pid_elevation(pid: int, self_elevated: bool | None = None) -> ElevationCheck:
    """Detect whether targeting `pid` is blocked by Windows UIPI (elevated target vs non-elevated caller)."""
    caller_elevated = is_current_process_elevated() if self_elevated is None else self_elevated
    if sys.platform != "win32" or pid <= 0:
        return ElevationCheck(blocked=False, target_elevated=False, self_elevated=caller_elevated, pid=pid)

    kernel32 = ctypes.windll.kernel32
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    h_proc = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not h_proc:
        err = kernel32.GetLastError()
        if err == ERROR_ACCESS_DENIED and not caller_elevated:
            return ElevationCheck(
                blocked=True,
                target_elevated=True,
                self_elevated=False,
                pid=pid,
                reason=ELEVATED_WINDOW_BLOCKED,
            )
        return ElevationCheck(blocked=False, target_elevated=False, self_elevated=caller_elevated, pid=pid)
    try:
        target_elevated, access_denied = _is_process_handle_elevated(h_proc)
        blocked = (target_elevated or access_denied) and not caller_elevated
        return ElevationCheck(
            blocked=blocked,
            target_elevated=target_elevated or access_denied,
            self_elevated=caller_elevated,
            pid=pid,
            reason=ELEVATED_WINDOW_BLOCKED if blocked else "",
        )
    finally:
        kernel32.CloseHandle(h_proc)


def check_hwnd_elevation(hwnd: int, self_elevated: bool | None = None) -> ElevationCheck:
    """Detect whether targeting `hwnd` is blocked by Windows UIPI."""
    if sys.platform != "win32" or not hwnd:
        caller_elevated = is_current_process_elevated() if self_elevated is None else self_elevated
        return ElevationCheck(blocked=False, target_elevated=False, self_elevated=caller_elevated, pid=0)
    user32 = ctypes.windll.user32
    pid = wintypes.DWORD(0)
    user32.GetWindowThreadProcessId(wintypes.HWND(hwnd), ctypes.byref(pid))
    return check_pid_elevation(int(pid.value), self_elevated=self_elevated)
