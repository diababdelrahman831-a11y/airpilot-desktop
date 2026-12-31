"""Secure configuration & secret hygiene (loads GEMINI_API_KEY from env or untracked .env; never prints/logs it)."""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import re

from dotenv import load_dotenv

_GOOGLE_KEY_PATTERN = re.compile(r"AIza[0-9A-Za-z_\-]{20,}")


def sanitize_secret(text: str, api_key: str = "") -> str:
    """Redact API keys from any log line, traceback, URL, or error message."""
    out = str(text or "")
    if api_key:
        out = out.replace(api_key, "[REDACTED_API_KEY]")
    out = _GOOGLE_KEY_PATTERN.sub("[REDACTED_API_KEY]", out)
    return out


@dataclass(frozen=True)
class DesktopConfig:
    gemini_api_key: str
    model: str = "gemini-2.5-flash-native-audio-preview-12-2025"
    base_url: str = "https://generativelanguage.googleapis.com/v1beta"
    silence_duration_ms: int = 500
    start_sensitivity: str = "START_SENSITIVITY_LOW"
    end_sensitivity: str = "END_SENSITIVITY_HIGH"
    media_resolution: str = "MEDIA_RESOLUTION_MEDIUM"
    half_duplex_tail_ms: float = 400.0
    frame_interval_ms: int = 1000
    kill_hotkey: str = "Ctrl+Shift+Space"

    def __repr__(self) -> str:
        return (
            f"DesktopConfig(model={self.model!r}, silence_duration_ms={self.silence_duration_ms}, "
            f"start_sensitivity={self.start_sensitivity!r}, api_key={'SET' if self.gemini_api_key else 'MISSING'})"
        )


def load_config(env_path: Path | None = None) -> DesktopConfig:
    """Load configuration from OS environment or untracked `.env` file without overriding existing env vars."""
    target = env_path or (Path.cwd() / ".env")
    if target.is_file():
        load_dotenv(dotenv_path=target, override=False)

    api_key = (os.environ.get("GEMINI_API_KEY") or "").strip()
    model = (os.environ.get("AIRPILOT_GEMINI_MODEL") or "gemini-2.5-flash-native-audio-preview-12-2025").strip()
    silence_ms = int(os.environ.get("AIRPILOT_SILENCE_MS") or "500")
    return DesktopConfig(
        gemini_api_key=api_key,
        model=model,
        silence_duration_ms=silence_ms,
    )
