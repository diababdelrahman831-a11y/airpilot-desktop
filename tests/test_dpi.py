"""Unit tests proving DPI scaling coordinate unification on non-100% displays & multi-monitor layouts."""

from __future__ import annotations

import pytest

from airpilot_desktop.dpi import CoordinateMapper
from airpilot_desktop.models import Rect


@pytest.mark.parametrize("scale,phys_w,phys_h", [
    (1.25, 1920, 1080),  # 125% laptop display (logical 1536x864)
    (1.50, 2560, 1440),  # 150% QHD display (logical 1707x960)
    (1.75, 3840, 2160),  # 175% 4K display
    (2.00, 3840, 2160),  # 200% 4K display (logical 1920x1080)
])
def test_non_100_percent_dpi_unifies_logical_uia_mss_and_sendinput(scale: float, phys_w: int, phys_h: int) -> None:
    monitor = Rect(0, 0, phys_w, phys_h)
    mapper = CoordinateMapper(monitor_bounds=monitor, virtual_bounds=monitor, scale_factor=scale)

    # A button placed at logical (400, 300) with logical size 160x40
    logical_cx, logical_cy = 480.0, 320.0
    px, py = mapper.logical_to_physical(logical_cx, logical_cy)
    assert (px, py) == (round(logical_cx * scale), round(logical_cy * scale))

    # Under Per-Monitor DPI v2, UIA BoundingRectangle reports physical pixels directly
    uia_rect = Rect(
        left=round(400 * scale),
        top=round(300 * scale),
        right=round(560 * scale),
        bottom=round(340 * scale),
    )
    uia_cx, uia_cy = mapper.uia_rect_center_physical(uia_rect)
    assert abs(uia_cx - px) <= 1
    assert abs(uia_cy - py) <= 1

    # Resized mss screenshot (e.g., max_width=1280) maps the same visual button back to physical coords
    img_w = 1280
    img_h = round(phys_h * (img_w / phys_w))
    img_x = (px / phys_w) * img_w
    img_y = (py / phys_h) * img_h
    mss_px, mss_py = mapper.mss_pixel_to_physical(img_x, img_y, img_w, img_h)
    assert abs(mss_px - px) <= 2
    assert abs(mss_py - py) <= 2

    # Round-trip normalized 0..1000 <-> physical
    nx, ny = mapper.physical_to_norm1000(px, py)
    rt_px, rt_py = mapper.norm1000_to_physical(nx, ny)
    assert abs(rt_px - px) <= 1
    assert abs(rt_py - py) <= 1

    # SendInput MOUSEEVENTF_ABSOLUTE|VIRTUALDESK stays within 0..65535 and matches ratio
    abs_x, abs_y = mapper.physical_to_sendinput_abs(px, py)
    assert 0 <= abs_x <= 65535
    assert 0 <= abs_y <= 65535
    assert abs((abs_x / 65535.0) - (px / (phys_w - 1))) < 0.001
    assert abs((abs_y / 65535.0) - (py / (phys_h - 1))) < 0.001


def test_secondary_monitor_negative_origin_at_150_percent_dpi() -> None:
    # Secondary monitor placed to the LEFT of primary (negative X physical coords), scaled at 150%
    secondary = Rect(-2560, 0, 0, 1440)
    virtual = Rect(-2560, 0, 1920, 1440)
    mapper = CoordinateMapper(monitor_bounds=secondary, virtual_bounds=virtual, scale_factor=1.5)

    px, py = mapper.logical_to_physical(200, 100)
    assert (px, py) == (-2560 + 300, 150)

    back_lx, back_ly = mapper.physical_to_logical(px, py)
    assert pytest.approx(back_lx, abs=0.01) == 200.0
    assert pytest.approx(back_ly, abs=0.01) == 100.0

    # Left edge of secondary monitor maps to abs_x == 0 in virtual desktop
    assert mapper.physical_to_sendinput_abs(-2560, 0) == (0, 0)
    # Right edge of virtual desktop maps to abs_x == 65535
    assert mapper.physical_to_sendinput_abs(1919, 1439) == (65535, 65535)
