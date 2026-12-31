# `ssocool.app/chita` Local Draft Report

- **Draft HTML:** `site_draft/chita.html`
- **Live Deploy Status:** Local draft ONLY — no Cloudflare deployment performed and no live `ssocool-mvp` or `곱게보내기학교` files were modified (`ssocool-mvp` was inspected read-only for design tokens).

## Design & Content Summary
- Matched `ssocool-mvp` design tokens (`--paper`, `--ink`, `--accent`, `--dim`, `--card`, `--bw: 2px`, `--off: 5px`, `Pretendard Variable`) and `ssocool_mood` (`default` / `dawn` / `vivid`) theme toggle in a compact sticky header.
- Included all required sections: Hero (`공개 배포 준비중`), 3-Step Setup Cards (`STEP 1` Tailscale + BYOK `:8798` placeholder + checklist, `STEP 2` Android APK `준비중` + 3 required permissions checklist, `STEP 3` optional `https://github.com/HyunSeob/droidpod` + protected-app warning), 3-line real-world feature summary (auto tempo calibration, Bluetooth/screen-off power saving, noise filtering + `keyterms`), Coupang Partners gear slots with required disclosure banner, 3-item FAQ (`비용`, `음성 데이터 경로`, `안드로이드 전용`), and `@ssocoolapp` footer CTA.

## Verification Results
- **Visual & Layout Check (Playwright Chromium):**
  - Desktop (`1280x900`) & Mobile (`390x844`): `scrollWidth - innerWidth = 0` (zero horizontal overflow), `console_errors = []`.
  - Verified default light theme (`--paper: #faf8f4`) and `dawn` dark theme (`data-theme="dawn"`, `--paper: #161513`), Korean font rendering, interactive FAQ accordion, and theme toggle.
  - Visual screenshots captured in local scratch workspace (`chita_desktop_default.png`, `chita_desktop_dawn.png`, `chita_mobile_default.png`, `chita_mobile_dawn.png`).
- **Secret & Private IP Scan:**
  - Checked `site_draft/chita.html` for private IPs, usernames, keys, and local paths — **0 hits**.

## Live Mismatch & Pending Placeholders
- **YouTube Handle Mismatch:** Live `ssocool-mvp` currently links to `@ssocoolapp`, whereas this draft links to `https://www.youtube.com/@ssocoolapp` per task instructions (live `ssocool-mvp` was left untouched).
- **Pending Placeholders:** Public APK download URL (`STEP 2`), Coupang Partners affiliate URLs (`브리츠 BZ-QR3` / 차량용 거치대 / 미니 PC), and update notification CTA link are marked as `준비중`.
