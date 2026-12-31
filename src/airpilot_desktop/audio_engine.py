"""Windows WASAPI real-time audio engine with automatic resampling and buffer-drain Half-Duplex 400ms gate."""

from __future__ import annotations

from dataclasses import dataclass
import re
import threading
import time
from typing import Any, Callable

import sounddevice as sd

from airpilot_desktop.audio_policy import (
    DEFAULT_HALF_DUPLEX_TAIL_MS,
    GEMINI_IN_RATE,
    GEMINI_OUT_RATE,
    HalfDuplexGate,
    compute_rms_dbfs,
    resample_pcm16,
)
from airpilot_desktop.screen_lock import SessionLockGuard


@dataclass(frozen=True)
class SelectedAudioEndpoints:
    host_api: str
    input_index: int
    input_name: str
    input_rate: int
    output_index: int
    output_name: str
    output_rate: int
    output_channels: int = 1
    bt_a2dp_hfp_decoupled: bool = False
    bt_guard_note: str = ""


_BT_DEVICE_LABEL_RE = re.compile(r"\(([^()]+)\)\s*$")


def _extract_device_label(name: str) -> str:
    m = _BT_DEVICE_LABEL_RE.search((name or "").strip())
    return m.group(1).strip().lower() if m else ""


def is_bt_a2dp_hfp_collision(in_name: str, in_rate: int, out_name: str, out_rate: int) -> bool:
    """
    Detect Windows 11 Bluetooth A2DP/HFP same-device collision:
    opening a Bluetooth A2DP stereo output (`Headphones (X)` >= 44.1kHz) simultaneously with
    its HFP Hands-Free mic (`Headset (X)` <= 16kHz) causes silent mic/output on Windows 11.
    """
    in_l = (in_name or "").lower()
    out_l = (out_name or "").lower()
    if "headphones" not in out_l or out_rate < 44_100:
        return False
    if "headset" not in in_l and "hands-free" not in in_l and in_rate > 16_000:
        return False
    in_dev = _extract_device_label(in_name)
    out_dev = _extract_device_label(out_name)
    return bool(in_dev and out_dev and in_dev == out_dev)


def resolve_bt_a2dp_hfp_conflict(
    in_info: dict[str, Any],
    out_info: dict[str, Any],
    wasapi_input_candidates: list[dict[str, Any]],
) -> tuple[dict[str, Any], bool, str]:
    """
    If `in_info` + `out_info` triggers a Windows 11 Bluetooth A2DP/HFP collision on the same headset,
    automatically decouple input to the best non-Bluetooth local WASAPI microphone so A2DP playback
    and mic capture work simultaneously without silence.
    """
    in_name = str(in_info.get("name", ""))
    out_name = str(out_info.get("name", ""))
    in_rate = int(round(float(in_info.get("default_samplerate", 16000))))
    out_rate = int(round(float(out_info.get("default_samplerate", 48000))))
    if not is_bt_a2dp_hfp_collision(in_name, in_rate, out_name, out_rate):
        return in_info, False, ""

    bt_label = _extract_device_label(out_name)
    for cand in wasapi_input_candidates:
        cand_name = str(cand.get("name", ""))
        if bt_label and bt_label in cand_name.lower():
            continue
        if "hands-free" in cand_name.lower() or "headset (" in cand_name.lower():
            continue
        note = (
            f"Decoupled input from Bluetooth HFP '{in_name}' ({in_rate}Hz) to "
            f"'{cand_name}' ({int(round(float(cand.get('default_samplerate', 48000))))}Hz) "
            f"to prevent Windows 11 A2DP/HFP silence with '{out_name}'."
        )
        return cand, True, note
    return in_info, False, f"Warning: A2DP/HFP collision detected on '{out_name}' with no fallback local mic."


def select_wasapi_endpoints(
    input_device: int | str | None = None,
    output_device: int | str | None = None,
) -> SelectedAudioEndpoints:
    """Resolve Windows WASAPI default (or requested) input/output endpoints and their native sample rates."""
    host_apis = sd.query_hostapis()
    wasapi_idx = next((i for i, a in enumerate(host_apis) if "WASAPI" in str(a.get("name", "")).upper()), None)
    wasapi = host_apis[wasapi_idx] if wasapi_idx is not None else None

    def_in = int(wasapi["default_input_device"]) if wasapi and wasapi["default_input_device"] >= 0 else int(sd.default.device[0])
    def_out = int(wasapi["default_output_device"]) if wasapi and wasapi["default_output_device"] >= 0 else int(sd.default.device[1])

    in_idx = def_in if input_device is None else input_device
    out_idx = def_out if output_device is None else output_device

    in_info = dict(sd.query_devices(in_idx, "input"))
    out_info = dict(sd.query_devices(out_idx, "output"))

    wasapi_inputs: list[dict[str, Any]] = []
    for i, dev in enumerate(sd.query_devices()):
        if (wasapi_idx is None or dev["hostapi"] == wasapi_idx) and int(dev.get("max_input_channels", 0)) > 0:
            item = dict(dev)
            item["index"] = i
            wasapi_inputs.append(item)

    resolved_in, decoupled, note = resolve_bt_a2dp_hfp_conflict(in_info, out_info, wasapi_inputs)

    out_channels = 2 if int(out_info.get("max_output_channels", 1)) >= 2 else 1

    return SelectedAudioEndpoints(
        host_api=str(wasapi["name"]) if wasapi else "default",
        input_index=int(resolved_in["index"]),
        input_name=str(resolved_in["name"]),
        input_rate=int(round(float(resolved_in["default_samplerate"]))),
        output_index=int(out_info["index"]),
        output_name=str(out_info["name"]),
        output_rate=int(round(float(out_info["default_samplerate"]))),
        output_channels=out_channels,
        bt_a2dp_hfp_decoupled=decoupled,
        bt_guard_note=note,
    )


class WasapiAudioEngine:
    """
    Full-duplex WASAPI audio engine with:
    - Automatic resampling: native in_rate (e.g., 48k/44.1k/16k HFP) -> 16kHz PCM16 for Gemini Live
    - Automatic resampling: 24kHz PCM16 from Gemini Live -> native out_rate for WASAPI playback
    - Buffer-drain-aware Half-Duplex 400ms gate (ON for laptop speakers, OFF for USB/Bluetooth headsets)
    - Hard 0-byte mic cutoff whenever `lock_guard.is_locked` (Win+L) is True
    - Instant abort-based stop (<20ms) for Kill Switch responsiveness
    """

    def __init__(
        self,
        lock_guard: SessionLockGuard,
        on_mic_pcm16k: Callable[[bytes], None],
        input_device: int | str | None = None,
        output_device: int | str | None = None,
        tail_ms: float = DEFAULT_HALF_DUPLEX_TAIL_MS,
        block_ms: int = 20,
    ) -> None:
        self.lock_guard = lock_guard
        self._on_mic_pcm16k = on_mic_pcm16k
        self._requested_in = input_device
        self._requested_out = output_device
        self.block_ms = block_ms
        self.endpoints: SelectedAudioEndpoints | None = None
        self.gate = HalfDuplexGate(tail_ms=tail_ms)

        self._play_lock = threading.Lock()
        self._play_buf = bytearray()
        self._had_audio_in_buf = False

        self._in_stream: sd.RawInputStream | None = None
        self._out_stream: sd.RawOutputStream | None = None
        self._running = False
        self._muted = False

        # Telemetry counters
        self.audio_bytes_sent: int = 0
        self.audio_bytes_while_locked: int = 0
        self.locked_chunks_dropped: int = 0
        self.gate_chunks_dropped: int = 0
        self.gate_raw_rms_dbfs: float = float("-inf")
        self.gate_sent_rms_dbfs: float = float("-inf")
        self.last_rms_dbfs: float = float("-inf")
        self.drain_events: int = 0

    @property
    def is_running(self) -> bool:
        return self._running

    def start(self) -> SelectedAudioEndpoints:
        if self._running and self.endpoints is not None:
            return self.endpoints

        ep = select_wasapi_endpoints(self._requested_in, self._requested_out)
        self.endpoints = ep
        self.gate.set_output_device(ep.output_name)
        self._running = True
        self._muted = False

        in_block = max(160, round(ep.input_rate * (self.block_ms / 1000.0)))
        out_block = max(160, round(ep.output_rate * (self.block_ms / 1000.0)))

        self._out_stream = sd.RawOutputStream(
            samplerate=ep.output_rate,
            blocksize=out_block,
            device=ep.output_index,
            channels=ep.output_channels,
            dtype="int16",
            latency="low",
            callback=self._on_output_callback,
        )
        self._in_stream = sd.RawInputStream(
            samplerate=ep.input_rate,
            blocksize=in_block,
            device=ep.input_index,
            channels=1,
            dtype="int16",
            latency="low",
            callback=self._on_input_callback,
        )
        self._out_stream.start()
        self._in_stream.start()
        return ep

    def set_muted(self, muted: bool) -> None:
        self._muted = muted

    def play_pcm24k(self, pcm24k_bytes: bytes) -> None:
        """Queue 24kHz assistant audio into the WASAPI playback ring buffer (mono or duplicated stereo)."""
        if not self._running or not pcm24k_bytes or self.lock_guard.is_locked:
            return
        ep = self.endpoints
        out_rate = ep.output_rate if ep else GEMINI_OUT_RATE
        out_channels = ep.output_channels if ep else 1
        resampled = resample_pcm16(pcm24k_bytes, GEMINI_OUT_RATE, out_rate)
        if not resampled:
            return
        if out_channels == 2:
            import numpy as np
            mono = np.frombuffer(resampled, dtype="<i2")
            stereo = np.repeat(mono, 2)
            payload = stereo.tobytes()
        else:
            payload = resampled
        with self._play_lock:
            self._play_buf.extend(payload)
            self._had_audio_in_buf = True
        self.gate.on_playback_enqueued()

    def flush_playback(self) -> None:
        """Immediately clear queued playback audio (used on barge-in, lock, or Kill Switch)."""
        with self._play_lock:
            self._play_buf.clear()
            self._had_audio_in_buf = False
        self.gate.flush_playback()

    def queued_playback_bytes(self) -> int:
        with self._play_lock:
            return len(self._play_buf)

    def stop(self) -> None:
        """Abort and release WASAPI streams immediately (<20ms)."""
        self._running = False
        self.flush_playback()
        for stream in (self._in_stream, self._out_stream):
            if stream is not None:
                try:
                    stream.abort()
                except Exception:
                    pass
                try:
                    stream.close()
                except Exception:
                    pass
        self._in_stream = None
        self._out_stream = None

    def _on_output_callback(self, outdata: Any, frames: int, time_info: Any, _status: Any) -> None:
        out_channels = self.endpoints.output_channels if self.endpoints else 1
        needed = frames * 2 * out_channels  # int16 = 2 bytes per sample per channel
        drained_now = False
        with self._play_lock:
            avail = len(self._play_buf)
            if avail >= needed:
                outdata[:] = self._play_buf[:needed]
                del self._play_buf[:needed]
                if len(self._play_buf) == 0 and self._had_audio_in_buf:
                    self._had_audio_in_buf = False
                    drained_now = True
            elif avail > 0:
                outdata[:avail] = self._play_buf
                outdata[avail:] = b"\x00" * (needed - avail)
                self._play_buf.clear()
                if self._had_audio_in_buf:
                    self._had_audio_in_buf = False
                    drained_now = True
            else:
                outdata[:] = b"\x00" * needed

        if drained_now:
            now_ms = time.monotonic() * 1000.0
            dac_latency_ms = 0.0
            try:
                dac_latency_ms = max(0.0, (float(time_info.outputBufferDacTime) - float(time_info.currentTime)) * 1000.0)
            except Exception:
                dac_latency_ms = 0.0
            self.drain_events += 1
            self.gate.on_playback_buffer_drained(now_ms=now_ms, hardware_latency_ms=dac_latency_ms)

    def _on_input_callback(self, indata: Any, _frames: int, _time_info: Any, _status: Any) -> None:
        if not self._running or self._muted:
            return
        if self.lock_guard.is_locked:
            self.locked_chunks_dropped += 1
            return

        raw = bytes(indata)
        ep = self.endpoints
        in_rate = ep.input_rate if ep else GEMINI_IN_RATE
        pcm16k = resample_pcm16(raw, in_rate, GEMINI_IN_RATE)
        now_ms = time.monotonic() * 1000.0
        allowed = self.gate.filter_mic_chunk(pcm16k, now_ms=now_ms, locked=self.lock_guard.is_locked)
        if not allowed:
            self.gate_chunks_dropped += 1
            raw_rms = compute_rms_dbfs(pcm16k)
            if raw_rms > self.gate_raw_rms_dbfs:
                self.gate_raw_rms_dbfs = raw_rms
            # 0 bytes transmitted while gated -> sent RMS stays -Infinity
            return

        # Re-check lock right before emitting to enforce strict 0-byte lock guarantee
        if self.lock_guard.is_locked:
            self.locked_chunks_dropped += 1
            return

        self.last_rms_dbfs = compute_rms_dbfs(allowed)
        self.audio_bytes_sent += len(allowed)
        try:
            self._on_mic_pcm16k(allowed)
        except Exception:
            pass
