# Contributing to Chita / 기여 가이드

Chita welcomes contributions from human developers and AI-assisted workflows alike (Claude Code, OpenAI Codex, Antigravity, etc.).

## License (AGPL-3.0)
This project is licensed under the **GNU Affero General Public License v3.0 (AGPL-3.0)** — see [LICENSE](./LICENSE).
- By submitting a Pull Request, you agree that your contributions will be licensed under AGPL-3.0.
- Any modified network service deployment (SaaS/hosted bridge) must comply with AGPL-3.0 source-availability obligations.

## Privacy & Security Rules (Required for Every PR)
Never commit or include in code, tests, docs, or commit messages:
1. API keys, tokens, `.env`, or keystore/signing files (`*.keystore`, `*.jks`).
2. Personal Tailscale / LAN IP addresses (`100.x.x.x`), Tailscale MagicDNS hostnames, email addresses, or personal home directory paths.
3. Built APKs (`dist/*.apk`), personal vocabularies (`shared/glossary.json`), or voice logs (`logs/`).

## Before Opening a PR
1. Keep test fixtures synthetic (e.g., `127.0.0.1` or RFC 6598 `100.64.0.1` placeholders).
2. Run Python tests:
   ```bash
   python -m py_compile mobile_bridge.py send_chita_cmd.py smart_turn.py
   python -m unittest discover -s tests -v
   ```
3. If modifying `android/`, run Android unit tests:
   ```bash
   cd android && ./gradlew testDebugUnitTest
   ```
