# Jarvis Mic — Desktop Voice Badge Client (Windows, Python Source)

Desktop always-on voice badge client (`jarvis_mic.py`) with ElevenLabs `scribe_v2` STT (+ local Whisper fallback), speaker echo suppression, Ollama transcript cleanup/routing, and optional Tailscale central bridge forwarding (`Chita mobile_bridge.py`).

> **Release Status:** Currently distributed as **Python source** for Windows (`start_jarvis_mic.cmd` / `.venv`). Standalone **PyInstaller `.exe` packaging** is planned for a future public Windows release.

## Setup (BYOK + `.env`)

1. **Create `.env` from `.env.example`:**
   ```powershell
   copy .env.example .env
   ```
   Fill in your own `ELEVENLABS_API_KEY`, `JARVIS_MYAI_URL`, and optional `JARVIS_CENTRAL_BRIDGE_URL` (e.g., `http://<YOUR-PC-TAILSCALE-IP>:8798`) plus `JARVIS_REPLY_ALLOW_IPS`.
2. **Prepare Vocabulary (`glossary.json`):**
   ```powershell
   copy glossary.example.json glossary.json
   ```
   If `JARVIS_CENTRAL_BRIDGE_URL` points to a running Chita bridge, `jarvis_mic.py` automatically syncs glossary terms and few-shot examples from `/memory`.
3. **Run:**
   - Foreground check: `python jarvis_mic.py --check`
   - Background badge UI: `start_jarvis_mic.cmd` (`pythonw`)
   - Controls: right-click tray/badge (`일시정지`/`로그 열기`/`종료`), `F8` immediate send, `F9` pause/resume.

## Security
- `.env`, `glossary.json`, `router_examples.jsonl`, `router_tags.txt`, and `logs/` are excluded by `.gitignore`.
- No API keys or private Tailscale IPs are hardcoded in source defaults.
