"""Windows WASAPI real-time audio engine with automatic resampling and buffer-drain Half-Duplex 400ms gate."""

from __future__ import annotations

from dataclasses import dataclass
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


def select_wasapi_endpoints(
    input_device: int | str | None = None,
    output_device: int | str | None = None,
) -> SelectedAudioEndpoints:
    """Resolve Windows WASAPI default (or requested) input/output endpoints and their native sample rates."""
    host_apis = sd.query_hostapis()
    wasapi = next((a for a in host_apis if "WASAPI" in str(a.get("name", "")).upper()), None)

    def_in = int(wasapi["default_input_device"]) if wasapi and wasapi["default_input_device"] >= 0 else int(sd.default.device[0])
    def_out = int(wasapi["default_output_device"]) if wasapi and wasapi["default_output_device"] >= 0 else int(sd.default.device[1])

    in_idx = def_in if input_device is None else input_device
    out_idx = def_out if output_device is None else output_device

    in_info = sd.query_devices(in_idx, "input")
    out_info = sd.query_devices(out_idx, "output")

    return SelectedAudioEndpoints(
        host_api=str(wasapi["name"]) if wasapi else "default",
        input_index=int(in_info["index"]),
        input_name=str(in_info["name"]),
        input_rate=int(round(float(in_info["default_samplerate"]))),
        output_index=int(out_info["index"]),
        output_name=str(out_info["name"]),
        output_rate=int(round(float(out_info["default_samplerate"]))),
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
            channels=1,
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
        """Queue 24kHz assistant audio into the WASAPI playback ring buffer."""
        if not self._running or not pcm24k_bytes or self.lock_guard.is_locked:
            return
        ep = self.endpoints
        out_rate = ep.output_rate if ep else GEMINI_OUT_RATE
        resampled = resample_pcm16(pcm24k_bytes, GEMINI_OUT_RATE, out_rate)
        if not resampled:
            return
        with self._play_lock:
            self._play_buf.extend(resampled)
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
        needed = frames * 2  # mono int16 = 2 bytes per frame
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
