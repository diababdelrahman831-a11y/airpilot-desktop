"""Live Desktop Session orchestrator tying WASAPI, WTS Lock, Gemini Live, Executor, Overlay, and Kill Switch."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import threading
import time
from typing import Any

from airpilot_desktop.audio_engine import WasapiAudioEngine
from airpilot_desktop.audio_policy import compute_rms_dbfs
from airpilot_desktop.config import DesktopConfig, sanitize_secret
from airpilot_desktop.executor import WindowsExecutor
from airpilot_desktop.gemini_live import GeminiLiveProvider
from airpilot_desktop.models import SafetyVerdict
from airpilot_desktop.overlay_ui import FloatingPillOverlay, GlobalHotKeyListener
from airpilot_desktop.prompts import DESKTOP_LIVE_SYSTEM_PROMPT, LIVE_TOOL_DECLARATIONS
from airpilot_desktop.provider import ProviderConfig, ToolCallEvent, VoiceVisionProvider
from airpilot_desktop.safety_gate import SafetyGate
from airpilot_desktop.screen_engine import ScreenEngine
from airpilot_desktop.screen_lock import SessionLockGuard, WtsSessionLockMonitor
from airpilot_desktop.uia_engine import UiaEngine
from airpilot_desktop.verification import ScreenGrounding


@dataclass
class SessionTelemetry:
    started_at_ms: int = 0
    ready_at_ms: int = 0
    stopped_at_ms: int = 0
    stop_source: str = ""
    stop_latency_ms: float = 0.0
    output_device: str = ""
    input_device: str = ""
    input_rate: int = 0
    output_rate: int = 0
    half_duplex_enabled: bool = False
    bt_a2dp_hfp_decoupled: bool = False
    bt_guard_note: str = ""
    wts_lock_registered: bool = False
    hotkey_registered: bool = False
    overlay_noactivate: bool = False
    audio_chunks_sent: int = 0
    audio_bytes_sent: int = 0
    audio_bytes_while_locked: int = 0
    audio_bytes_after_unlock: int = 0
    post_unlock_resumed: bool = False
    post_unlock_resume_latency_ms: float | None = None
    locked_chunks_dropped: int = 0
    gate_chunks_dropped: int = 0
    gate_raw_rms_dbfs: str = "-Infinity"
    gate_sent_rms_dbfs: str = "-Infinity"
    mic_peak_rms_dbfs: str = "-Infinity"
    frames_sent: int = 0
    tool_calls: int = 0
    self_interruptions: int = 0
    no_tool_action_claims: int = 0
    unverified_tool_action_claims: int = 0
    lock_events: int = 0
    unlock_events: int = 0
    turns: list[dict[str, Any]] = field(default_factory=list)
    hitl_events: list[dict[str, Any]] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "started_at_ms": self.started_at_ms,
            "ready_at_ms": self.ready_at_ms,
            "stopped_at_ms": self.stopped_at_ms,
            "stop_source": self.stop_source,
            "stop_latency_ms": round(self.stop_latency_ms, 2),
            "input_device": self.input_device,
            "output_device": self.output_device,
            "input_rate": self.input_rate,
            "output_rate": self.output_rate,
            "half_duplex_enabled": self.half_duplex_enabled,
            "bt_a2dp_hfp_decoupled": self.bt_a2dp_hfp_decoupled,
            "bt_guard_note": self.bt_guard_note,
            "wts_lock_registered": self.wts_lock_registered,
            "hotkey_registered": self.hotkey_registered,
            "overlay_noactivate": self.overlay_noactivate,
            "audio_chunks_sent": self.audio_chunks_sent,
            "audio_bytes_sent": self.audio_bytes_sent,
            "audio_bytes_while_locked": self.audio_bytes_while_locked,
            "audio_bytes_after_unlock": self.audio_bytes_after_unlock,
            "post_unlock_resumed": self.post_unlock_resumed,
            "post_unlock_resume_latency_ms": (
                round(self.post_unlock_resume_latency_ms, 2)
                if self.post_unlock_resume_latency_ms is not None
                else None
            ),
            "locked_chunks_dropped": self.locked_chunks_dropped,
            "gate_chunks_dropped": self.gate_chunks_dropped,
            "gate_raw_rms_dbfs": self.gate_raw_rms_dbfs,
            "gate_sent_rms_dbfs": self.gate_sent_rms_dbfs,
            "mic_peak_rms_dbfs": self.mic_peak_rms_dbfs,
            "frames_sent": self.frames_sent,
            "tool_calls": self.tool_calls,
            "self_interruptions": self.self_interruptions,
            "no_tool_action_claims": self.no_tool_action_claims,
            "unverified_tool_action_claims": self.unverified_tool_action_claims,
            "lock_events": self.lock_events,
            "unlock_events": self.unlock_events,
            "hitl_events": list(self.hitl_events),
            "turns": list(self.turns),
            "errors": list(self.errors),
        }


class LiveDesktopSession:
    """
    Coordinates the full Windows 11 live session:
    - WTS Win+L lock monitor -> instant 0-byte mic & video cutoff
    - WASAPI audio engine -> auto resampling + buffer-drain 400ms Half-Duplex gate on speakers only
    - Decoupled VoiceVisionProvider (GeminiLiveProvider by default)
    - Win32 WS_EX_NOACTIVATE floating pill + Global RegisterHotKey Kill Switch (<100ms teardown)
    """

    def __init__(
        self,
        config: DesktopConfig,
        enable_overlay: bool = True,
        enable_hotkey: bool = True,
        enable_screen_pump: bool = True,
        input_device: int | str | None = None,
        output_device: int | str | None = None,
        provider_factory: Any = None,
        audio_engine: Any = None,
        lock_monitor: WtsSessionLockMonitor | None = None,
        executor: WindowsExecutor | None = None,
    ) -> None:
        self.config = config
        self.enable_overlay = enable_overlay
        self.enable_hotkey = enable_hotkey
        self.enable_screen_pump = enable_screen_pump
        self._input_device = input_device
        self._output_device = output_device
        self._provider_factory = provider_factory

        self.telemetry = SessionTelemetry()
        self.lock_monitor = lock_monitor or WtsSessionLockMonitor()
        self.lock_guard: SessionLockGuard = self.lock_monitor.guard
        self.screen_engine = ScreenEngine()
        self.uia_engine = UiaEngine()

        self.overlay: FloatingPillOverlay | None = (
            FloatingPillOverlay(on_stop=self.request_stop_sync, hotkey_label=config.kill_hotkey)
            if enable_overlay
            else None
        )
        hitl = self._handle_hitl_confirm if self.overlay is not None else None
        self.safety_gate = SafetyGate(confirm_handler=hitl)
        self.executor = executor or WindowsExecutor(
            uia=self.uia_engine,
            screen=self.screen_engine,
            safety=self.safety_gate,
            lock_guard=self.lock_guard,
        )

        self.hotkey_listener: GlobalHotKeyListener | None = (
            GlobalHotKeyListener(on_trigger=lambda t0: self.request_stop_sync("kill_hotkey", t0))
            if enable_hotkey
            else None
        )
        self._audio_override = audio_engine
        self.audio: Any = None
        self.provider: VoiceVisionProvider | None = None

        self._loop: asyncio.AbstractEventLoop | None = None
        self._stop_event: asyncio.Event | None = None
        self._stopping = threading.Event()
        self._frame_task: asyncio.Task[None] | None = None
        self._send_tasks: set[asyncio.Task[Any]] = set()

        # Grounding & T0->T3 turn latency state
        self._turn_user_utterance: str = ""
        self._turn_had_tool_call: bool = False
        self._last_tool_verified: bool = False
        self._unlocked_at_perf: float | None = None
        self._last_speech_ms: int | None = None
        self._mic_peak_rms: float = float("-inf")
        self._active_turn: dict[str, Any] | None = None

    def _handle_hitl_confirm(self, summary: str, verdict: SafetyVerdict) -> bool:
        prompted_ms = int(time.time() * 1000)
        approved = bool(self.overlay.ask_confirmation(summary, verdict)) if self.overlay is not None else False
        decided_ms = int(time.time() * 1000)
        ev = {
            "summary": summary,
            "category": verdict.category,
            "reason": verdict.reason,
            "approved": approved,
            "decision_latency_ms": decided_ms - prompted_ms,
        }
        self.telemetry.hitl_events.append(ev)
        print(f"AIRPILOT_HITL category={verdict.category} approved={approved} summary={summary}", flush=True)
        return approved

    def _ensure_active_turn(self, now_ms: int) -> dict[str, Any]:
        if self._active_turn is None:
            t0 = self._last_speech_ms or now_ms
            self._active_turn = {
                "turn_index": len(self.telemetry.turns) + 1,
                "user_transcript": self._turn_user_utterance,
                "assistant_transcript": "",
                "t0_ms": t0,
                "t1_ms": None,
                "t2_ms": None,
                "t3_ms": None,
                "t0_to_t1_ms": None,
                "t1_to_t2_ms": None,
                "t0_to_t3_ms": None,
                "tools": [],
                "no_tool_action_claim": False,
                "unverified_tool_action_claim": False,
            }
            self.telemetry.turns.append(self._active_turn)
        return self._active_turn

    def _finalize_active_turn(self) -> None:
        self._active_turn = None

    def _build_provider(self) -> VoiceVisionProvider:
        p_cfg = ProviderConfig(
            provider_name="gemini_live",
            model=self.config.model,
            silence_duration_ms=self.config.silence_duration_ms,
            media_resolution=self.config.media_resolution,
            extra={
                "start_sensitivity": self.config.start_sensitivity,
                "end_sensitivity": self.config.end_sensitivity,
            },
        )
        if self._provider_factory is not None:
            return self._provider_factory(p_cfg, self)
        return GeminiLiveProvider(
            api_key=self.config.gemini_api_key,
            config=p_cfg,
            callbacks=self,
            base_url=self.config.base_url,
        )

    # ---- ProviderCallbacks implementation ----
    def on_ready(self) -> None:
        self.telemetry.ready_at_ms = int(time.time() * 1000)
        if self.overlay:
            self.overlay.set_status("Listening", "#22d3ee")
        if self.audio is not None and not self.audio.is_running:
            ep = self.audio.start()
            self.telemetry.input_device = ep.input_name
            self.telemetry.output_device = ep.output_name
            self.telemetry.input_rate = ep.input_rate
            self.telemetry.output_rate = ep.output_rate
            self.telemetry.half_duplex_enabled = bool(self.audio.gate.gate_enabled)
            self.telemetry.bt_a2dp_hfp_decoupled = bool(getattr(ep, "bt_a2dp_hfp_decoupled", False))
            self.telemetry.bt_guard_note = str(getattr(ep, "bt_guard_note", ""))
            if self.overlay:
                badge = "Speaker 400ms" if self.audio.gate.gate_enabled else "Headset"
                self.overlay.set_audio_badge(badge)
        print(
            f"AIRPILOT_LIVE_READY in={self.telemetry.input_device}({self.telemetry.input_rate}Hz) "
            f"out={self.telemetry.output_device}({self.telemetry.output_rate}Hz) "
            f"half_duplex={self.telemetry.half_duplex_enabled} "
            f"wts={self.telemetry.wts_lock_registered} hotkey={self.telemetry.hotkey_registered} "
            f"noactivate={self.telemetry.overlay_noactivate}",
            flush=True,
        )
        if self.enable_screen_pump and self._loop is not None:
            self._frame_task = self._loop.create_task(self._screen_pump_loop(), name="AirPilotScreenPump")

    def on_audio_out(self, pcm24k: bytes) -> None:
        if self._stopping.is_set() or self.lock_guard.is_locked:
            return
        now_ms = int(time.time() * 1000)
        turn = self._ensure_active_turn(now_ms)
        if turn["t3_ms"] is None:
            turn["t3_ms"] = now_ms
            if turn["t0_ms"] is not None:
                turn["t0_to_t3_ms"] = max(0, now_ms - int(turn["t0_ms"]))
            print(
                f"AIRPILOT_BOT_AUDIO turn={turn['turn_index']} t0_to_t3_ms={turn['t0_to_t3_ms']} bytes={len(pcm24k)}",
                flush=True,
            )
        if self.overlay:
            self.overlay.set_status("Speaking", "#a855f7")
        if self.audio is not None:
            self.audio.play_pcm24k(pcm24k)

    def on_assistant_transcript(self, text: str) -> None:
        now_ms = int(time.time() * 1000)
        turn = self._ensure_active_turn(now_ms)
        turn["assistant_transcript"] = (f"{turn['assistant_transcript']} {text}").strip()
        print(f"AIRPILOT_BOT_TX turn={turn['turn_index']} text={text}", flush=True)
        if ScreenGrounding.is_action_claim_without_tool(
            self._turn_user_utterance, text, self._turn_had_tool_call
        ):
            self.telemetry.no_tool_action_claims += 1
            turn["no_tool_action_claim"] = True
        elif ScreenGrounding.is_unverified_tool_action_claim(
            text, self._turn_had_tool_call, self._last_tool_verified
        ):
            self.telemetry.unverified_tool_action_claims += 1
            turn["unverified_tool_action_claim"] = True

    def on_user_transcript(self, text: str, is_final: bool) -> None:
        now_ms = int(time.time() * 1000)
        if text.strip():
            # Start a fresh turn once previous turn already produced assistant audio/text
            if self._active_turn is not None and (
                self._active_turn["t3_ms"] is not None or self._active_turn["assistant_transcript"]
            ):
                self._finalize_active_turn()
                self._turn_user_utterance = text.strip()
                self._turn_had_tool_call = False
                self._last_tool_verified = False
            else:
                self._turn_user_utterance = (f"{self._turn_user_utterance} {text.strip()}").strip() if self._active_turn is not None else text.strip()
            turn = self._ensure_active_turn(now_ms)
            turn["user_transcript"] = self._turn_user_utterance
            print(f"AIRPILOT_USER_TX turn={turn['turn_index']} text={text.strip()}", flush=True)
            if turn["t1_ms"] is None and turn["t3_ms"] is None:
                turn["t0_ms"] = self._last_speech_ms or now_ms
        if is_final:
            if self._active_turn is not None and self._active_turn["t3_ms"] is not None:
                self._finalize_active_turn()
            if self.overlay and not self._stopping.is_set():
                self.overlay.set_status("Listening", "#22d3ee")

    def on_interrupted(self) -> None:
        if self.audio is not None and self.audio.gate.playback_active:
            self.telemetry.self_interruptions += 1
        if self.audio is not None:
            self.audio.flush_playback()
        if self.overlay and not self._stopping.is_set():
            self.overlay.set_status("Listening", "#22d3ee")

    def on_tool_call(self, call: ToolCallEvent) -> None:
        if self._stopping.is_set() or self.lock_guard.is_locked or self._loop is None:
            return
        now_ms = int(time.time() * 1000)
        if self._active_turn is not None and self._active_turn["t3_ms"] is not None:
            self._finalize_active_turn()
            self._turn_had_tool_call = False
            self._last_tool_verified = False
        turn = self._ensure_active_turn(now_ms)
        if turn["t1_ms"] is None:
            turn["t1_ms"] = now_ms
            if turn["t0_ms"] is not None:
                turn["t0_to_t1_ms"] = max(0, now_ms - int(turn["t0_ms"]))
        self.telemetry.tool_calls += 1
        self._turn_had_tool_call = True
        self._last_tool_verified = False
        if self.overlay:
            self.overlay.set_status(f"Acting: {call.name}", "#22c55e")
        task = self._loop.create_task(self._handle_tool_call(call, turn), name=f"Tool_{call.name}")
        self._track_task(task)

    def on_error(self, message: str) -> None:
        safe = sanitize_secret(message, self.config.gemini_api_key)
        self.telemetry.errors.append(safe)
        print(f"AIRPILOT_ERROR msg={safe}", flush=True)
        self.request_stop_sync("error", time.perf_counter())

    def on_closed(self) -> None:
        print("AIRPILOT_CLOSED", flush=True)
        self.request_stop_sync("closed", time.perf_counter())

    # ---- Audio / Lock / Screen pipelines ----
    def _on_lock_state_changed(self, locked: bool) -> None:
        if locked:
            self.telemetry.lock_events += 1
            if self.audio is not None:
                self.audio.flush_playback()
            if self.overlay:
                self.overlay.set_status("Locked (0B)", "#f59e0b")
            print(f"AIRPILOT_LOCK_EVENT locked=True count={self.telemetry.lock_events}", flush=True)
        else:
            if self.telemetry.lock_events > 0:
                self.telemetry.unlock_events += 1
                self._unlocked_at_perf = time.perf_counter()
            if self.overlay and not self._stopping.is_set():
                self.overlay.set_status("Listening", "#22d3ee")
            print(f"AIRPILOT_LOCK_EVENT locked=False unlocks={self.telemetry.unlock_events}", flush=True)

    def _on_mic_pcm16k(self, pcm16k: bytes) -> None:
        if self._stopping.is_set() or not pcm16k:
            return
        if self.lock_guard.is_locked:
            # Defense-in-depth: never allow a single byte past the lock barrier
            self.telemetry.locked_chunks_dropped += 1
            return
        rms = compute_rms_dbfs(pcm16k)
        if rms > self._mic_peak_rms:
            self._mic_peak_rms = rms
        if rms > -40.0:
            self._last_speech_ms = int(time.time() * 1000)
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        loop.call_soon_threadsafe(self._schedule_send_audio, pcm16k)

    def _schedule_send_audio(self, pcm16k: bytes) -> None:
        if self._stopping.is_set() or self.provider is None:
            return
        if self.lock_guard.is_locked:
            self.telemetry.locked_chunks_dropped += 1
            return
        task = asyncio.create_task(self._send_audio_checked(pcm16k))
        self._track_task(task)

    async def _send_audio_checked(self, pcm16k: bytes) -> None:
        if self._stopping.is_set() or self.provider is None:
            return
        if self.lock_guard.is_locked:
            self.telemetry.locked_chunks_dropped += 1
            return
        sent = await self.provider.send_audio(pcm16k)
        if sent:
            if self.lock_guard.is_locked:
                self.telemetry.audio_bytes_while_locked += len(pcm16k)
            elif self.telemetry.unlock_events > 0:
                self.telemetry.audio_bytes_after_unlock += len(pcm16k)
                if not self.telemetry.post_unlock_resumed:
                    self.telemetry.post_unlock_resumed = True
                    if self._unlocked_at_perf is not None:
                        self.telemetry.post_unlock_resume_latency_ms = (
                            time.perf_counter() - self._unlocked_at_perf
                        ) * 1000.0
            self.telemetry.audio_chunks_sent += 1
            self.telemetry.audio_bytes_sent += len(pcm16k)

    async def _handle_tool_call(self, call: ToolCallEvent, turn: dict[str, Any]) -> None:
        t_start = time.perf_counter()
        try:
            res = await asyncio.to_thread(self.executor.execute, call.name, call.args)
            tool_elapsed_ms = (time.perf_counter() - t_start) * 1000.0
            self._last_tool_verified = bool(res.verified and res.ok)
            # Push fresh post-action screenshot BEFORE toolResponse so Gemini sees current state
            if res.mutates_screen and not self.lock_guard.is_locked and self.provider is not None:
                latest = self.screen_engine.latest_frame
                if latest is not None and res.screenshot_fresh:
                    if await self.provider.send_screen_frame(latest.image_bytes, latest.mime_type):
                        self.telemetry.frames_sent += 1
            if self.provider is not None and not self._stopping.is_set():
                await self.provider.send_tool_response(call.call_id, call.name, res.to_tool_response())
            t2_ms = int(time.time() * 1000)
            turn["t2_ms"] = t2_ms
            if turn["t1_ms"] is not None:
                turn["t1_to_t2_ms"] = max(0, t2_ms - int(turn["t1_ms"]))
            turn["tools"].append(
                {
                    "name": call.name,
                    "args": call.args,
                    "status": res.status.value,
                    "verified": res.verified,
                    "reason": res.reason,
                    "screenshot_fresh": res.screenshot_fresh,
                    "active_window": res.active_window,
                    "active_title": res.active_title,
                    "visible_elements_count": res.visible_elements_count,
                    "uia_elapsed_ms": round(res.uia_elapsed_ms, 2),
                    "tool_elapsed_ms": round(tool_elapsed_ms, 2),
                }
            )
            print(
                f"AIRPILOT_TOOL name={call.name} status={res.status.value} verified={res.verified} "
                f"reason={res.reason or 'OK'} fresh={res.screenshot_fresh} "
                f"win={res.active_window} uia_els={res.visible_elements_count} "
                f"uia_ms={res.uia_elapsed_ms:.1f} tool_ms={tool_elapsed_ms:.1f}",
                flush=True,
            )
        finally:
            if self.overlay and not self._stopping.is_set():
                self.overlay.set_status("Listening", "#22d3ee")

    async def _screen_pump_loop(self) -> None:
        interval_sec = max(0.5, self.config.frame_interval_ms / 1000.0)
        try:
            while not self._stopping.is_set():
                if not self.lock_guard.is_locked and self.provider is not None:
                    frame = await asyncio.to_thread(self.screen_engine.capture)
                    if frame is not None and self.screen_engine.should_send_frame(frame):
                        if await self.provider.send_screen_frame(frame.image_bytes, frame.mime_type):
                            self.telemetry.frames_sent += 1
                await asyncio.sleep(interval_sec)
        except asyncio.CancelledError:
            pass

    def _track_task(self, task: asyncio.Task[Any]) -> None:
        self._send_tasks.add(task)
        task.add_done_callback(self._send_tasks.discard)

    # ---- Lifecycle & <100ms Kill Switch ----
    def request_stop_sync(self, source: str = "manual", triggered_at: float | None = None) -> None:
        """
        Thread-safe emergency stop (callable from Win32 HotKey thread, Overlay Red Button, or Ctrl+C).
        Stops WASAPI mic/playback immediately and triggers instant WebSocket close (<100ms).
        """
        if self._stopping.is_set():
            return
        t0 = triggered_at if triggered_at is not None else time.perf_counter()
        self._stopping.set()
        self.telemetry.stop_source = source

        # 1. Cut microphone & playback IMMEDIATELY on the calling thread (<15ms)
        if self.audio is not None:
            try:
                self.audio.stop()
            except Exception:
                pass

        # 2. Wake asyncio loop to abort WebSocket and finish teardown
        loop = self._loop
        if loop is not None and not loop.is_closed():
            loop.call_soon_threadsafe(self._finalize_stop_on_loop, t0)

    def _finalize_stop_on_loop(self, t0: float) -> None:
        async def _abort_transport() -> None:
            if self._frame_task and not self._frame_task.done():
                self._frame_task.cancel()
            for t in list(self._send_tasks):
                if not t.done():
                    t.cancel()
            if self.provider is not None:
                await self.provider.close()
            self.telemetry.stop_latency_ms = (time.perf_counter() - t0) * 1000.0
            self.telemetry.stopped_at_ms = int(time.time() * 1000)
            if self._stop_event is not None:
                self._stop_event.set()

        asyncio.create_task(_abort_transport())

    async def run(self, duration_sec: float | None = None) -> SessionTelemetry:
        self._loop = asyncio.get_running_loop()
        self._stop_event = asyncio.Event()
        self._stopping.clear()
        self.telemetry.started_at_ms = int(time.time() * 1000)

        self.lock_guard.subscribe(self._on_lock_state_changed)
        self.telemetry.wts_lock_registered = self.lock_monitor.start()

        if self.hotkey_listener is not None:
            self.telemetry.hotkey_registered = self.hotkey_listener.start()

        if self.overlay is not None:
            self.overlay.start()
            self.telemetry.overlay_noactivate = self.overlay.noactivate_applied

        self.audio = self._audio_override or WasapiAudioEngine(
            lock_guard=self.lock_guard,
            on_mic_pcm16k=self._on_mic_pcm16k,
            input_device=self._input_device,
            output_device=self._output_device,
            tail_ms=self.config.half_duplex_tail_ms,
        )
        self.provider = self._build_provider()

        try:
            await self.provider.connect(DESKTOP_LIVE_SYSTEM_PROMPT, LIVE_TOOL_DECLARATIONS)
            if duration_sec is not None:
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=duration_sec)
                except asyncio.TimeoutError:
                    self.request_stop_sync("timeout", time.perf_counter())
                    await asyncio.wait_for(self._stop_event.wait(), timeout=1.0)
            else:
                await self._stop_event.wait()
        finally:
            if not self._stopping.is_set():
                self.request_stop_sync("finally", time.perf_counter())
                await asyncio.sleep(0.05)
            if self.audio is not None:
                self.telemetry.locked_chunks_dropped = max(
                    self.telemetry.locked_chunks_dropped,
                    int(getattr(self.audio, "locked_chunks_dropped", 0)),
                )
                self.telemetry.gate_chunks_dropped = int(getattr(self.audio, "gate_chunks_dropped", 0))
                raw_rms = float(getattr(self.audio, "gate_raw_rms_dbfs", float("-inf")))
                sent_rms = float(getattr(self.audio, "gate_sent_rms_dbfs", float("-inf")))
                self.telemetry.gate_raw_rms_dbfs = "-Infinity" if raw_rms == float("-inf") else f"{raw_rms:.2f}"
                self.telemetry.gate_sent_rms_dbfs = "-Infinity" if sent_rms == float("-inf") else f"{sent_rms:.2f}"
            self.telemetry.mic_peak_rms_dbfs = (
                "-Infinity" if self._mic_peak_rms == float("-inf") else f"{self._mic_peak_rms:.2f}"
            )
            if self.hotkey_listener is not None:
                self.hotkey_listener.stop()
            if self.overlay is not None:
                self.overlay.close()
            self.lock_monitor.stop()

        return self.telemetry
