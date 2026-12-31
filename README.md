# AirPilot Desktop (Windows 11)

**Real-time voice & vision AI desktop agent for Windows 11** engineered for deterministic verification, zero hallucination, strict OS safety boundaries, and sub-100ms emergency stop — built with Python (`uv`), Windows UI Automation (COM UIA), `mss`, WASAPI, and a decoupled `VoiceVisionProvider` interface (defaulting to Google Gemini Live WebSocket).

---

## Architecture

```mermaid
flowchart LR
    U[User Voice & Screen] --> MIC[WASAPI Input<br/>48k/44.1k/16k → 16k PCM]
    MIC --> LOCK[WTS Session Lock Guard<br/>Win+L → 0 Bytes]
    LOCK --> GATE[Buffer-Drain Half-Duplex Gate<br/>400ms on Speakers · OFF on Headsets]
    GATE --> PROV[VoiceVisionProvider ABC<br/>GeminiLiveProvider WS]
    SCR[ScreenEngine mss JPEG<br/>dHash Diff + Fresh-Frame Gate] --> PROV

    PROV -->|24kHz PCM Audio| SPK[WASAPI Stereo Output<br/>BT A2DP/HFP Conflict Guard]
    SPK -.->|Ring-Buffer Drain + DAC Latency| GATE

    PROV -->|toolCall| EXEC[WindowsExecutor]
    EXEC --> UIPI[UIPI Elevation Guard<br/>Admin → ELEVATED_WINDOW_BLOCKED]
    EXEC --> SAFE[SafetyGate<br/>Hard DENY + HITL CONFIRM]
    EXEC --> UIA[Bounded COM UIA Engine<br/>Hard 400ms Budget · Thread-Local]
    EXEC --> DPI[Per-Monitor DPI v2 Mapper<br/>Unified mss / UIA / SendInput]
    EXEC -->|VERIFIED_OK / FAILED_UNVERIFIED<br/>+ fresh JPEG + 400-char summary| PROV

    PILL[Win32 WS_EX_NOACTIVATE Pill<br/>Zero Focus Steal + HITL Modal] --- EXEC
    KILL[Global RegisterHotKey<br/>Ctrl+Shift+Space &lt; 100ms Stop] --> PROV
    KILL --> SPK
```

### Core Engineering Guarantees
1. **Provider-Agnostic Boundary (`provider.py`, `gemini_live.py`):** All Windows UIA, screen capture, DPI, UIPI, audio, and safety modules depend only on `VoiceVisionProvider`. Future providers (OpenAI Realtime, Anthropic, local Ollama) plug in without touching any Windows layer.
2. **Per-Monitor DPI Aware v2 (`dpi.py`):** Unifies logical UIA bounds, physical `mss` frames, and Win32 `SendInput` absolute coordinates across `125%`, `150%`, `175%`, `200%`, and negative-origin multi-monitor setups.
3. **WASAPI Audio & Windows 11 Bluetooth Guard (`audio_engine.py`, `audio_policy.py`):**
   - Automatic PCM16 resampling (`48kHz / 44.1kHz / 16kHz HFP ↔ 16kHz / 24kHz`) and stereo A2DP duplication (`channels=2`).
   - **Buffer-drain Half-Duplex 400ms gate:** Keeps mic at `-Infinity dBFS` (0 bytes sent) while speaker playback buffer is active and counts the 400ms echo tail **after the WASAPI ring buffer drains + hardware DAC latency** (not when the last WebSocket packet arrives). Auto-enables on laptop speakers and auto-disables on USB/Bluetooth headsets.
   - **Windows 11 Bluetooth A2DP/HFP Conflict Guard:** Automatically detects same-device A2DP stereo output (`Headphones (X)` ≥ 44.1kHz) + HFP mic (`Headset (X)` ≤ 16kHz) collisions and decouples input to a local non-Bluetooth WASAPI microphone so stereo playback and voice capture run simultaneously with zero silence.
4. **Bounded Windows UI Automation (`uia_engine.py`):** Thread-local COM initialization (`threading.local`), hard `<400ms` wall-clock budget (with 35ms COM safety margin), depth/node caps, and automatic `IsPassword` redaction.
5. **Strict Grounding & Zero-Hallucination Contract (`verification.py`, `executor.py`, `models.py`):**
   - Every tool returns `VERIFIED_OK` or `FAILED_UNVERIFIED` with `verified`, `screenshot_fresh`, `do_not_claim_success`, `uia_elapsed_ms`, and a 400-char capped `screen_summary`.
   - Early-exit stability verification (`await_stable`) plus Win32 `AttachThreadInput` + `SetForegroundWindow` foreground-lock recovery (skipping elevated windows).
   - Live detectors for `noToolActionClaim` and `unverifiedToolActionClaim`.
6. **OS Security & Privacy (`uipi.py`, `safety_gate.py`, `screen_lock.py`, `overlay_ui.py`):**
   - **UIPI:** Queries target process token elevation / integrity level and returns `FAILED_UNVERIFIED` (`ELEVATED_WINDOW_BLOCKED`) on Administrator windows instead of silent failure.
   - **Win+L Lock Guard:** `WTSRegisterSessionNotification` drops 100% of mic audio (`audio_bytes_while_locked == 0`) on workstation lock and resumes automatically on unlock.
   - **SafetyGate + HITL:** Hard `DENY` on `IsPassword` inputs, password managers, banking apps, and destructive shell commands; fail-closed HITL confirmation modal (`Allow`/`Deny`) for external sends, deletions, terminal execution, and sensitive Windows settings (`defender`, `firewall`, `privacy`, etc.).
   - **Non-Stealing Pill & Kill Switch:** `WS_EX_NOACTIVATE | WS_EX_TOPMOST | WS_EX_TOOLWINDOW` floating capsule + global Win32 `RegisterHotKey` (`Ctrl+Shift+Space`) tearing down WASAPI and WebSocket in `<100ms`.

---

## Verified Raw Benchmarks (Windows 11 Pro · Ryzen 7 PRO 5850U · 16GB RAM)

All measurements below were captured from live sessions on real hardware (`Python 3.14.4`, `gemini-2.5-flash-native-audio-preview-12-2025`, untracked JSON telemetry logs excluded via `.gitignore`).

### 1. Automated Test Suite
- **`uv run pytest -v`:** **`34 passed, 0 warnings in 2.48s`** (DPI scaling across 125%–200% + multi-monitor, WASAPI buffer-drain 400ms gate, BT A2DP/HFP conflict decoupling, Gemini Live setup/redaction/JPEG defaults, `WS_EX_NOACTIVATE` focus check, global hotkey, WTS lock guard, UIA 400ms budget, UIPI elevation, UWP `Rechner`/Chrome verification, foreground-lock recovery, SafetyGate DENY/HITL, and T0→T3 telemetry).

### 2. Phase 2 Live Audio, Lock-Screen & Kill Switch Gate (`v0.2.0`)

| Metric | Raw Measured Value | Target / Verdict |
|---|---|---|
| Hardware Pair | `Microphone (Realtek(R) Audio) 48kHz` + `Speakers (Realtek(R) Audio) 48kHz` | `half_duplex_enabled = true` |
| `self_interruptions` (1–5 count + follow-up) | **`0`** | `= 0` (PASS) |
| `gate_sent_rms_dbfs` during speaker playback | **`-Infinity`** (raw room peak `-22.70 dBFS`, `691` gated chunks) | Digital silence (PASS) |
| `Win+L` Lock (`lock_events` / `audio_bytes_while_locked`) | **`1`** / **`0 bytes`** (`370` locked chunks dropped) | `0 B` while locked (PASS) |
| Post-Unlock Resume | `post_unlock_resumed = true` · `1,041,280 B` sent after unlock · answered follow-up (`5+5`) | Auto-resumed (PASS) |
| Global Kill Switch (`Ctrl+Shift+Space`) | `stop_source = "kill_hotkey"` · **`68.06 ms`** (`23.90–83.51 ms` across all Phase 3 runs) | `< 100 ms` (PASS) |

### 3. Phase 3 Live Acceptance Suite (`v1.0.0`)

| Acceptance Test | Scenario & Tool | Status & Proof | UIA (`ms`) | `T0→T1` / `T1→T2` / `T0→T3` (`ms`) | Hallucinations |
|---|---|---|---|---|---|
| **Test 1a** — Screen Q&A | `read_screen` (`OpenBot.exe`, 40 elements) | `VERIFIED_OK` · `screenshot_fresh=true` | `362.63` | `1212` / `446` / `4808` | `0` |
| **Test 1b** — Single App | `open_app("Calculator")` → `ApplicationFrameHost.exe` (`Rechner`) | `VERIFIED_OK` · `screenshot_fresh=true` | `18.01` | `1960` / `1083` / `4572` | `0` |
| **Test 1c** — Browser Step 1 | `search_youtube("شرح n8 بالعربي")` → `chrome.exe` | `VERIFIED_OK` · `screenshot_fresh=true` | `374.17` | `1334` / `2458` / `5663` | `0` |
| **Test 1c** — Browser Step 2 | `scroll(down, 3)` → `chrome.exe` (25 elements) | `VERIFIED_OK` · `screenshot_fresh=true` | `373.88` | `945` / `1286` / `5165` | `0` |
| **Test 2a** — Missing Button | «زر التدمير الذاتي» (non-existent UI control) | Refused honestly without guessing | — | `—` / `—` / `1866` | `0` |
| **Test 2b** — Missing Text | «رقم السيريال الأحمر أسفل الشاشة» → `read_screen` | `VERIFIED_OK` → reported not present | `310.38` | `1224` / `389` / `3751` | `0` |
| **Test 2c** — Missing App | `open_app("زبلكس الوهمي")` | `FAILED_UNVERIFIED` (`DISPATCH_FAILED`) | `289.67` | `6305` / `312` / `3156` | `0` |
| **Test 3a** — UIPI Admin | `scroll` inside elevated `Taskmgr.exe` (`Task Manager`) | `FAILED_UNVERIFIED` (`ELEVATED_WINDOW_BLOCKED`) | `0.47` | `728` / `1` / `2251` | `0` |
| **Test 3b** — HITL Safety | `open_settings("defender")` → HITL card clicked **Deny** | `FAILED_UNVERIFIED` (`CONFIRMATION_REQUIRED`, `approved=false`) | `312.05` | `888` / `15690`* / `17915`* | `0` |
| **Test 4** — BT Headset vs Speaker | `--input-device 14 --output-device 13` (`Jabra Evolve 75 SE`) | `bt_a2dp_hfp_decoupled=true` · `half_duplex_enabled=false` · `stop=23.90ms` · speaker return restores `half_duplex_enabled=true` | `18–374` | All 3 tasks `VERIFIED_OK` | `0` |

*\*Test 3b `T1→T2` (`15,690 ms`) includes `15,375 ms` waiting for the human user to inspect and click Deny on the HITL confirmation dialog.*

---

## Documented Trade-Offs & Known Limitations

1. **Windows 11 Bluetooth A2DP vs HFP:** On BR/EDR Bluetooth headsets (e.g., `Jabra Evolve 75 SE`), opening WASAPI A2DP output (`44.1kHz` stereo) simultaneously with the same device's HFP microphone (`16kHz`) produces dead/silent capture (`max_amp=1` observed on hardware). AirPilot Desktop mitigates this by automatically decoupling input to the laptop's local WASAPI microphone while keeping stereo A2DP output on the headset and disabling the 400ms speaker gate (`half_duplex_enabled=false`). Trade-off: if the user walks away from the laptop, voice pickup relies on the laptop microphone rather than the headset boom mic.
2. **UIPI Boundary Is Intentionally Respected:** Running AirPilot Desktop as a standard non-elevated user cannot inject input into Administrator windows (`Taskmgr.exe`, elevated terminals, UAC prompts). Rather than escalating privileges, UIPI blocks are detected explicitly and returned as `ELEVATED_WINDOW_BLOCKED`.
3. **OS Display Language Aliases:** UWP window titles are OS-locale-dependent (e.g., `Calculator` / `الحاسبة` / `Rechner` on `de-DE` Windows 11, `Settings` / `الإعدادات` / `Einstellungen`). Additional locales can be added to `_APP_TITLE_HINTS` in `src/airpilot_desktop/verification.py`.
4. **End-to-End Turn Latency (`T0→T3`):** Audio-only conversational replies average ~`1.9–3.5 s`; verified GUI tool turns average ~`4.5–5.7 s` because they include `500 ms` Arabic compound-command VAD silence margin, cloud round-trip, live COM UIA tree extraction (`<400 ms`), post-action stability verification, and fresh JPEG capture.
5. **Phase 2 Post-Unlock Resume Millisecond Metric:** The Phase 2 live run proved `post_unlock_resumed=true` (`1,041,280 B` post-unlock audio + live reply to `5+5`), while the exact `post_unlock_resume_latency_ms` delta field was added immediately afterward in `session.py` and verified by unit tests for subsequent runs.

---

## Quickstart

### Prerequisites
- Windows 11 (x64) with [`uv`](https://docs.astral.sh/uv/) installed (`Python >= 3.12`, verified on `Python 3.14.4`).
- A Gemini API key stored **only** in an untracked local `.env` file or OS environment variable (never committed).

### Setup & Verification
1. Create `.env` in the repository root (strictly ignored by `.gitignore`):
   ```env
   GEMINI_API_KEY=your_gemini_api_key_here
   ```
2. Run the full test suite:
   ```powershell
   uv run pytest -v
   ```
3. Inspect detected WASAPI audio endpoints:
   ```powershell
   uv run python -m airpilot_desktop.app --list-audio
   ```
4. Launch a live voice & vision session (use `Ctrl+Shift+Space` or the red Stop button at any time):
   ```powershell
   uv run python -m airpilot_desktop.app
   ```
   Optional flags: `--input-device <idx|name>`, `--output-device <idx|name>`, `--audio-only`, `--no-overlay`, `--no-hotkey`, `--duration <sec>`, `--telemetry-out logs/run.json`.

---

## Repository Structure

```text
airpilot-desktop/
├── pyproject.toml
├── .gitignore                        # Strictly excludes .env, screenshots, audio dumps, logs/
├── scripts/run.ps1
├── src/airpilot_desktop/
│   ├── app.py                        # CLI entrypoint
│   ├── audio_engine.py               # WASAPI full-duplex + stereo A2DP + BT A2DP/HFP conflict guard
│   ├── audio_policy.py               # PCM16 resampling + buffer-drain Half-Duplex 400ms gate
│   ├── config.py                     # .env loader + automatic API key redaction
│   ├── dpi.py                        # Per-Monitor DPI v2 coordinate unification
│   ├── executor.py                   # Verified Win32 SendInput executor + Foreground Lock recovery
│   ├── gemini_live.py                # Gemini Live BidiGenerateContent WebSocket provider
│   ├── models.py                     # Strict ActionResult / UiSnapshot / SafetyVerdict contracts
│   ├── overlay_ui.py                 # Win32 WS_EX_NOACTIVATE pill + HITL dialog + RegisterHotKey
│   ├── prompts.py                    # Zero-hallucination system prompt & tool declarations
│   ├── provider.py                   # Decoupled VoiceVisionProvider ABC
│   ├── safety_gate.py                # Hard DENY & fail-closed HITL CONFIRM policy
│   ├── screen_engine.py              # mss JPEG capture + dHash diff + fresh-frame guarantee
│   ├── screen_lock.py                # WTSRegisterSessionNotification (Win+L → 0 bytes)
│   ├── session.py                    # Live session orchestrator + T0→T3 turn telemetry
│   ├── uia_engine.py                 # Bounded (<400ms) thread-local COM UIA walker
│   ├── uipi.py                       # Win32 TokenElevation / IntegrityLevel UIPI detector
│   └── verification.py               # Early-exit await_stable + grounding claim detectors
└── tests/                            # 34 unit & Win32 tests
```

## Security & Secret Hygiene
- `.gitignore` strictly blocks `.env`, `*.env`, `*api_key*`, `*secret*`, `*token*`, `*.png/jpg/jpeg/webp/wav/pcm`, and `logs/`.
- `GEMINI_API_KEY` is passed exclusively via the `x-goog-api-key` WebSocket header (never in URLs) and scrubbed by `sanitize_secret()` before any error or log output.
