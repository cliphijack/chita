# Chita — Tailscale Private Voice Assistant (Android Overlay + BYOK PC Bridge)

Fast, private Korean voice assistant for driving & hands-free workflows: speak to a floating Android overlay over your own Tailscale mesh, transcribe & clean up via your own PC bridge (BYOK), and hear optional Bluetooth TTS replies with barge-in support.

> **Status:** Early public release preparation (`local` PC bridge + Android source ready; prebuilt release-signed APK and macOS / Windows desktop installers are TBD).

## Repository Structure

```
chita/
├── mobile_bridge.py          # Self-hosted PC voice bridge (:8798, Tailscale/localhost)
├── smart_turn.py             # smart-turn-v3.2 CPU turn-completion detector
├── send_chita_cmd.py         # Remote control CLI for Android client commands
├── shared/                   # Glossary templates & local SSOT state (personal files gitignored)
├── android/                  # Kotlin Android overlay client (BT headset mic + TTS + barge-in)
├── desktop/                  # Windows desktop voice badge client (jarvis_mic + WebView2 widget)
├── site_draft/               # Local web setup/landing draft
└── tests/                    # Python bridge + desktop integration tests
```

## Architecture

1. **Android Overlay App (`android/`)**
   - Floating Chita badge overlay with Bluetooth headset mic routing (`AudioManager` / SCO), Bluetooth-only TTS with automatic barge-in, adaptive silence endpointing, and safe drag/fold bounds.
   - Connects **directly over your Tailscale network** (`100.64.0.0/10`) to your own PC bridge — **no third-party relay server**, **no API keys bundled in the APK**.
2. **Desktop Voice Badge Client (`desktop/`)**
   - Windows always-on floating voice badge (`desktop/jarvis_mic.py` + `desktop/mascots/cheetah_widget.html`) with ElevenLabs `scribe_v2` STT (+ local Whisper fallback), speaker echo suppression, and optional Tailscale central bridge forwarding (`:8798/voice`).
   - Also includes `desktop/send_jarvis_feedback.py` for glossary/example/reply updates.
3. **PC Mobile Bridge (`mobile_bridge.py`, port `8798`)**
   - Accepts audio only from Tailscale (`100.64.0.0/10`) and loopback (`127.0.0.1` / `::1`).
   - Runs optional `ffmpeg` noise filtering, `smart-turn-v3.2` incomplete-turn holding & merging, daily + 7-day weekly weighted self-calibration (`VoiceAutoCalibrator`), ElevenLabs `scribe_v2` STT (with your own key), and local Ollama LLM cleanup/routing.
   - Optional always-on Android phone server setup link: [DroidPod](https://github.com/HyunSeob/droidpod).
   - Creator YouTube channel: [@ssocoolapp](https://www.youtube.com/@ssocoolapp).

## Quick Setup (BYOK + Own Tailscale IP)

1. **Configure PC Bridge (`.env`):**
   ```powershell
   copy .env.example .env
   ```
   Edit `.env` (gitignored) and set:
   - `ELEVENLABS_API_KEY` (your ElevenLabs key for Scribe v2)
   - `CHITA_MYAI_URL` (e.g. `http://127.0.0.1:11434/api/chat` or your GPU PC's Tailscale Ollama URL)
   - `CHITA_ORCA_BOT` / `CHITA_ORCA_SERVER` (required core Orca runtime bot & server target)
2. **Prepare Vocabulary (`shared/glossary.json`):**
   ```powershell
   copy shared\glossary.example.json shared\glossary.json
   ```
   Add your own custom proper nouns and deterministic typo fixes in `shared/glossary.json` (gitignored).
3. **Run Bridge (`:8798`):**
   ```powershell
   python mobile_bridge.py
   ```
   Verify health at `http://127.0.0.1:8798/health`.
4. **Configure Android App (`android/`):**
   - Optional build-time default URL: add `CHITA_DEFAULT_BRIDGE_URL=http://<YOUR-PC-TAILSCALE-IP>:8798` in gitignored `android/local.properties`.
   - Or leave blank and enter your PC's `http://<YOUR-PC-TAILSCALE-IP>:8798` directly in the app settings screen after launch.
5. **Run Desktop Badge Client (Optional, `desktop/`):**
   ```powershell
   copy desktop\.env.example desktop\.env
   copy desktop\glossary.example.json desktop\glossary.json
   python desktop\jarvis_mic.py --check
   ```

## Security Model
- Zero API keys or private Tailscale IPs are stored in the repository or compiled into default Android builds.
- `.env`, `android/local.properties`, `shared/glossary.json`, `shared/router_examples.jsonl`, `shared/voice_profile.json`, `logs/`, and `dist/` are excluded via `.gitignore`.
- `mobile_bridge.py` rejects non-Tailscale/non-loopback HTTP requests (`403 forbidden_ip`).

## License & Contributing
- **License:** [GNU Affero General Public License v3.0 (AGPL-3.0)](./LICENSE) — self-hosted personal use is free; modified network/SaaS deployments require AGPL-3.0 source disclosure.
- **Contributing:** See [CONTRIBUTING.md](./CONTRIBUTING.md) (PRs including Claude Code, Codex, and Antigravity workflows welcome).

## Current Roadmap / Release Pending Items
- [ ] Prebuilt release-signed Android APK (currently build from `android/` with Android Studio / Gradle).
- [ ] Windows `.exe` / macOS `.dmg` one-click PC bridge installer (currently Python CLI).
