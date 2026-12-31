"""중앙 SSOT(:8798/feedback) + 원격 데스크톱(:8799/feedback) 피드백/답장 전송 헬퍼."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
import urllib.error
import urllib.request


def _load_dotenv(path: Path) -> None:
    if not path.is_file():
        return
    try:
        for raw in path.read_text(encoding="utf-8-sig", errors="ignore").splitlines():
            s = raw.strip()
            if not s or s.startswith("#") or "=" not in s:
                continue
            k, v = s.split("=", 1)
            key = k.strip()
            val = v.strip().strip('"').strip("'")
            if key and val:
                os.environ.setdefault(key, val)
    except OSError:
        pass


_load_dotenv(Path(__file__).resolve().parent / ".env")

CENTRAL_HOST = os.environ.get("JARVIS_CENTRAL_HOST", "127.0.0.1").strip()
CENTRAL_PORT = int(os.environ.get("JARVIS_CENTRAL_PORT", "8798") or "8798")
WORK_PC_HOST = os.environ.get("JARVIS_WORK_PC_HOST", "").strip()
WORK_PC_PORT = int(os.environ.get("JARVIS_WORK_PC_PORT", "8799") or "8799")


def post_feedback(payload: dict[str, object], host: str, port: int, timeout: float = 5.0) -> str:
    url = f"http://{host}:{port}/feedback"
    req = urllib.request.Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        method="POST",
        headers={"Content-Type": "application/json; charset=utf-8"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="replace")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="중앙 SSOT(:8798) + 원격 jarvis_mic 피드백/답장 전송")
    p.add_argument("--host", default=CENTRAL_HOST, help=f"중앙 SSOT 브릿지 호스트 (기본: {CENTRAL_HOST})")
    p.add_argument("--port", type=int, default=CENTRAL_PORT, help="중앙 SSOT 브릿지 포트 (기본: 8798)")
    p.add_argument("--work-host", default=WORK_PC_HOST, help="원격 jarvis_mic 호스트 (미설정 시 생략)")
    p.add_argument("--work-port", type=int, default=WORK_PC_PORT, help="원격 PC jarvis_mic 포트 (기본: 8799)")
    p.add_argument("--no-mirror", action="store_true", help="원격 PC(:8799) 미러 전송 생략")
    sub = p.add_subparsers(dest="type", required=True)

    c = sub.add_parser("correction", help="오타 교정 쌍 추가")
    c.add_argument("wrong")
    c.add_argument("right")

    t = sub.add_parser("term", help="고유명사 추가")
    t.add_argument("term")

    e = sub.add_parser("example", help="few-shot 판단 예시 추가")
    e.add_argument("--raw", required=True)
    e.add_argument("--action", required=True, choices=("SEND_SANTA", "LOG_ONLY"))
    e.add_argument("--tag", default="[일반]")
    e.add_argument("--text", default="")
    e.add_argument("--reason", default="")

    r = sub.add_parser("reply", help="폴드5 Chita + 데스크톱 배지에 한 줄 상태/답장 표시")
    r.add_argument("text")
    return p


def _try_post(payload: dict[str, object], host: str, port: int) -> tuple[bool, str]:
    try:
        return True, post_feedback(payload, host, port)
    except urllib.error.HTTPError as exc:
        return False, f"HTTP {exc.code}: {exc.read().decode('utf-8', errors='replace')}"
    except Exception as exc:
        return False, str(exc)


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    args = build_parser().parse_args()
    if args.type == "correction":
        payload = {"type": "correction", "wrong": args.wrong, "right": args.right}
    elif args.type == "term":
        payload = {"type": "term", "term": args.term}
    elif args.type == "example":
        payload = {
            "type": "example",
            "raw": args.raw,
            "action": args.action,
            "tag": args.tag,
            "text": args.text or args.raw,
            "reason": args.reason,
        }
    else:
        payload = {"type": "reply", "text": args.text}

    ok_central, res_central = _try_post(payload, args.host, args.port)
    if ok_central:
        print(f"[중앙 {args.host}:{args.port}] {res_central}", flush=True)
    else:
        print(f"[중앙 {args.host}:{args.port} 오류] {res_central}", file=sys.stderr, flush=True)

    ok_work = False
    if not args.no_mirror and args.work_host:
        ok_work, res_work = _try_post(payload, args.work_host, args.work_port)
        if ok_work:
            print(f"[원격PC {args.work_host}:{args.work_port}] {res_work}", flush=True)
        elif args.type == "reply" or not ok_central:
            print(f"[원격PC {args.work_host}:{args.work_port} 오류] {res_work}", file=sys.stderr, flush=True)

    if args.type == "reply":
        return 0 if (ok_central or ok_work) else 1
    return 0 if (ok_central or ok_work) else 1


if __name__ == "__main__":
    raise SystemExit(main())
