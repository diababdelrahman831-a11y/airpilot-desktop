"""Phase 3 acceptance-guard unit tests: BT A2DP/HFP conflict guard, UWP Calculator verification, and T0->T3 turn latency."""

from __future__ import annotations

import asyncio
import time
from typing import Any

import pytest

from airpilot_desktop.audio_engine import (
    SelectedAudioEndpoints,
    is_bt_a2dp_hfp_collision,
    resolve_bt_a2dp_hfp_conflict,
)
from airpilot_desktop.audio_policy import HalfDuplexGate
from airpilot_desktop.config import DesktopConfig
from airpilot_desktop.executor import WindowsExecutor
from airpilot_desktop.models import ActionStatus, CapturedFrame, Rect, UiElement, UiSnapshot, WindowInfo
from airpilot_desktop.provider import ProviderCallbacks, ProviderConfig, ToolCallEvent, VoiceVisionProvider
from airpilot_desktop.safety_gate import SafetyGate
from airpilot_desktop.screen_lock import SessionLockGuard
from airpilot_desktop.session import LiveDesktopSession


def test_bt_a2dp_hfp_collision_decouples_to_local_mic_and_toggles_half_duplex_gate() -> None:
    jabra_in = {"index": 14, "name": "Headset (Jabra Evolve 75 SE)", "default_samplerate": 16000.0, "max_input_channels": 1}
    jabra_out = {"index": 13, "name": "Headphones (Jabra Evolve 75 SE)", "default_samplerate": 44100.0, "max_output_channels": 2}
    realtek_in = {"index": 15, "name": "Microphone (Realtek(R) Audio)", "default_samplerate": 48000.0, "max_input_channels": 2}

    assert is_bt_a2dp_hfp_collision(jabra_in["name"], 16000, jabra_out["name"], 44100) is True
    assert is_bt_a2dp_hfp_collision(realtek_in["name"], 48000, jabra_out["name"], 44100) is False

    resolved, decoupled, note = resolve_bt_a2dp_hfp_conflict(jabra_in, jabra_out, [jabra_in, realtek_in])
    assert decoupled is True
    assert resolved["index"] == 15
    assert "Realtek" in resolved["name"]
    assert "A2DP/HFP" in note

    # Half-Duplex 400ms gate auto-disables on Jabra headset and auto-re-enables on laptop speakers
    gate = HalfDuplexGate("Speakers (Realtek(R) Audio)", tail_ms=400.0)
    assert gate.gate_enabled is True
    gate.set_output_device(jabra_out["name"])
    assert gate.gate_enabled is False
    gate.set_output_device("Speakers (Realtek(R) Audio)")
    assert gate.gate_enabled is True


def test_uwp_calculator_verifies_ok_via_applicationframehost_title() -> None:
    before = UiSnapshot(
        window=WindowInfo(1, "Desktop", "explorer.exe", 100, Rect(0, 0, 1920, 1080)),
        elements=(),
        captured_at_ms=1000,
        elapsed_ms=8.0,
    )
    after = UiSnapshot(
        window=WindowInfo(2, "Rechner", "ApplicationFrameHost.exe", 200, Rect(100, 100, 500, 700)),
        elements=(UiElement(1, "Button", "One", Rect(120, 400, 180, 450), clickable=True),),
        captured_at_ms=1200,
        elapsed_ms=19.5,
    )

    class _Uia:
        def __init__(self) -> None:
            self.i = 0
            self.snaps = [before, after, after]

        def extract_active_window(self) -> UiSnapshot:
            s = self.snaps[min(self.i, len(self.snaps) - 1)]
            self.i += 1
            return s

    class _Screen:
        def capture_fresh_frame(self, after_ms: int, timeout_ms: int = 250, monitor_index: int = 1) -> CapturedFrame:
            return CapturedFrame(b"\xff\xd8ok", "image/jpeg", 1280, 720, Rect(0, 0, 1920, 1080), after_ms + 5, 11)

    class _Driver:
        def click(self, physical_x: int, physical_y: int, virtual_bounds: Rect) -> bool: return True
        def scroll(self, delta: int) -> bool: return True
        def type_unicode(self, text: str, press_enter: bool = False) -> bool: return True
        def launch_app(self, command: str) -> bool: return command == "calc.exe"
        def open_uri(self, uri: str) -> bool: return True

    ex = WindowsExecutor(
        uia=_Uia(),  # type: ignore[arg-type]
        screen=_Screen(),  # type: ignore[arg-type]
        safety=SafetyGate(),
        lock_guard=SessionLockGuard(initially_locked=False),
        driver=_Driver(),
        verify_timeout_ms=250.0,
        verify_interval_ms=10.0,
    )
    res = ex.execute("open_app", {"query": "الحاسبة"})
    payload = res.to_tool_response()
    assert res.status == ActionStatus.VERIFIED_OK
    assert payload["verified"] is True
    assert payload["screenshot_fresh"] is True
    assert payload["uia_elapsed_ms"] == 19.5


def test_search_youtube_verifies_ok_even_when_chrome_tab_title_updates_while_loading() -> None:
    before = UiSnapshot(
        window=WindowInfo(1, "OpenBot", "OpenBot.exe", 100, Rect(0, 0, 1920, 1080)),
        elements=(),
        captured_at_ms=1000,
        elapsed_ms=20.0,
    )
    loading = UiSnapshot(
        window=WindowInfo(2, "youtube.com/results?search_query=n8n - Google Chrome", "chrome.exe", 200, Rect(0, 0, 1920, 1080)),
        elements=(UiElement(1, "Hyperlink", "n8n Video", Rect(10, 10, 200, 60), clickable=True),),
        captured_at_ms=1200,
        elapsed_ms=180.0,
    )
    loaded = UiSnapshot(
        window=WindowInfo(2, "(201) شرح n8n بالعربي - YouTube - Google Chrome", "chrome.exe", 200, Rect(0, 0, 1920, 1080)),
        elements=(UiElement(1, "Hyperlink", "n8n Video", Rect(10, 10, 200, 60), clickable=True),),
        captured_at_ms=1300,
        elapsed_ms=190.0,
    )

    class _Uia:
        def __init__(self) -> None:
            self.i = 0
            self.snaps = [before, loading, loaded]

        def extract_active_window(self) -> UiSnapshot:
            s = self.snaps[min(self.i, len(self.snaps) - 1)]
            self.i += 1
            return s

    class _Screen:
        def capture_fresh_frame(self, after_ms: int, timeout_ms: int = 250, monitor_index: int = 1) -> CapturedFrame:
            return CapturedFrame(b"\xff\xd8ok", "image/jpeg", 1280, 720, Rect(0, 0, 1920, 1080), after_ms + 5, 11)

    class _Driver:
        def click(self, physical_x: int, physical_y: int, virtual_bounds: Rect) -> bool: return True
        def scroll(self, delta: int) -> bool: return True
        def type_unicode(self, text: str, press_enter: bool = False) -> bool: return True
        def launch_app(self, command: str) -> bool: return True
        def open_uri(self, uri: str) -> bool: return "youtube.com" in uri

    ex = WindowsExecutor(
        uia=_Uia(),  # type: ignore[arg-type]
        screen=_Screen(),  # type: ignore[arg-type]
        safety=SafetyGate(),
        lock_guard=SessionLockGuard(initially_locked=False),
        driver=_Driver(),
        verify_timeout_ms=250.0,
        verify_interval_ms=10.0,
    )
    res = ex.execute("search_youtube", {"query": "شرح n8n بالعربي"})
    payload = res.to_tool_response()
    assert res.status == ActionStatus.VERIFIED_OK
    assert payload["verified"] is True
    assert payload["screenshot_fresh"] is True


def test_foreground_lock_recovery_activates_launched_window_behind_active_app() -> None:
    before = UiSnapshot(
        window=WindowInfo(1, "OpenBot", "OpenBot.exe", 100, Rect(0, 0, 1920, 1080)),
        elements=(),
        captured_at_ms=1000,
        elapsed_ms=20.0,
    )
    after = UiSnapshot(
        window=WindowInfo(2, "Rechner", "ApplicationFrameHost.exe", 200, Rect(100, 100, 500, 700)),
        elements=(UiElement(1, "Button", "One", Rect(120, 400, 180, 450), clickable=True),),
        captured_at_ms=1300,
        elapsed_ms=30.0,
    )

    focused = [False]

    class _Uia:
        def extract_active_window(self) -> UiSnapshot:
            return after if focused[0] else before

    class _Screen:
        def capture_fresh_frame(self, after_ms: int, timeout_ms: int = 250, monitor_index: int = 1) -> CapturedFrame:
            return CapturedFrame(b"\xff\xd8ok", "image/jpeg", 1280, 720, Rect(0, 0, 1920, 1080), after_ms + 5, 11)

    class _Driver:
        def click(self, physical_x: int, physical_y: int, virtual_bounds: Rect) -> bool: return True
        def scroll(self, delta: int) -> bool: return True
        def type_unicode(self, text: str, press_enter: bool = False) -> bool: return True
        def launch_app(self, command: str) -> bool: return True
        def open_uri(self, uri: str) -> bool: return True
        def focus_matching_window(self, **kwargs: Any) -> bool:
            focused[0] = True
            return True

    ex = WindowsExecutor(
        uia=_Uia(),  # type: ignore[arg-type]
        screen=_Screen(),  # type: ignore[arg-type]
        safety=SafetyGate(),
        lock_guard=SessionLockGuard(initially_locked=False),
        driver=_Driver(),
        verify_timeout_ms=250.0,
        verify_interval_ms=10.0,
    )
    res = ex.execute("open_app", {"query": "Calculator"})
    assert focused[0] is True
    assert res.status == ActionStatus.VERIFIED_OK
    assert res.verified is True
    assert res.screenshot_fresh is True


@pytest.mark.asyncio
async def test_session_records_t0_to_t3_latency_and_tool_trace() -> None:
    class _FakeProv(VoiceVisionProvider):
        def __init__(self, cfg: ProviderConfig, cb: ProviderCallbacks) -> None:
            super().__init__(cfg, cb)
            self.tool_responses: list[dict[str, Any]] = []

        async def connect(self, system_prompt: str, tool_declarations: list[dict[str, Any]]) -> None:
            self.callbacks.on_ready()

        async def send_audio(self, pcm16k: bytes) -> bool:
            return True

        async def send_screen_frame(self, image_bytes: bytes, mime_type: str) -> bool:
            return True

        async def send_tool_response(self, call_id: str, name: str, payload: dict[str, Any]) -> bool:
            self.tool_responses.append(payload)
            return True

        async def close(self) -> None:
            pass

    class _FakeAudio:
        def __init__(self) -> None:
            self.gate = HalfDuplexGate("Headphones (Jabra Evolve 75 SE)", tail_ms=400.0)
            self.is_running = False
            self.locked_chunks_dropped = 0
            self.gate_chunks_dropped = 0

        def start(self) -> SelectedAudioEndpoints:
            self.is_running = True
            return SelectedAudioEndpoints(
                "Windows WASAPI", 15, "Microphone (Realtek(R) Audio)", 48000,
                13, "Headphones (Jabra Evolve 75 SE)", 44100,
                bt_a2dp_hfp_decoupled=True,
                bt_guard_note="Decoupled Jabra HFP to Realtek",
            )

        def play_pcm24k(self, pcm24k: bytes) -> None:
            pass

        def flush_playback(self) -> None:
            pass

        def stop(self) -> None:
            self.is_running = False

    class _NoopLock:
        def __init__(self) -> None:
            self.guard = SessionLockGuard(initially_locked=False)
        def start(self) -> bool: return True
        def stop(self) -> None: pass

    class _StubExec:
        def execute(self, name: str, args: dict[str, Any]) -> Any:
            from airpilot_desktop.models import ActionResult
            return ActionResult(
                ok=True,
                verified=True,
                detail="Read OK",
                mutates_screen=False,
                screenshot_fresh=True,
                active_window="chrome.exe",
                active_title="Chrome",
                visible_elements_count=12,
                uia_elapsed_ms=42.5,
            )

    session = LiveDesktopSession(
        config=DesktopConfig(gemini_api_key="test-key"),
        enable_overlay=False,
        enable_hotkey=False,
        enable_screen_pump=False,
        provider_factory=lambda cfg, cb: _FakeProv(cfg, cb),
        audio_engine=_FakeAudio(),
        lock_monitor=_NoopLock(),  # type: ignore[arg-type]
        executor=_StubExec(),  # type: ignore[arg-type]
    )

    async def drive() -> None:
        await asyncio.sleep(0.03)
        session._on_mic_pcm16k(b"\x00\x20" * 320)  # loud speech sample sets T0
        await asyncio.sleep(0.02)
        session.on_user_transcript("إيه اللي على الشاشة؟", False)
        session.on_tool_call(ToolCallEvent(call_id="c1", name="read_screen", args={}))
        await asyncio.sleep(0.04)
        session.on_audio_out(b"\x01\x00" * 240)
        session.on_assistant_transcript("ظاهر متصفح كروم")
        session.on_user_transcript("", True)
        session.request_stop_sync("manual", time.perf_counter())

    t = asyncio.create_task(drive())
    telemetry = await session.run(duration_sec=2.0)
    await t

    assert telemetry.half_duplex_enabled is False
    assert telemetry.bt_a2dp_hfp_decoupled is True
    assert len(telemetry.turns) == 1
    turn = telemetry.turns[0]
    assert turn["t0_ms"] is not None
    assert turn["t1_ms"] is not None
    assert turn["t2_ms"] is not None
    assert turn["t3_ms"] is not None
    assert turn["t0_to_t3_ms"] >= 0
    assert turn["tools"][0]["status"] == "VERIFIED_OK"
    assert turn["tools"][0]["screenshot_fresh"] is True
    assert turn["tools"][0]["uia_elapsed_ms"] == 42.5
