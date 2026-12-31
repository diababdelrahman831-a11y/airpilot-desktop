# AirPilot Desktop (Windows 11)

Real-time voice & vision AI desktop agent for Windows 11 with strict grounding, bounded Windows UI Automation, Per-Monitor DPI v2 coordinate unification, UIPI elevation detection, `WTSRegisterSessionNotification` lock-screen 0-byte mic cutoff, buffer-drain Half-Duplex 400ms speaker gate, Win32 `WS_EX_NOACTIVATE` floating pill, global `RegisterHotKey` Kill Switch, and Human-in-the-Loop (HITL) safety.

## Phase 1 (`v0.1.0`) — Local Core
- **DPI (`dpi.py`)**: Per-Monitor DPI Aware v2 + unified physical coordinate mapping across `mss`, UIA, and Win32 `SendInput`.
- **UIPI (`uipi.py`)**: Elevated (Administrator) window detection returning `FAILED_UNVERIFIED` / `ELEVATED_WINDOW_BLOCKED`.
- **Screen Lock (`screen_lock.py`)**: `WTSRegisterSessionNotification` (`Win+L`) instant lock guard (0-byte mic cutoff).
- **Audio Policy (`audio_policy.py`)**: PCM16 resampling (`48kHz/44.1kHz/16kHz HFP ↔ 16kHz/24kHz`) + buffer-drain-aware Half-Duplex 400ms gate (auto ON for speakers, auto OFF for USB/Bluetooth headsets).
- **Screen Engine (`screen_engine.py`)**: `mss` capture, perceptual dHash diffing, strict fresh-frame capture.
- **UIA Engine (`uia_engine.py`)**: Hard 400ms timeout budget, bounded depth & node caps.
- **Safety Gate (`safety_gate.py`)**: Hard `DENY` for `IsPassword` fields, password managers, banking apps, and destructive commands; strict HITL `CONFIRM` for external sends, deletions, terminal commands, and sensitive settings.
- **Verification & Grounding (`verification.py` & `executor.py`)**: `VERIFIED_OK` / `FAILED_UNVERIFIED` contract, `do_not_claim_success`, 400-char `screen_summary` cap, and `noToolActionClaim` / `unverifiedToolActionClaim` detectors.
- **Provider Interface (`provider.py`)**: Decoupled `VoiceVisionProvider` abstraction.

## Phase 2 (`v0.2.0`) — Live Voice, Gemini Live, Floating Pill & Kill Switch
- **WASAPI Audio Engine (`audio_engine.py`)**: Live full-duplex WASAPI streams with automatic resampling and `400ms` tail counted **after actual playback ring-buffer drain + DAC latency**.
- **Gemini Live Provider (`gemini_live.py`, `prompts.py`, `config.py`)**: Bidirectional WebSocket (`BidiGenerateContent`) with `x-goog-api-key` header, `silenceDurationMs=500`, `START_SENSITIVITY_LOW`, and automatic secret redaction.
- **Floating Pill & Kill Switch (`overlay_ui.py`)**: Win32 `WS_EX_NOACTIVATE` Always-on-Top pill (zero focus steal), Red Stop button, HITL confirmation modal, and global `RegisterHotKey` (`Ctrl+Shift+Space`) tearing down mic + WebSocket in `<100ms`.
- **Session Orchestrator (`session.py`, `app.py`)**: Full live telemetry (`stop_latency_ms`, `audio_bytes_while_locked`, `self_interruptions`, grounding counters).

## Setup & Run
1. Create an untracked `.env` file in the repo root (blocked by `.gitignore`):
   ```env
   GEMINI_API_KEY=your_key_here
   ```
2. Run all unit & Win32 tests:
   ```powershell
   .\scripts\run.ps1 -m pytest -v
   ```
3. Run live session (use `--output-device 12` to force laptop speakers, or omit for default WASAPI device):
   ```powershell
   .\scripts\run.ps1 -m airpilot_desktop.app
   ```
