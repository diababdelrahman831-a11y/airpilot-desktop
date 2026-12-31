# AirPilot Desktop (Windows 11)

Real-time voice & vision AI desktop agent for Windows 11 with strict grounding, bounded Windows UI Automation, Per-Monitor DPI v2 coordinate unification, UIPI elevation detection, `WTSRegisterSessionNotification` lock-screen 0-byte mic cutoff, and Human-in-the-Loop (HITL) safety.

## Phase 1 (`v0.1.0`) — Local Core
- **DPI (`dpi.py`)**: Per-Monitor DPI Aware v2 + unified physical coordinate mapping across `mss`, UIA, and Win32 input.
- **UIPI (`uipi.py`)**: Elevated (Administrator) window detection returning `FAILED_UNVERIFIED` / `ELEVATED_WINDOW_BLOCKED`.
- **Screen Lock (`screen_lock.py`)**: `WTSRegisterSessionNotification` (`Win+L`) instant lock guard (0-byte mic cutoff).
- **Audio Policy (`audio_policy.py`)**: PCM16 resampling (48kHz/44.1kHz/16kHz HFP <-> 16kHz/24kHz Gemini Live) + auto Half-Duplex 400ms gate (enabled on laptop speakers, disabled on USB/Bluetooth headsets).
- **Screen Engine (`screen_engine.py`)**: `mss` capture, perceptual dHash diffing, strict fresh-frame capture (never returns stale frames).
- **UIA Engine (`uia_engine.py`)**: Hard 400ms timeout budget, bounded tree depth and node cap for responsive inspection on browsers & VS Code.
- **Safety Gate (`safety_gate.py`)**: Hard `DENY` for `IsPassword` fields, password managers, banking apps, and destructive commands; strict HITL `CONFIRM` for external sends, deletions, terminal commands, and sensitive settings.
- **Verification & Grounding (`verification.py` & `executor.py`)**: `VERIFIED_OK` / `FAILED_UNVERIFIED` contract, `do_not_claim_success`, 400-char `screen_summary` cap, and `noToolActionClaim` / `unverifiedToolActionClaim` detectors.
- **Provider Interface (`provider.py`)**: Decoupled `VoiceVisionProvider` abstraction (ready for Gemini Live in Phase 2 and alternate models later).

## Run Tests
```powershell
uv run pytest -v
```
