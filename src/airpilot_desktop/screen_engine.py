"""Screen capture engine using mss with perceptual dHash diffing and strict fresh-frame guarantees."""

from __future__ import annotations

import io
import time
from typing import Protocol

import mss
from PIL import Image

from airpilot_desktop.models import CapturedFrame, Rect


class FrameSource(Protocol):
    def capture(self, monitor_index: int = 1) -> CapturedFrame | None: ...


def compute_dhash(image: Image.Image) -> int:
    """Compute a 64-bit difference hash (dHash) for fast screen-change detection."""
    gray = image.convert("L").resize((9, 8), Image.Resampling.BILINEAR)
    getter = getattr(gray, "get_flattened_data", None)
    pixels = list(getter() if callable(getter) else gray.getdata())
    bits = 0
    for row in range(8):
        offset = row * 9
        for col in range(8):
            bits = (bits << 1) | (1 if pixels[offset + col] < pixels[offset + col + 1] else 0)
    return bits


def hamming_distance(a: int, b: int) -> int:
    return (a ^ b).bit_count()


class ScreenEngine:
    """Captures physical monitor frames via mss, compresses for low-latency transport, and never returns stale frames."""

    def __init__(
        self,
        max_width: int = 1280,
        jpeg_quality: int = 65,
        image_format: str = "JPEG",
        dhash_threshold: int = 3,
    ) -> None:
        self.max_width = max_width
        self.jpeg_quality = jpeg_quality
        self.image_format = image_format.upper()
        self.dhash_threshold = dhash_threshold
        self._last_sent_hash: int | None = None
        self._last_sent_fingerprint: str = ""
        self._latest: CapturedFrame | None = None

    @property
    def latest_frame(self) -> CapturedFrame | None:
        return self._latest

    def capture(self, monitor_index: int = 1) -> CapturedFrame | None:
        try:
            mss_cls = getattr(mss, "MSS", mss.mss)
            with mss_cls() as sct:
                monitors = sct.monitors
                idx = monitor_index if 0 <= monitor_index < len(monitors) else (1 if len(monitors) > 1 else 0)
                mon = monitors[idx]
                raw = sct.grab(mon)
                ts_ms = int(time.time() * 1000)
                img = Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")
                vhash = compute_dhash(img)

                if img.width > self.max_width:
                    scale = self.max_width / float(img.width)
                    new_h = max(1, round(img.height * scale))
                    img = img.resize((self.max_width, new_h), Image.Resampling.BILINEAR)

                buf = io.BytesIO()
                fmt = self.image_format if self.image_format in {"WEBP", "JPEG"} else "JPEG"
                mime = "image/webp" if fmt == "WEBP" else "image/jpeg"
                img.save(buf, format=fmt, quality=self.jpeg_quality)

                bounds = Rect(
                    left=int(mon["left"]),
                    top=int(mon["top"]),
                    right=int(mon["left"] + mon["width"]),
                    bottom=int(mon["top"] + mon["height"]),
                )
                frame = CapturedFrame(
                    image_bytes=buf.getvalue(),
                    mime_type=mime,
                    width=img.width,
                    height=img.height,
                    monitor_bounds=bounds,
                    timestamp_ms=ts_ms,
                    visual_hash=vhash,
                )
                self._latest = frame
                return frame
        except Exception:
            return None

    def capture_fresh_frame(
        self,
        after_ms: int,
        timeout_ms: int = 250,
        monitor_index: int = 1,
    ) -> CapturedFrame | None:
        """
        Capture a strictly fresh frame with timestamp_ms >= after_ms within timeout_ms.
        NEVER returns a stale cached frame on timeout or failure.
        """
        deadline = time.perf_counter() + (timeout_ms / 1000.0)
        while True:
            frame = self.capture(monitor_index=monitor_index)
            if frame is not None and frame.timestamp_ms >= after_ms:
                return frame
            if time.perf_counter() >= deadline:
                return None
            time.sleep(0.02)

    def should_send_frame(self, frame: CapturedFrame, ui_fingerprint: str = "", force: bool = False) -> bool:
        """Send only when forced (post-action), screen visually changed, or UI tree fingerprint changed."""
        if force or self._last_sent_hash is None:
            self._last_sent_hash = frame.visual_hash
            self._last_sent_fingerprint = ui_fingerprint
            return True
        visual_changed = hamming_distance(frame.visual_hash, self._last_sent_hash) >= self.dhash_threshold
        ui_changed = bool(ui_fingerprint) and ui_fingerprint != self._last_sent_fingerprint
        if visual_changed or ui_changed:
            self._last_sent_hash = frame.visual_hash
            self._last_sent_fingerprint = ui_fingerprint
            return True
        return False
