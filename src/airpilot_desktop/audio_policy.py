"""WASAPI audio policy: PCM16 resampling, buffer-drain Half-Duplex 400ms speaker gate, and lock-screen 0-byte cutoff."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
import math
import re
import threading

import numpy as np

GEMINI_IN_RATE = 16_000
GEMINI_OUT_RATE = 24_000
DEFAULT_HALF_DUPLEX_TAIL_MS = 400.0

_HEADSET_PATTERNS = re.compile(
    r"(?i)(headphone|headset|earbud|earphone|airpods|galaxy\s*buds|\bbuds\b|hands-free|\bhfp\b|"
    r"bluetooth|usb\s*audio|usb\s*headset|jabra|sony\s*w[hf]|bose|hyperx|arctis|sennheiser|"
    r"soundcore|jbl|beats|plantronics|poly\s*blackwire|logitech\s*g\d|razer\s*blackshark)"
)


class AudioOutputKind(str, Enum):
    SPEAKER = "SPEAKER"
    HEADSET_OR_HEADPHONES = "HEADSET_OR_HEADPHONES"


@dataclass(frozen=True)
class AudioDeviceProfile:
    name: str
    sample_rate: int
    channels: int
    output_kind: AudioOutputKind


def classify_output_device(device_name: str) -> AudioOutputKind:
    """Classify a Windows output endpoint as HEADSET_OR_HEADPHONES vs SPEAKER (defaults safely to SPEAKER)."""
    if _HEADSET_PATTERNS.search(device_name or ""):
        return AudioOutputKind.HEADSET_OR_HEADPHONES
    return AudioOutputKind.SPEAKER


def compute_rms_dbfs(pcm16_bytes: bytes) -> float:
    """Compute RMS level in dBFS for mono PCM16 bytes (-inf for silence)."""
    if not pcm16_bytes or len(pcm16_bytes) < 2:
        return float("-inf")
    samples = np.frombuffer(pcm16_bytes, dtype="<i2").astype(np.float64)
    mean_sq = float(np.mean(samples * samples))
    if mean_sq <= 0.0:
        return float("-inf")
    rms = math.sqrt(mean_sq) / 32768.0
    return 20.0 * math.log10(max(rms, 1e-12))


def resample_pcm16(pcm_bytes: bytes, src_rate: int, dst_rate: int) -> bytes:
    """Resample mono little-endian signed 16-bit PCM between device native rate (48k/44.1k/16k HFP) and Gemini Live."""
    if src_rate <= 0 or dst_rate <= 0:
        raise ValueError(f"Sample rates must be positive (src={src_rate}, dst={dst_rate})")
    if not pcm_bytes or src_rate == dst_rate:
        return pcm_bytes
    if len(pcm_bytes) % 2 != 0:
        raise ValueError("PCM16 buffer length must be even")

    samples = np.frombuffer(pcm_bytes, dtype="<i2")
    src_len = samples.shape[0]
    if src_len == 0:
        return b""
    if src_len == 1:
        dst_len = max(1, round(dst_rate / src_rate))
        return np.full(dst_len, samples[0], dtype="<i2").tobytes()

    dst_len = max(1, round(src_len * dst_rate / src_rate))
    src_idx = np.linspace(0.0, float(src_len - 1), num=dst_len, dtype=np.float64)
    interp = np.interp(src_idx, np.arange(src_len, dtype=np.float64), samples.astype(np.float64))
    clipped = np.clip(np.rint(interp), -32768, 32767).astype("<i2")
    return clipped.tobytes()


class HalfDuplexGate:
    """
    Thread-safe, buffer-drain-aware Half-Duplex 400ms echo gate:
    - ENABLED on laptop internal/external speakers (prevents self-interruption).
    - Keeps mic closed for the ENTIRE duration the playback buffer is non-empty, and starts
      the 400ms tail countdown ONLY AFTER the actual WASAPI playback buffer finishes draining
      (plus DAC hardware latency), NOT when the last WebSocket packet arrives.
    - DISABLED automatically when output switches to USB/Bluetooth headset/headphones.
    - ALWAYS blocks (0 bytes) when Windows workstation is locked (Win+L).
    """

    def __init__(
        self,
        output_device_name: str = "Speakers (Realtek Audio)",
        tail_ms: float = DEFAULT_HALF_DUPLEX_TAIL_MS,
    ) -> None:
        self._lock = threading.Lock()
        self.tail_ms = tail_ms
        self._output_device_name = output_device_name
        self._output_kind = classify_output_device(output_device_name)
        self._playback_buffer_active: bool = False
        self._gate_until_ms: float = 0.0

    @property
    def output_kind(self) -> AudioOutputKind:
        with self._lock:
            return self._output_kind

    @property
    def output_device_name(self) -> str:
        with self._lock:
            return self._output_device_name

    @property
    def gate_enabled(self) -> bool:
        with self._lock:
            return self._output_kind == AudioOutputKind.SPEAKER

    @property
    def playback_active(self) -> bool:
        with self._lock:
            return self._playback_buffer_active

    def set_output_device(self, device_name: str) -> AudioOutputKind:
        with self._lock:
            self._output_device_name = device_name
            self._output_kind = classify_output_device(device_name)
            if self._output_kind != AudioOutputKind.SPEAKER:
                self._playback_buffer_active = False
                self._gate_until_ms = 0.0
            return self._output_kind

    def on_playback_enqueued(self) -> None:
        """Called when PCM audio is pushed into the WASAPI playback ring buffer."""
        with self._lock:
            if self._output_kind == AudioOutputKind.SPEAKER:
                self._playback_buffer_active = True

    def on_playback_buffer_drained(self, now_ms: float, hardware_latency_ms: float = 0.0) -> None:
        """
        Called by the WASAPI playback callback the exact moment the output ring buffer empties.
        Starts the 400ms echo tail countdown after actual playback drain + DAC latency.
        """
        with self._lock:
            self._playback_buffer_active = False
            if self._output_kind == AudioOutputKind.SPEAKER:
                until = now_ms + max(0.0, hardware_latency_ms) + self.tail_ms
                if until > self._gate_until_ms:
                    self._gate_until_ms = until

    def on_playback_chunk(self, pcm24k_bytes: bytes, now_ms: float, sample_rate: int = GEMINI_OUT_RATE) -> None:
        """Convenience helper when running without a live ring buffer (estimates drain = now + chunk_duration)."""
        if not pcm24k_bytes:
            return
        with self._lock:
            if self._output_kind != AudioOutputKind.SPEAKER:
                return
            num_samples = len(pcm24k_bytes) // 2
            duration_ms = (num_samples / float(sample_rate)) * 1000.0
            until = now_ms + duration_ms + self.tail_ms
            if until > self._gate_until_ms:
                self._gate_until_ms = until

    def flush_playback(self) -> None:
        with self._lock:
            self._playback_buffer_active = False
            self._gate_until_ms = 0.0

    def is_mic_gated(self, now_ms: float) -> bool:
        with self._lock:
            if self._output_kind != AudioOutputKind.SPEAKER:
                return False
            return self._playback_buffer_active or now_ms < self._gate_until_ms

    def filter_mic_chunk(self, pcm_bytes: bytes, now_ms: float, locked: bool = False) -> bytes:
        """Return pcm_bytes if allowed, or b'' (0 bytes) if locked or inside Half-Duplex playback/tail."""
        if locked or not pcm_bytes:
            return b""
        with self._lock:
            if self._output_kind == AudioOutputKind.SPEAKER and (
                self._playback_buffer_active or now_ms < self._gate_until_ms
            ):
                return b""
            return pcm_bytes
