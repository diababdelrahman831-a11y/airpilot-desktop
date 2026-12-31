"""Unit tests for WASAPI PCM16 resampling and auto-switching Half-Duplex 400ms speaker gate."""

from __future__ import annotations

import numpy as np

from airpilot_desktop.audio_policy import (
    AudioOutputKind,
    GEMINI_IN_RATE,
    GEMINI_OUT_RATE,
    HalfDuplexGate,
    classify_output_device,
    resample_pcm16,
)


def test_resample_48khz_to_16khz_and_24khz_to_48khz_and_hfp_passthrough() -> None:
    # 20ms at 48kHz = 960 samples -> 20ms at 16kHz = 320 samples
    t = np.arange(960, dtype=np.float64) / 48_000.0
    sine_48k = (np.sin(2.0 * np.pi * 440.0 * t) * 12000.0).astype("<i2").tobytes()
    out_16k = resample_pcm16(sine_48k, 48_000, GEMINI_IN_RATE)
    assert len(out_16k) == 320 * 2

    # 20ms at 24kHz = 480 samples -> 20ms at 48kHz = 960 samples
    t24 = np.arange(480, dtype=np.float64) / 24_000.0
    sine_24k = (np.sin(2.0 * np.pi * 440.0 * t24) * 10000.0).astype("<i2").tobytes()
    out_48k = resample_pcm16(sine_24k, GEMINI_OUT_RATE, 48_000)
    assert len(out_48k) == 960 * 2

    # Bluetooth HFP 16kHz -> 16kHz is zero-copy passthrough
    hfp_16k = out_16k
    assert resample_pcm16(hfp_16k, 16_000, GEMINI_IN_RATE) is hfp_16k


def test_half_duplex_400ms_enabled_on_speakers_and_disabled_on_usb_or_bt_headset() -> None:
    assert classify_output_device("Speakers (Realtek(R) Audio)") == AudioOutputKind.SPEAKER
    assert classify_output_device("Headphones (Sony WH-1000XM4 Stereo)") == AudioOutputKind.HEADSET_OR_HEADPHONES
    assert classify_output_device("Headset (AirPods Pro Hands-Free)") == AudioOutputKind.HEADSET_OR_HEADPHONES
    assert classify_output_device("USB Audio Device (HyperX Cloud)") == AudioOutputKind.HEADSET_OR_HEADPHONES

    gate = HalfDuplexGate("Speakers (Realtek(R) Audio)", tail_ms=400.0)
    assert gate.gate_enabled is True

    # 100ms of 24kHz playback at t=1000ms -> gate closes until 1000 + 100 + 400 = 1500ms
    playback_100ms = b"\x01\x00" * 2400
    mic_chunk = b"\x10\x00" * 320
    gate.on_playback_chunk(playback_100ms, now_ms=1000.0)

    assert gate.filter_mic_chunk(mic_chunk, now_ms=1050.0) == b""
    assert gate.filter_mic_chunk(mic_chunk, now_ms=1499.0) == b""
    assert gate.filter_mic_chunk(mic_chunk, now_ms=1500.0) == mic_chunk

    # Switching to Bluetooth/USB headset disables Half-Duplex gate automatically
    gate.set_output_device("Headset (Jabra Evolve2 USB)")
    assert gate.gate_enabled is False
    gate.on_playback_chunk(playback_100ms, now_ms=2000.0)
    assert gate.filter_mic_chunk(mic_chunk, now_ms=2050.0) == mic_chunk

    # Lock screen (Win+L) ALWAYS cuts mic to 0 bytes even on headset
    assert gate.filter_mic_chunk(mic_chunk, now_ms=2050.0, locked=True) == b""
