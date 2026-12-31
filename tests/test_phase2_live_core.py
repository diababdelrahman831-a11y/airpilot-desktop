"""Phase 2 unit tests: buffer-drain Half-Duplex 400ms gate, Gemini Live protocol, secret hygiene, Kill Switch <100ms, Win+L 0B."""

from __future__ import annotations

import asyncio
import base64
import json
from pathlib import Path
import time
from typing import Any

import pytest

from airpilot_desktop.audio_engine import SelectedAudioEndpoints, WasapiAudioEngine
from airpilot_desktop.audio_policy import HalfDuplexGate
from airpilot_desktop.config import DesktopConfig, load_config, sanitize_secret
from airpilot_desktop.gemini_live import GeminiLiveProvider, build_setup_payload, build_ws_url
from airpilot_desktop.models import ActionResult, Rect, UiSnapshot, WindowInfo
from airpilot_desktop.prompts import DESKTOP_LIVE_SYSTEM_PROMPT, LIVE_TOOL_DECLARATIONS
from airpilot_desktop.provider import ProviderCallbacks, ProviderConfig, ToolCallEvent, VoiceVisionProvider
from airpilot_desktop.screen_lock import SessionLockGuard, WTS_SESSION_LOCK, WTS_SESSION_UNLOCK
from airpilot_desktop.session import LiveDesktopSession


def test_half_duplex_400ms_tail_starts_only_after_playback_buffer_drains() -> None:
    gate = HalfDuplexGate("Speakers (Realtek(R) Audio)", tail_ms=400.0)
    mic = b"\x22\x00" * 320

    # Assistant audio enters ring buffer -> mic stays closed indefinitely while buffer is non-empty
    gate.on_playback_enqueued()
    assert gate.playback_active is True
    assert gate.filter_mic_chunk(mic, now_ms=1000.0) == b""
    assert gate.filter_mic_chunk(mic, now_ms=3500.0) == b""  # Still closed 2.5s later until buffer drains!

    # Buffer drains at t=4000ms with 20ms hardware DAC latency -> tail closes mic until 4420ms
    gate.on_playback_buffer_drained(now_ms=4000.0, hardware_latency_ms=20.0)
    assert gate.playback_active is False
    assert gate.filter_mic_chunk(mic, now_ms=4000.0) == b""
    assert gate.filter_mic_chunk(mic, now_ms=4419.0) == b""
    assert gate.filter_mic_chunk(mic, now_ms=4420.0) == mic

    # Switch to Jabra headset -> gate auto-disables even if playback enqueued
    gate.set_output_device("Headphones (Jabra Evolve 75 SE)")
    assert gate.gate_enabled is False
    gate.on_playback_enqueued()
    assert gate.filter_mic_chunk(mic, now_ms=5000.0) == mic


def test_wasapi_output_callback_triggers_drain_only_when_ring_buffer_empties() -> None:
    guard = SessionLockGuard(initially_locked=False)
    engine = WasapiAudioEngine(lock_guard=guard, on_mic_pcm16k=lambda _b: None, tail_ms=400.0)
    engine._running = True
    engine.endpoints = SelectedAudioEndpoints("Windows WASAPI", 1, "Mic", 48000, 2, "Speakers (Realtek Audio)", 24000)
    engine.gate.set_output_device("Speakers (Realtek Audio)")

    # Enqueue 400 samples (800 bytes) -> 2 callbacks of 200 frames each
    engine.play_pcm24k(b"\x01\x00" * 400)
    assert engine.gate.playback_active is True
    assert engine.drain_events == 0

    buf1 = bytearray(400)
    engine._on_output_callback(buf1, 200, None, None)
    assert engine.queued_playback_bytes() == 400
    assert engine.drain_events == 0
    assert engine.gate.playback_active is True  # Not drained yet!

    buf2 = bytearray(400)
    engine._on_output_callback(buf2, 200, None, None)
    assert engine.queued_playback_bytes() == 0
    assert engine.drain_events == 1
    assert engine.gate.playback_active is False
    assert engine.gate.is_mic_gated(time.monotonic() * 1000.0) is True  # Inside 400ms tail now!


def test_gemini_live_setup_payload_parsing_and_secret_hygiene(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_key = "AIzaSyTestFakeKey1234567890abcdef"
    env_file = tmp_path / ".env"
    env_file.write_text(f"GEMINI_API_KEY={fake_key}\n", encoding="utf-8")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)

    cfg = load_config(env_path=env_file)
    assert cfg.gemini_api_key == fake_key
    assert cfg.model == "gemini-2.5-flash-native-audio-preview-12-2025"
    assert ProviderConfig().model == "gemini-2.5-flash-native-audio-preview-12-2025"
    assert fake_key not in repr(cfg)
    assert "[REDACTED_API_KEY]" in sanitize_secret(f"HTTP 403 key={fake_key}", fake_key)
    assert fake_key not in sanitize_secret(f"Error with {fake_key}")

    ws_url = build_ws_url(cfg.base_url)
    assert ws_url.startswith("wss://")
    assert "BidiGenerateContent" in ws_url
    assert fake_key not in ws_url

    setup = build_setup_payload(
        model=cfg.model,
        system_instruction=DESKTOP_LIVE_SYSTEM_PROMPT,
        tool_declarations=LIVE_TOOL_DECLARATIONS,
        silence_duration_ms=cfg.silence_duration_ms,
        start_sensitivity=cfg.start_sensitivity,
    )["setup"]
    assert setup["model"] == "models/gemini-2.5-flash-native-audio-preview-12-2025"
    vad = setup["realtimeInputConfig"]["automaticActivityDetection"]
    assert vad["silenceDurationMs"] == 500
    assert vad["startOfSpeechSensitivity"] == "START_SENSITIVITY_LOW"
    assert vad["endOfSpeechSensitivity"] == "END_SENSITIVITY_HIGH"
    assert setup["generationConfig"]["responseModalities"] == ["AUDIO"]

    events: list[tuple[str, Any]] = []

    class _Cb:
        def on_ready(self) -> None: events.append(("ready", True))
        def on_audio_out(self, pcm24k: bytes) -> None: events.append(("audio", pcm24k))
        def on_assistant_transcript(self, text: str) -> None: events.append(("out_tx", text))
        def on_user_transcript(self, text: str, is_final: bool) -> None: events.append(("in_tx", (text, is_final)))
        def on_tool_call(self, call: ToolCallEvent) -> None: events.append(("tool", call))
        def on_interrupted(self) -> None: events.append(("interrupted", True))
        def on_error(self, message: str) -> None: events.append(("error", message))
        def on_closed(self) -> None: events.append(("closed", True))

    prov = GeminiLiveProvider(fake_key, ProviderConfig(), _Cb())
    prov.handle_server_message(json.dumps({"setupComplete": {}}))
    prov.handle_server_message(json.dumps({
        "toolCall": {"functionCalls": [{"id": "c1", "name": "read_screen", "args": {}}]}
    }))
    prov.handle_server_message(json.dumps({
        "serverContent": {
            "modelTurn": {"parts": [{"inlineData": {"data": base64.b64encode(b"\x01\x02\x03\x04").decode("ascii")}}]},
            "outputTranscription": {"text": "تم"},
        }
    }))
    prov.handle_server_message(json.dumps({"serverContent": {"interrupted": True}}))
    prov.handle_server_message(json.dumps({"error": {"message": f"invalid {fake_key}"}}))

    kinds = [k for k, _ in events]
    assert kinds == ["ready", "tool", "out_tx", "audio", "interrupted", "error"]
    err_msg = dict(events)["error"]
    assert fake_key not in err_msg
    assert "[REDACTED_API_KEY]" in err_msg


class _MockProvider(VoiceVisionProvider):
    def __init__(self, config: ProviderConfig, callbacks: ProviderCallbacks) -> None:
        super().__init__(config, callbacks)
        self.sent_audio: list[bytes] = []
        self.sent_tool_responses: list[tuple[str, str, dict[str, Any]]] = []
        self.closed = False

    async def connect(self, system_prompt: str, tool_declarations: list[dict[str, Any]]) -> None:
        self.callbacks.on_ready()

    async def send_audio(self, pcm16k: bytes) -> bool:
        if self.closed:
            return False
        self.sent_audio.append(pcm16k)
        return True

    async def send_screen_frame(self, image_bytes: bytes, mime_type: str) -> bool:
        return not self.closed

    async def send_tool_response(self, call_id: str, name: str, payload: dict[str, Any]) -> bool:
        self.sent_tool_responses.append((call_id, name, payload))
        return True

    async def close(self) -> None:
        self.closed = True


class _MockAudio:
    def __init__(self, output_name: str = "Speakers (Realtek Audio)") -> None:
        self.gate = HalfDuplexGate(output_name, tail_ms=400.0)
        self.is_running = False
        self.stopped = False
        self.flushed = 0
        self.locked_chunks_dropped = 0
        self.gate_chunks_dropped = 0

    def start(self) -> SelectedAudioEndpoints:
        self.is_running = True
        return SelectedAudioEndpoints("Windows WASAPI", 1, "Mic", 48000, 2, self.gate.output_device_name, 48000)

    def play_pcm24k(self, pcm24k: bytes) -> None:
        self.gate.on_playback_enqueued()

    def flush_playback(self) -> None:
        self.flushed += 1
        self.gate.flush_playback()

    def stop(self) -> None:
        self.is_running = False
        self.stopped = True


class _NoopLockMonitor:
    def __init__(self) -> None:
        self.guard = SessionLockGuard(initially_locked=False)

    def start(self) -> bool:
        return True

    def stop(self) -> None:
        pass


@pytest.mark.asyncio
async def test_live_session_win_l_zero_bytes_and_kill_switch_under_100ms() -> None:
    lock_mon = _NoopLockMonitor()
    mock_audio = _MockAudio()
    created: list[_MockProvider] = []

    def factory(cfg: ProviderConfig, cb: ProviderCallbacks) -> _MockProvider:
        p = _MockProvider(cfg, cb)
        created.append(p)
        return p

    session = LiveDesktopSession(
        config=DesktopConfig(gemini_api_key="test-key"),
        enable_overlay=False,
        enable_hotkey=False,
        enable_screen_pump=False,
        provider_factory=factory,
        audio_engine=mock_audio,
        lock_monitor=lock_mon,  # type: ignore[arg-type]
    )

    async def drive() -> None:
        await asyncio.sleep(0.03)
        # 1. Unlocked mic audio reaches provider
        session._on_mic_pcm16k(b"\x11\x00" * 320)
        await asyncio.sleep(0.02)
        assert len(created[0].sent_audio) == 1

        # 2. Win+L (WTS_SESSION_LOCK) -> flushes playback & guarantees 0 bytes sent while locked
        lock_mon.guard.on_wts_event(WTS_SESSION_LOCK)
        before_count = len(created[0].sent_audio)
        for _ in range(10):
            session._on_mic_pcm16k(b"\x22\x00" * 320)
        await asyncio.sleep(0.02)
        assert len(created[0].sent_audio) == before_count  # ZERO bytes sent while locked!
        assert mock_audio.flushed >= 1

        # 3. Unlock -> mic resumes automatically (post_unlock_resumed=True) + grounding counters
        lock_mon.guard.on_wts_event(WTS_SESSION_UNLOCK)
        session._on_mic_pcm16k(b"\x33\x00" * 320)
        await asyncio.sleep(0.02)
        session.on_user_transcript("افتح كروم", True)
        session.on_assistant_transcript("تم فتحته دلوقتي")  # Claim without tool call!
        assert session.telemetry.no_tool_action_claims == 1

        # 4. Kill Switch must stop audio & provider in < 100ms
        session.request_stop_sync("kill_hotkey", time.perf_counter())

    driver_task = asyncio.create_task(drive())
    telemetry = await session.run(duration_sec=2.0)
    await driver_task

    assert telemetry.audio_bytes_sent == 1280
    assert telemetry.audio_bytes_while_locked == 0
    assert telemetry.audio_bytes_after_unlock == 640
    assert telemetry.post_unlock_resumed is True
    assert telemetry.post_unlock_resume_latency_ms is not None
    assert 0.0 <= telemetry.post_unlock_resume_latency_ms < 500.0
    assert telemetry.gate_sent_rms_dbfs == "-Infinity"
    assert telemetry.locked_chunks_dropped >= 10
    assert telemetry.lock_events == 1
    assert telemetry.unlock_events == 1
    assert telemetry.stop_source == "kill_hotkey"
    assert telemetry.stop_latency_ms < 100.0
    assert mock_audio.stopped is True
    assert created[0].closed is True


@pytest.mark.asyncio
async def test_gemini_live_provider_sends_jpeg_screen_frames_by_default() -> None:
    sent_payloads: list[dict[str, Any]] = []

    class _FakeWs:
        async def send(self, data: str) -> None:
            sent_payloads.append(json.loads(data))

    class _NoopCb:
        def on_ready(self) -> None: ...
        def on_audio_out(self, pcm24k: bytes) -> None: ...
        def on_assistant_transcript(self, text: str) -> None: ...
        def on_user_transcript(self, text: str, is_final: bool) -> None: ...
        def on_tool_call(self, call: ToolCallEvent) -> None: ...
        def on_interrupted(self) -> None: ...
        def on_error(self, message: str) -> None: ...
        def on_closed(self) -> None: ...

    prov = GeminiLiveProvider("AIzaSyTestFakeKey1234567890abcdef", ProviderConfig(), _NoopCb())
    prov._ws = _FakeWs()
    prov._ready = True

    ok = await prov.send_screen_frame(b"\xff\xd8\xff\xe0fakejpeg")
    assert ok is True
    assert len(sent_payloads) == 1
    assert sent_payloads[0]["realtimeInput"]["video"]["mimeType"] == "image/jpeg"
