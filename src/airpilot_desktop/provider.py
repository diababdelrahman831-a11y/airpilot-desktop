"""Decoupled Voice & Vision AI Provider interface (Windows layer stays 100% provider-agnostic)."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Callable, Protocol


@dataclass(frozen=True)
class ProviderConfig:
    provider_name: str = "gemini_live"
    model: str = "gemini-2.5-flash-native-audio-preview-12-2025"
    silence_duration_ms: int = 500
    media_resolution: str = "MEDIA_RESOLUTION_MEDIUM"
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ToolCallEvent:
    call_id: str
    name: str
    args: dict[str, Any]


class ProviderCallbacks(Protocol):
    def on_ready(self) -> None: ...
    def on_audio_out(self, pcm24k: bytes) -> None: ...
    def on_assistant_transcript(self, text: str) -> None: ...
    def on_user_transcript(self, text: str, is_final: bool) -> None: ...
    def on_tool_call(self, call: ToolCallEvent) -> None: ...
    def on_interrupted(self) -> None: ...
    def on_error(self, message: str) -> None: ...
    def on_closed(self) -> None: ...


class VoiceVisionProvider(ABC):
    """
    Abstract real-time multimodal provider contract.
    Phase 2 implements `GeminiLiveProvider`; future providers (OpenAI Realtime, Claude, Ollama)
    implement this same interface without modifying any Windows UIA/MSS/Executor/Safety code.
    """

    def __init__(self, config: ProviderConfig, callbacks: ProviderCallbacks) -> None:
        self.config = config
        self.callbacks = callbacks

    @abstractmethod
    async def connect(self, system_prompt: str, tool_declarations: list[dict[str, Any]]) -> None:
        """Open provider session and complete setup handshake."""

    @abstractmethod
    async def send_audio(self, pcm16k: bytes) -> bool:
        """Stream 16kHz mono PCM16 microphone audio."""

    @abstractmethod
    async def send_screen_frame(self, image_bytes: bytes, mime_type: str) -> bool:
        """Send an encoded screenshot frame."""

    @abstractmethod
    async def send_tool_response(self, call_id: str, name: str, payload: dict[str, Any]) -> bool:
        """Return structured ActionResult.to_tool_response() payload."""

    @abstractmethod
    async def close(self) -> None:
        """Cleanly terminate the provider transport."""
