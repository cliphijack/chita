"""PC 브릿지(:8798/feedback) -> Android Chita 원격 커맨드 전송 헬퍼."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
import urllib.error
import urllib.request


def _load_local_host() -> str:
    env_host = os.environ.get("CHITA_BRIDGE_HOST", "").strip()
    if env_host:
        return env_host
    env_file = Path(__file__).resolve().parent / ".env"
    if env_file.is_file():
        for raw in env_file.read_text(encoding="utf-8-sig", errors="ignore").splitlines():
            s = raw.strip()
            if s.startswith("CHITA_BRIDGE_HOST="):
                val = s.split("=", 1)[1].strip().strip('"').strip("'")
                if val:
                    return val
    return "127.0.0.1"


DEFAULT_HOST = _load_local_host()
DEFAULT_PORT = int(os.environ.get("CHITA_BRIDGE_PORT", "8798") or "8798")


def post_command(
    cmd: str,
    args: dict[str, object] | None = None,
    *,
    text: str = "",
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    timeout: float = 5.0,
) -> str:
    payload: dict[str, object] = {
        "type": "command",
        "cmd": cmd,
        "args": args or {},
    }
    if text:
        payload["text"] = text
    url = f"http://{host}:{port}/feedback"
    req = urllib.request.Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        method="POST",
        headers={"Content-Type": "application/json; charset=utf-8"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="replace")


def parse_cli_args(argv: list[str] | None = None) -> tuple[str, dict[str, object], str, str, int]:
    p = argparse.ArgumentParser(description="Chita 폴드5 원격 제어 커맨드 전송")
    p.add_argument("--host", default=DEFAULT_HOST)
    p.add_argument("--port", type=int, default=DEFAULT_PORT)
    p.add_argument("--text", default="", help="선택 안내 문구(말풍선/TTS)")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("pause", help="치타 일시정지")
    sub.add_parser("resume", help="치타 재개")
    sub.add_parser("center", help="치타 화면 중앙 이동")
    sub.add_parser("check_update", help="업데이트 확인")

    m = sub.add_parser("tts_mode", help="TTS 모드(off|bt_only|always)")
    m.add_argument("mode", choices=("off", "bt_only", "always"))

    r = sub.add_parser("tts_rate", help="TTS 속도(1.0|1.25|1.5|1.75)")
    r.add_argument("rate", type=float)

    b = sub.add_parser("barge_in", help="끼어들기(on|off)")
    b.add_argument("state", choices=("on", "off"))

    for alias in ("silence", "silence_sec"):
        s = sub.add_parser(alias, help="침묵 대기 시간(1.0|1.5|2.2|3.0)")
        s.add_argument("sec", type=float)

    ms = sub.add_parser("mic_source", help="마이크 소스(headset|phone)")
    ms.add_argument("source", choices=("headset", "phone"))

    fs = sub.add_parser("font_size", help="말풍선 글자 크기(12|14|17|20)")
    fs.add_argument("sp", type=int)

    v = sub.add_parser("volume", help="볼륨(0~100)")
    v.add_argument("percent", type=int)

    oa = sub.add_parser("open_app", help="안드로이드 앱 실행(패키지명)")
    oa.add_argument("package")

    sp = sub.add_parser("speak", help="즉시 TTS 발화")
    sp.add_argument("message")

    nt = sub.add_parser("notify", help="말풍선 알림 표시")
    nt.add_argument("first")
    nt.add_argument("second", nargs="?", default="")

    dm = sub.add_parser("driving_mode", help="주행 모드(on|off)")
    dm.add_argument("state", choices=("on", "off"))

    ns = p.parse_args(argv)
    cmd = ns.cmd
    args: dict[str, object] = {}

    if cmd in ("silence", "silence_sec"):
        cmd = "silence_sec"
        args = {"sec": ns.sec}
    elif cmd == "tts_mode":
        args = {"mode": ns.mode}
    elif cmd == "tts_rate":
        args = {"rate": ns.rate}
    elif cmd == "barge_in":
        args = {"enabled": ns.state == "on"}
    elif cmd == "mic_source":
        args = {"source": ns.source}
    elif cmd == "font_size":
        args = {"sp": ns.sp}
    elif cmd == "volume":
        args = {"percent": ns.percent}
    elif cmd == "open_app":
        args = {"package": ns.package}
    elif cmd == "speak":
        args = {"text": ns.message}
    elif cmd == "notify":
        if ns.second:
            args = {"title": ns.first, "text": ns.second}
        else:
            args = {"text": ns.first}
    elif cmd == "driving_mode":
        args = {"enabled": ns.state == "on"}

    return cmd, args, ns.text, ns.host, ns.port


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    cmd, args, text, host, port = parse_cli_args()
    try:
        out = post_command(cmd, args, text=text, host=host, port=port)
        print(out, flush=True)
        return 0
    except urllib.error.HTTPError as exc:
        print(f"[오류] HTTP {exc.code}: {exc.read().decode('utf-8', errors='replace')}", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"[오류] {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
