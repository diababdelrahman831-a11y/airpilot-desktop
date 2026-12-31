"""Windows 11 Per-Monitor DPI Awareness v2 and unified coordinate mapping."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
from dataclasses import dataclass
import sys

from airpilot_desktop.models import Rect

DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = ctypes.c_void_p(-4)
PROCESS_PER_MONITOR_DPI_AWARE = 2
MDT_EFFECTIVE_DPI = 0
MONITOR_DEFAULTTONEAREST = 2
BASE_DPI = 96.0


@dataclass(frozen=True)
class DpiContext:
    awareness_enabled: bool
    mode: str
    scale_factor: float
    virtual_bounds: Rect


def enable_per_monitor_dpi_v2() -> tuple[bool, str]:
    """Enable Per-Monitor DPI Awareness v2 so mss, UIA, and Win32 input share physical pixels."""
    if sys.platform != "win32":
        return False, "NON_WINDOWS"
    try:
        user32 = ctypes.windll.user32
        user32.SetProcessDpiAwarenessContext.argtypes = [ctypes.c_void_p]
        user32.SetProcessDpiAwarenessContext.restype = wintypes.BOOL
        ok = bool(user32.SetProcessDpiAwarenessContext(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2))
        if ok:
            return True, "PER_MONITOR_AWARE_V2"
    except Exception:
        pass

    try:
        shcore = ctypes.windll.shcore
        shcore.SetProcessDpiAwareness.argtypes = [ctypes.c_int]
        shcore.SetProcessDpiAwareness.restype = ctypes.c_long
        hr = shcore.SetProcessDpiAwareness(PROCESS_PER_MONITOR_DPI_AWARE)
        # S_OK (0) or E_ACCESSDENIED (0x80070005 — already set by process/host)
        if hr == 0 or (hr & 0xFFFFFFFF) == 0x80070005:
            return True, "PER_MONITOR_AWARE"
    except Exception:
        pass

    return False, "FALLBACK_UNAWARE"


def get_virtual_screen_bounds() -> Rect:
    """Return physical pixel bounds of the virtual desktop across all monitors."""
    if sys.platform != "win32":
        return Rect(0, 0, 1920, 1080)
    user32 = ctypes.windll.user32
    left = int(user32.GetSystemMetrics(76))    # SM_XVIRTUALSCREEN
    top = int(user32.GetSystemMetrics(77))     # SM_YVIRTUALSCREEN
    width = int(user32.GetSystemMetrics(78))   # SM_CXVIRTUALSCREEN
    height = int(user32.GetSystemMetrics(79))  # SM_CYVIRTUALSCREEN
    if width <= 0 or height <= 0:
        width = int(user32.GetSystemMetrics(0))
        height = int(user32.GetSystemMetrics(1))
        left, top = 0, 0
    return Rect(left, top, left + width, top + height)


def get_scale_factor_for_hwnd(hwnd: int = 0) -> float:
    """Return DPI scale factor (e.g., 1.0, 1.25, 1.5, 2.0) for the given window or primary monitor."""
    if sys.platform != "win32":
        return 1.0
    try:
        user32 = ctypes.windll.user32
        if hwnd:
            user32.GetDpiForWindow.argtypes = [wintypes.HWND]
            user32.GetDpiForWindow.restype = wintypes.UINT
            dpi = int(user32.GetDpiForWindow(hwnd))
            if dpi > 0:
                return round(dpi / BASE_DPI, 4)
    except Exception:
        pass
    try:
        user32 = ctypes.windll.user32
        shcore = ctypes.windll.shcore
        pt = wintypes.POINT(0, 0)
        hmon = user32.MonitorFromPoint(pt, MONITOR_DEFAULTTONEAREST)
        dpi_x = wintypes.UINT(0)
        dpi_y = wintypes.UINT(0)
        if shcore.GetDpiForMonitor(hmon, MDT_EFFECTIVE_DPI, ctypes.byref(dpi_x), ctypes.byref(dpi_y)) == 0:
            if dpi_x.value > 0:
                return round(dpi_x.value / BASE_DPI, 4)
    except Exception:
        pass
    return 1.0


def init_dpi_context() -> DpiContext:
    enabled, mode = enable_per_monitor_dpi_v2()
    bounds = get_virtual_screen_bounds()
    scale = get_scale_factor_for_hwnd(0)
    return DpiContext(
        awareness_enabled=enabled,
        mode=mode,
        scale_factor=scale,
        virtual_bounds=bounds,
    )


class CoordinateMapper:
    """Unifies coordinates between mss screenshots, UIA BoundingRectangles, logical DPI units, and SendInput."""

    def __init__(
        self,
        monitor_bounds: Rect,
        virtual_bounds: Rect | None = None,
        scale_factor: float = 1.0,
    ) -> None:
        if scale_factor <= 0:
            raise ValueError(f"scale_factor must be > 0, got {scale_factor}")
        self.monitor_bounds = monitor_bounds
        self.virtual_bounds = virtual_bounds or monitor_bounds
        self.scale_factor = scale_factor

    def logical_to_physical(self, lx: float, ly: float) -> tuple[int, int]:
        """Convert logical (96-DPI) coordinates relative to monitor origin into physical screen pixels."""
        px = self.monitor_bounds.left + round(lx * self.scale_factor)
        py = self.monitor_bounds.top + round(ly * self.scale_factor)
        return px, py

    def physical_to_logical(self, px: int, py: int) -> tuple[float, float]:
        """Convert physical screen pixels into logical (96-DPI) coordinates relative to monitor origin."""
        lx = (px - self.monitor_bounds.left) / self.scale_factor
        ly = (py - self.monitor_bounds.top) / self.scale_factor
        return lx, ly

    def mss_pixel_to_physical(self, img_x: float, img_y: float, img_width: int, img_height: int) -> tuple[int, int]:
        """Map a pixel inside a resized mss screenshot directly to physical Win32/UIA screen coordinates."""
        if img_width <= 0 or img_height <= 0:
            raise ValueError("Screenshot dimensions must be positive")
        rx = max(0.0, min(1.0, img_x / img_width))
        ry = max(0.0, min(1.0, img_y / img_height))
        px = self.monitor_bounds.left + round(rx * self.monitor_bounds.width)
        py = self.monitor_bounds.top + round(ry * self.monitor_bounds.height)
        return self._clamp_monitor(px, py)

    def norm1000_to_physical(self, norm_x: float, norm_y: float) -> tuple[int, int]:
        """Map normalized 0..1000 model grid coordinates to exact physical screen pixels."""
        nx = max(0.0, min(1000.0, norm_x)) / 1000.0
        ny = max(0.0, min(1000.0, norm_y)) / 1000.0
        px = self.monitor_bounds.left + round(nx * self.monitor_bounds.width)
        py = self.monitor_bounds.top + round(ny * self.monitor_bounds.height)
        return self._clamp_monitor(px, py)

    def physical_to_norm1000(self, px: int, py: int) -> tuple[float, float]:
        """Map physical Win32/UIA coordinates into the 0..1000 model coordinate grid."""
        w = max(1, self.monitor_bounds.width)
        h = max(1, self.monitor_bounds.height)
        nx = ((px - self.monitor_bounds.left) / w) * 1000.0
        ny = ((py - self.monitor_bounds.top) / h) * 1000.0
        return max(0.0, min(1000.0, nx)), max(0.0, min(1000.0, ny))

    def physical_to_sendinput_abs(self, px: int, py: int) -> tuple[int, int]:
        """Convert physical screen pixels into Win32 MOUSEEVENTF_ABSOLUTE|VIRTUALDESK (0..65535) units."""
        vb = self.virtual_bounds
        span_x = max(1, vb.width - 1)
        span_y = max(1, vb.height - 1)
        abs_x = round(((px - vb.left) * 65535.0) / span_x)
        abs_y = round(((py - vb.top) * 65535.0) / span_y)
        return max(0, min(65535, abs_x)), max(0, min(65535, abs_y))

    def uia_rect_center_physical(self, uia_rect: Rect) -> tuple[int, int]:
        """UIA BoundingRectangle under Per-Monitor DPI v2 is already in physical screen coordinates."""
        return self._clamp_monitor(uia_rect.center_x, uia_rect.center_y)

    def _clamp_monitor(self, px: int, py: int) -> tuple[int, int]:
        max_x = max(self.monitor_bounds.left, self.monitor_bounds.right - 1)
        max_y = max(self.monitor_bounds.top, self.monitor_bounds.bottom - 1)
        return max(self.monitor_bounds.left, min(max_x, px)), max(self.monitor_bounds.top, min(max_y, py))
