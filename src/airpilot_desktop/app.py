"""CLI entrypoint for AirPilot Desktop (Windows 11) live voice & vision session."""

from __future__ import annotations

import argparse
import asyncio
import json
import signal
import sys
import time

from airpilot_desktop.audio_engine import select_wasapi_endpoints
from airpilot_desktop.config import load_config
from airpilot_desktop.session import LiveDesktopSession


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="airpilot-desktop", description="AirPilot Desktop (Windows 11) Live Agent")
    p.add_argument("--no-overlay", action="store_true", help="Disable floating pill UI")
    p.add_argument("--no-hotkey", action="store_true", help="Disable global Ctrl+Shift+Space Kill Switch")
    p.add_argument("--audio-only", action="store_true", help="Disable background 1-FPS screen pump")
    p.add_argument("--input-device", default=None, help="WASAPI input device index or name substring")
    p.add_argument("--output-device", default=None, help="WASAPI output device index or name substring")
    p.add_argument("--duration", type=float, default=None, help="Optional auto-stop duration in seconds")
    p.add_argument("--telemetry-out", default=None, help="Optional path to write redacted JSON telemetry summary")
    p.add_argument("--list-audio", action="store_true", help="Print detected WASAPI endpoints and exit")
    return p


def _parse_dev(raw: str | None) -> int | str | None:
    if raw is None:
        return None
    try:
        return int(raw)
    except ValueError:
        return raw


def main(argv: list[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    if args.list_audio:
        ep = select_wasapi_endpoints(_parse_dev(args.input_device), _parse_dev(args.output_device))
        print(json.dumps(ep.__dict__, ensure_ascii=False, indent=2))
        return 0

    cfg = load_config()
    if not cfg.gemini_api_key:
        print(
            "ERROR: GEMINI_API_KEY is not set. Add it to an untracked .env file or set $env:GEMINI_API_KEY.",
            file=sys.stderr,
        )
        return 2

    session = LiveDesktopSession(
        config=cfg,
        enable_overlay=not args.no_overlay,
        enable_hotkey=not args.no_hotkey,
        enable_screen_pump=not args.audio_only,
        input_device=_parse_dev(args.input_device),
        output_device=_parse_dev(args.output_device),
    )

    def _on_sigint(_sig: int, _frame: object) -> None:
        session.request_stop_sync("sigint", time.perf_counter())

    signal.signal(signal.SIGINT, _on_sigint)
    telemetry = asyncio.run(session.run(duration_sec=args.duration))
    payload = json.dumps(telemetry.to_dict(), ensure_ascii=False, indent=2)
    if args.telemetry_out:
        from pathlib import Path
        out_path = Path(args.telemetry_out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(payload, encoding="utf-8")
    print(payload, flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
