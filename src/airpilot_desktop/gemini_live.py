"""Google Gemini Live API bidirectional WebSocket provider (implements VoiceVisionProvider)."""

from __future__ import annotations

import asyncio
import base64
import json
from typing import Any
import urllib.parse

import websockets

from airpilot_desktop.config import sanitize_secret
from airpilot_desktop.provider import ProviderCallbacks, ProviderConfig, ToolCallEvent, VoiceVisionProvider

DEFAULT_REST_BASE_URL = "https://generativelanguage.googleapis.com/v1beta"


def build_ws_url(rest_base_url: str = DEFAULT_REST_BASE_URL) -> str:
    trimmed = rest_base_url.strip().rstrip("/")
    if (trimmed.startswith("wss://") or trimmed.startswith("ws://")) and "BidiGenerateContent" in trimmed:
        return trimmed
    parsed = urllib.parse.urlparse(trimmed)
    scheme = "ws" if parsed.scheme in {"http", "ws"} else "wss"
    host = parsed.netloc or "generativelanguage.googleapis.com"
    parts = [p for p in parsed.path.split("/") if p]
    version = next((p for p in parts if p.startswith("v")), "v1beta")
    return f"{scheme}://{host}/ws/google.ai.generativelanguage.{version}.GenerativeService.BidiGenerateContent"


def build_setup_payload(
    model: str,
    system_instruction: str,
    tool_declarations: list[dict[str, Any]],
    silence_duration_ms: int = 500,
    start_sensitivity: str = "START_SENSITIVITY_LOW",
    end_sensitivity: str = "END_SENSITIVITY_HIGH",
    media_resolution: str = "MEDIA_RESOLUTION_MEDIUM",
    resumption_handle: str | None = None,
    include_latency_tuning: bool = True,
) -> dict[str, Any]:
    resource = model if model.startswith("models/") else f"models/{model}"
    generation_config: dict[str, Any] = {"responseModalities": ["AUDIO"]}
    if include_latency_tuning and media_resolution:
        generation_config["mediaResolution"] = media_resolution

    realtime_input: dict[str, Any] = {"activityHandling": "START_OF_ACTIVITY_INTERRUPTS"}
    if include_latency_tuning:
        realtime_input["automaticActivityDetection"] = {
            "disabled": False,
            "startOfSpeechSensitivity": start_sensitivity,
            "endOfSpeechSensitivity": end_sensitivity,
            "silenceDurationMs": silence_duration_ms,
        }

    compression: dict[str, Any] = (
        {"triggerTokens": 24000, "slidingWindow": {"targetTokens": 12000}}
        if include_latency_tuning
        else {"slidingWindow": {}}
    )
    resumption: dict[str, Any] = {"handle": resumption_handle} if resumption_handle else {}

    setup: dict[str, Any] = {
        "model": resource,
        "generationConfig": generation_config,
        "systemInstruction": {"parts": [{"text": system_instruction}]},
        "outputAudioTranscription": {},
        "inputAudioTranscription": {},
        "realtimeInputConfig": realtime_input,
        "contextWindowCompression": compression,
        "sessionResumption": resumption,
    }
    if tool_declarations:
        setup["tools"] = [{"functionDeclarations": tool_declarations}]
    return {"setup": setup}


class GeminiLiveProvider(VoiceVisionProvider):
    """Gemini Live BidiGenerateContent WebSocket transport with API-key header auth and instant close."""

    def __init__(
        self,
        api_key: str,
        config: ProviderConfig,
        callbacks: ProviderCallbacks,
        base_url: str = DEFAULT_REST_BASE_URL,
    ) -> None:
        super().__init__(config=config, callbacks=callbacks)
        self._api_key = api_key.strip()
        self._base_url = base_url
        self._ws: Any = None
        self._recv_task: asyncio.Task[None] | None = None
        self._send_lock = asyncio.Lock()
        self._closed = False
        self._ready = False
        self._resumption_handle: str | None = None

    @property
    def is_ready(self) -> bool:
        return self._ready and not self._closed

    async def connect(self, system_prompt: str, tool_declarations: list[dict[str, Any]]) -> None:
        if not self._api_key:
            self.callbacks.on_error("Missing GEMINI_API_KEY (set env var or untracked .env file).")
            return
        self._closed = False
        self._ready = False
        ws_url = build_ws_url(self._base_url)
        try:
            self._ws = await websockets.connect(
                ws_url,
                additional_headers={"x-goog-api-key": self._api_key},
                ping_interval=20,
                ping_timeout=20,
                max_size=8 * 1024 * 1024,
            )
            setup = build_setup_payload(
                model=self.config.model,
                system_instruction=system_prompt,
                tool_declarations=tool_declarations,
                silence_duration_ms=self.config.silence_duration_ms,
                start_sensitivity=str(self.config.extra.get("start_sensitivity", "START_SENSITIVITY_LOW")),
                end_sensitivity=str(self.config.extra.get("end_sensitivity", "END_SENSITIVITY_HIGH")),
                media_resolution=self.config.media_resolution,
                resumption_handle=self._resumption_handle,
            )
            await self._ws.send(json.dumps(setup))
            self._recv_task = asyncio.create_task(self._recv_loop(), name="GeminiLiveRecv")
        except Exception as exc:
            safe = sanitize_secret(f"{type(exc).__name__}: {exc}", self._api_key)
            self.callbacks.on_error(f"Gemini Live connect failed: {safe}")

    async def _send_json(self, payload: dict[str, Any]) -> bool:
        ws = self._ws
        if self._closed or not self._ready or ws is None:
            return False
        try:
            encoded = json.dumps(payload)
            async with self._send_lock:
                if self._closed or self._ws is None:
                    return False
                await self._ws.send(encoded)
            return True
        except Exception:
            return False

    async def send_audio(self, pcm16k: bytes) -> bool:
        if not pcm16k:
            return False
        return await self._send_json(
            {
                "realtimeInput": {
                    "audio": {
                        "mimeType": "audio/pcm;rate=16000",
                        "data": base64.b64encode(pcm16k).decode("ascii"),
                    }
                }
            }
        )

    async def send_screen_frame(self, image_bytes: bytes, mime_type: str = "image/jpeg") -> bool:
        if not image_bytes:
            return False
        return await self._send_json(
            {
                "realtimeInput": {
                    "video": {
                        "mimeType": mime_type,
                        "data": base64.b64encode(image_bytes).decode("ascii"),
                    }
                }
            }
        )

    async def send_tool_response(self, call_id: str, name: str, payload: dict[str, Any]) -> bool:
        return await self._send_json(
            {
                "toolResponse": {
                    "functionResponses": [
                        {
                            "id": call_id,
                            "name": name,
                            "response": payload,
                        }
                    ]
                }
            }
        )

    def handle_server_message(self, raw: str | bytes) -> None:
        if self._closed:
            return
        text = raw.decode("utf-8", errors="ignore") if isinstance(raw, bytes) else raw
        try:
            msg = json.loads(text)
        except Exception:
            return
        if not isinstance(msg, dict):
            return

        if "error" in msg:
            err = msg["error"]
            detail = err.get("message") if isinstance(err, dict) else str(err)
            self.callbacks.on_error(f"Gemini Live error: {sanitize_secret(str(detail), self._api_key)}")
            return

        resumption = msg.get("sessionResumptionUpdate") or msg.get("session_resumption_update")
        if isinstance(resumption, dict):
            if not resumption.get("resumable", True):
                self._resumption_handle = None
            else:
                handle = resumption.get("newHandle") or resumption.get("new_handle")
                if handle:
                    self._resumption_handle = str(handle)

        if "setupComplete" in msg or "setup_complete" in msg:
            if not self._ready:
                self._ready = True
                self.callbacks.on_ready()
            return

        tool_call = msg.get("toolCall") or msg.get("tool_call")
        if isinstance(tool_call, dict):
            calls = tool_call.get("functionCalls") or tool_call.get("function_calls") or []
            for fc in calls:
                if not isinstance(fc, dict):
                    continue
                name = str(fc.get("name") or "").strip()
                if not name:
                    continue
                call_id = str(fc.get("id") or "")
                args = fc.get("args") if isinstance(fc.get("args"), dict) else {}
                self.callbacks.on_tool_call(ToolCallEvent(call_id=call_id, name=name, args=args))

        sc = msg.get("serverContent") or msg.get("server_content")
        if not isinstance(sc, dict):
            return

        if sc.get("interrupted"):
            self.callbacks.on_interrupted()
            return

        in_tx = sc.get("inputTranscription") or sc.get("input_transcription")
        in_text = str(in_tx.get("text") or "") if isinstance(in_tx, dict) else ""
        turn_complete = bool(
            sc.get("turnComplete")
            or sc.get("turn_complete")
            or sc.get("generationComplete")
            or sc.get("generation_complete")
        )
        if in_text or turn_complete:
            self.callbacks.on_user_transcript(in_text, turn_complete)

        out_tx = sc.get("outputTranscription") or sc.get("output_transcription")
        if isinstance(out_tx, dict):
            out_text = str(out_tx.get("text") or "").strip()
            if out_text:
                self.callbacks.on_assistant_transcript(out_text)

        model_turn = sc.get("modelTurn") or sc.get("model_turn")
        if not isinstance(model_turn, dict):
            return
        for part in model_turn.get("parts") or []:
            if not isinstance(part, dict) or part.get("thought"):
                continue
            inline = part.get("inlineData") or part.get("inline_data")
            if isinstance(inline, dict):
                b64 = inline.get("data")
                if isinstance(b64, str) and b64:
                    try:
                        pcm = base64.b64decode(b64)
                        if pcm:
                            self.callbacks.on_audio_out(pcm)
                    except Exception:
                        pass
            txt = str(part.get("text") or "").strip()
            if txt:
                self.callbacks.on_assistant_transcript(txt)

    async def _recv_loop(self) -> None:
        ws = self._ws
        if ws is None:
            return
        try:
            async for raw in ws:
                if self._closed:
                    break
                self.handle_server_message(raw)
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            if not self._closed:
                safe = sanitize_secret(f"{type(exc).__name__}: {exc}", self._api_key)
                self.callbacks.on_error(f"Gemini Live stream error: {safe}")
        finally:
            if not self._closed:
                self._ready = False
                self.callbacks.on_closed()

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._ready = False
        task = self._recv_task
        self._recv_task = None
        if task is not None and not task.done():
            task.cancel()
        ws = self._ws
        self._ws = None
        if ws is not None:
            try:
                # Abort transport immediately if close handshake stalls so Kill Switch stays < 100ms
                transport = getattr(ws, "transport", None)
                if transport is not None:
                    transport.abort()
                await asyncio.wait_for(ws.close(), timeout=0.05)
            except Exception:
                pass
