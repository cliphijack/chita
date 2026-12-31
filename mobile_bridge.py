"""Chita 모바일 브릿지 서버 (:8798, Tailscale 100.64.0.0/10 + localhost 전용).

갤럭시 폴드5 Chita Android 앱으로부터 음성(WAV/PCM16)을 수신해
ElevenLabs Scribe v2 전사 -> 로컬/Tailscale Ollama my-ai 교정/태깅 -> Orca 채팅 전송을 수행하고,
산타의 답장(/feedback)과 상태 이벤트를 /events로 스트리밍(long-poll)하며,
단일 경로 /chita.apk 및 설치 안내 페이지 / 를 제공한다.
"""

from __future__ import annotations

import argparse
from collections import deque
import ctypes
from dataclasses import dataclass, field
from datetime import datetime
from email.parser import BytesParser
from email.policy import default as email_policy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import ipaddress
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from typing import Callable
import urllib.error
import urllib.parse
import urllib.request
import uuid
import wave

import numpy as np

from smart_turn import SmartTurnDetector, env_flag

CHITA_DIR = Path(__file__).resolve().parent
DIST_APK_PATH = CHITA_DIR / "dist" / "chita.apk"
LOGS_DIR = CHITA_DIR / "logs"
PID_PATH = LOGS_DIR / "mobile_bridge.pid"
SHARED_DIR = CHITA_DIR / "shared"
GLOSSARY_PATH = SHARED_DIR / "glossary.json"
GLOSSARY_EXAMPLE_PATH = SHARED_DIR / "glossary.example.json"
EXAMPLES_PATH = SHARED_DIR / "router_examples.jsonl"
VOICE_PROFILE_PATH = SHARED_DIR / "voice_profile.json"


def load_dotenv_into_environ(paths: tuple[Path, ...] | list[Path]) -> None:
    """로컬 .env 파일을 읽어 아직 설정되지 않은 환경변수(os.environ)에 반영한다. 값은 절대 출력하지 않는다."""
    for path in paths:
        if not path or not path.is_file():
            continue
        try:
            for raw in path.read_text(encoding="utf-8-sig", errors="ignore").splitlines():
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                key = k.strip()
                val = v.strip().strip('"').strip("'")
                if key and val:
                    os.environ.setdefault(key, val)
        except OSError:
            continue


load_dotenv_into_environ((CHITA_DIR / ".env",))


def _resolve_optional_dir(env_name: str) -> Path | None:
    raw = os.environ.get(env_name, "").strip()
    return Path(raw) if raw else None


REF_JARVIS_DIR = _resolve_optional_dir("CHITA_REF_JARVIS_DIR")

CHITA_APP_VERSION_CODE = 9
CHITA_APP_VERSION_NAME = "1.8"
CHITA_APP_RELEASE_NOTES = (
    "smart-turn 미완성 발화 자동 병합 및 클라이언트별 자가분석 자동 보정(v1.8)"
)

DEFAULT_SMART_TURN_MERGE_HOLD_SEC = 7.0
SMART_TURN_HOLD_MIN_SEC = 3.5
SMART_TURN_HOLD_MAX_SEC = 14.0
SMART_TURN_HOLD_CLEAN_DECAY_TURNS = 15
SMART_TURN_HOLD_CLEAN_DECAY_STEP = 0.5

DEFAULT_AUTO_SILENCE_SEC = 2.4
AUTO_SILENCE_MIN_SEC = 1.5
AUTO_SILENCE_MAX_SEC = 3.5
AUTO_SILENCE_STEP_MIN_DELTA = 0.2
AUTO_SILENCE_CMD_COOLDOWN_SEC = 120.0
AUTO_SILENCE_CLEAN_DECAY_STEP = 0.2

MAX_CUTOFF_GAPS_WINDOW = 100
MAX_CUTOFF_SPLIT_GAP_SEC = 45.0
WEEKLY_CUTOFF_RETENTION_SEC = 7 * 86400
SMART_TURN_INCOMPLETE_PROB_THRESH = 0.45
SMART_TURN_HINT_PROB_THRESH = 0.72
SMART_TURN_INCOMPLETE_MAX_CHARS = 90
SMART_TURN_MAX_PENDING_CHUNKS = 2


def parse_hold_sec_env(raw: str | None = None, default: float = DEFAULT_SMART_TURN_MERGE_HOLD_SEC) -> float:
    val = (os.environ.get("SMART_TURN_MERGE_HOLD_SEC") if raw is None else raw) or ""
    if not str(val).strip():
        return default
    try:
        parsed = float(str(val).strip())
        return max(0.05, min(60.0, parsed))
    except ValueError:
        return default

ALLOWED_REMOTE_COMMANDS = frozenset({
    "pause",
    "resume",
    "center",
    "tts_mode",
    "tts_rate",
    "barge_in",
    "silence_sec",
    "mic_source",
    "font_size",
    "volume",
    "open_app",
    "speak",
    "notify",
    "check_update",
    "driving_mode",
})
def _build_env_search_paths() -> tuple[Path, ...]:
    paths: list[Path] = [CHITA_DIR / ".env"]
    extra = os.environ.get("CHITA_EXTRA_ENV_PATHS", "").strip()
    if extra:
        for raw_item in extra.split(os.pathsep):
            item = raw_item.strip()
            if item:
                paths.append(Path(item))
    if REF_JARVIS_DIR is not None:
        paths.append(REF_JARVIS_DIR / ".env")
    return tuple(paths)


ENV_SEARCH_PATHS = _build_env_search_paths()

DEFAULT_HOST = os.environ.get("CHITA_BIND_HOST", "0.0.0.0")
DEFAULT_PORT = int(os.environ.get("CHITA_BRIDGE_PORT", "8798") or "8798")
TAILSCALE_NET = ipaddress.ip_network("100.64.0.0/10")
LOOPBACK_V4 = ipaddress.ip_network("127.0.0.0/8")
LOOPBACK_V6 = ipaddress.ip_network("::1/128")

SAMPLE_RATE = 16000
MAX_AUDIO_BYTES = 20 * 1024 * 1024  # 20 MB cap
MAX_JSON_BYTES = 256 * 1024

DEFAULT_SCRIBE_URL = "https://api.elevenlabs.io/v1/speech-to-text"
DEFAULT_SCRIBE_MODEL = "scribe_v2"
DEFAULT_SCRIBE_TIMEOUT = 12.0
MAX_SCRIBE_KEYTERMS = 1000
MAX_SCRIBE_KEYTERM_LEN = 50
MAX_SCRIBE_KEYTERM_WORDS = 5
_SCRIBE_DISALLOWED_CHARS_RE = re.compile(r"[<>{}\[\]\\]")

FFMPEG_FILTER_CHAIN = "highpass=f=120,lowpass=f=7500,afftdn=nf=-25"
SERVER_DENOISE_MAX_MS = 500.0

DEFAULT_MYAI_URL = (
    os.environ.get("CHITA_MYAI_URL")
    or os.environ.get("MYAI_URL")
    or "http://127.0.0.1:11434/api/chat"
).strip()
DEFAULT_MYAI_MODEL = os.environ.get("CHITA_MYAI_MODEL", "my-ai:latest").strip()
DEFAULT_MYAI_TIMEOUT = float(os.environ.get("CHITA_MYAI_TIMEOUT", "8.0") or "8.0")

TARGET_SERVER = os.environ.get("CHITA_ORCA_SERVER", "local").strip()
TARGET_BOT = os.environ.get("CHITA_ORCA_BOT", "assistant").strip()

MAX_STORED_EXAMPLES = 50
INJECTED_EXAMPLES_LIMIT = 12
MAX_EVENTS_HISTORY = 200
WAKE_WORDS = ("산타야", "산타", "오르카", "치타야")
NO_WINDOW_FLAG = getattr(subprocess, "CREATE_NO_WINDOW", 0)

_DEFAULT_PUBLIC_TAGS = (
    "[업무]",
    "[개발]",
    "[재무]",
    "[마이크]",
    "[아이디어]",
    "[일반]",
)


def _load_allowed_tags() -> tuple[str, ...]:
    raw = os.environ.get("CHITA_ALLOWED_TAGS", "").strip()
    if not raw:
        return _DEFAULT_PUBLIC_TAGS
    tags: list[str] = []
    for part in raw.split(","):
        t = part.strip()
        if not t:
            continue
        if not t.startswith("["):
            t = f"[{t}]"
        if t not in tags:
            tags.append(t)
    return tuple(tags) if tags else _DEFAULT_PUBLIC_TAGS


ALLOWED_TAGS = _load_allowed_tags()

_DEFAULT_TAG_RULES = (
    "- [업무]: 프로젝트, 일정, 회의, 작업 지시, 문서 처리 관련\n"
    "- [개발]: 코드, 버그 수정, 테스트, 서버, 빌드, 배포 관련\n"
    "- [재무]: 계좌, 정산, 입출금, 세금, 수익/지출 관련\n"
    "- [마이크]: 치타, 자비스, 마이크, Scribe, 스피커 감지, 배지, 녹음 관련\n"
    "- [아이디어]: 새 기능 구상, 기획, 자동화 아이디어\n"
    "- [일반]: 그 외 일반 질문·지시·메모"
)


def _load_tag_rules_block() -> str:
    custom_path_raw = os.environ.get("CHITA_TAG_RULES_PATH", "").strip()
    if custom_path_raw:
        p = Path(custom_path_raw)
        if p.is_file():
            try:
                content = p.read_text(encoding="utf-8").strip()
                if content:
                    return content
            except OSError:
                pass
    return _DEFAULT_TAG_RULES


_TAG_ENUM_TEXT = "|".join(f'"{t}"' for t in ALLOWED_TAGS)

HALLUCINATION_PHRASES = {
    "시청해주셔서 감사합니다",
    "구독과 좋아요 부탁드립니다",
    "구독과 좋아요",
    "감사합니다",
    "수고하셨습니다",
    "다음 영상에서 만나요",
    "mbc 뉴스",
    "sbs 뉴스",
    "kbs 뉴스",
}

BASE_ROUTER_SYSTEM_PROMPT = (
    "너는 한국어 음성 비서 '치타(모바일 모드)'의 라우팅·교정·태깅·요약 게이트다.\n"
    "입력으로 [최근 맥락], [스피커 상태], [문장 길이], [방금 전사]가 주어진다.\n"
    "반드시 아래 JSON 형식 한 개만 출력하라:\n"
    '{"action": "SEND_SANTA" | "LOG_ONLY", "tag": ' + _TAG_ENUM_TEXT + ', '
    '"text": "교정/정리된 한국어 문장", "summary": "100자 이상일 때 핵심 1줄(짧으면 빈 문자열)", "reason": "한줄 이유"}\n\n'
    "판단 기준 (기본값은 SEND_SANTA):\n"
    "1. SEND_SANTA (기본): 호출어가 없더라도 오너의 생각, 아이디어, 혼잣말 메모, 질문, 피드백, 작업 지시, 할 일, 확인 요청 등 의미 있는 발화는 전부 SEND_SANTA로 보낸다.\n"
    "2. LOG_ONLY (아주 좁게만 적용): 다음 4가지에 명백히 해당할 때만 LOG_ONLY로 걸러낸다:\n"
    "   - 무음, 기침·웃음·추임새·감탄사('음', '어', '아', '하하')뿐인 소리\n"
    "   - 무슨 뜻인지 알 수 없는 의미 없는 단편 파편\n"
    "   - TV·유튜브·영화·드라마 등 영상 재생 대사\n"
    "   - 비서/작업과 무관한 뚜렷한 외부 전화 통화나 타인과의 잡담\n"
    "3. 스피커 유입 주의: [스피커 상태]에 spk_active=true가 표시된 경우, 기기에서 미디어가 재생 중이었으므로 명시적 호출이나 작업 지시가 아니라 영상 대사·배경음 같으면 LOG_ONLY로 분류하라.\n\n"
    "태그 분류 규칙:\n"
    + _load_tag_rules_block()
    + "\n\n긴 말 요약 및 정정/취소 규칙:\n"
    "- [문장 길이]가 100자 이상이면 핵심 내용을 30~50자 1줄로 'summary'에 요약하라(100자 미만이면 summary=\"\").\n"
    "- '아니 그게 아니라', '아까 말한 거', '그게 아니고', '정정' 등 수정 표현이 있으면 [최근 맥락] 직전 1~2줄과 합쳐 한 번에 깔끔히 정리해 'text'에 담고 SEND_SANTA로 보내라.\n"
    "- '방금 거 취소', '아까 거 취소', '취소해' 등 취소 표현이면 action=\"LOG_ONLY\", text=\"[취소] <취소 내용>\"으로 처리하라.\n\n"
    "교정 규칙 (엄격 준수 — 의역·단어 변경 금지):\n"
    "- 오직 [용어 사전]에 있는 명백한 오타·발음 혼동(예: '연속은'->'전송은', '취타'->'치타')만 해당 용어로 정확히 치환하라.\n"
    "- 나머지 모든 단어·조사·어미는 삭제·추가·동의어 치환·의역 없이 [방금 전사] 원문 어절 그대로 유지하라."
)

_FEEDBACK_LOCK = threading.Lock()
_LOG_LOCK = threading.Lock()


@dataclass
class RouteDecision:
    action: str
    text: str
    reason: str
    source: str
    tag: str = "[일반]"
    summary: str = ""


def _extra_allowed_nets() -> list[ipaddress.IPv4Network | ipaddress.IPv6Network]:
    raw = os.environ.get("CHITA_ALLOW_EXTRA_IPS", "").strip()
    if not raw:
        return []
    out: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
    for part in raw.split(","):
        tok = part.strip()
        if not tok:
            continue
        try:
            out.append(ipaddress.ip_network(tok, strict=False))
        except ValueError:
            continue
    return out


def is_allowed_ip(raw_ip: str) -> bool:
    """Tailscale 대역(100.64.0.0/10), localhost(127.0.0.0/8, ::1), 선택적 CHITA_ALLOW_EXTRA_IPS만 허용한다."""
    if not raw_ip:
        return False
    cleaned = raw_ip.split("%", 1)[0].strip()
    try:
        addr = ipaddress.ip_address(cleaned)
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    for net in _extra_allowed_nets():
        if addr.version == net.version and addr in net:
            return True
    if isinstance(addr, ipaddress.IPv4Address):
        return addr in TAILSCALE_NET or addr in LOOPBACK_V4
    return addr in LOOPBACK_V6


def load_env_secret(key_name: str) -> str:
    """환경변수 또는 지정된 로컬 .env 파일에서 키를 읽는다. 절대 출력/로깅하지 않는다."""
    env_val = os.environ.get(key_name, "").strip()
    if env_val:
        return env_val
    for path in ENV_SEARCH_PATHS:
        if not path.is_file():
            continue
        try:
            for raw in path.read_text(encoding="utf-8-sig", errors="ignore").splitlines():
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                if k.strip() == key_name:
                    val = v.strip().strip('"').strip("'")
                    if val:
                        return val
        except OSError:
            continue
    return ""


def find_orca() -> str:
    """pythonw 최소 PATH 환경에서도 orca CLI 실행 파일을 찾는다."""
    candidates = [
        os.environ.get("CHITA_ORCA_BIN", "").strip() or None,
        shutil.which("orca"),
        os.path.expandvars(r"%LOCALAPPDATA%\Programs\orca\resources\bin\orca.exe"),
    ]
    for c in candidates:
        if c and Path(c).is_file():
            return str(c)
    return "orca"


def find_ffmpeg() -> str | None:
    """pythonw 최소 PATH 환경에서도 ffmpeg 실행 파일을 찾는다."""
    found = shutil.which("ffmpeg")
    if found and Path(found).is_file():
        return found
    local_app = Path(os.path.expandvars(r"%LOCALAPPDATA%"))
    winget_root = local_app / "Microsoft" / "WinGet" / "Packages"
    if winget_root.is_dir():
        for exe in winget_root.glob("Gyan.FFmpeg*/*/bin/ffmpeg.exe"):
            if exe.is_file():
                return str(exe)
        for exe in winget_root.glob("Gyan.FFmpeg*/**/ffmpeg.exe"):
            if exe.is_file():
                return str(exe)
    return None


def denoise_audio_ffmpeg(
    audio: np.ndarray,
    *,
    ffmpeg_bin: str | None = None,
    filter_chain: str = FFMPEG_FILTER_CHAIN,
    max_ms: float = SERVER_DENOISE_MAX_MS,
) -> tuple[np.ndarray, float, bool]:
    """음성 대역(120Hz~7.5kHz) 필터 + afftdn 노이즈 감쇠. 실패·지연 초과 시 원본 폴백."""
    if audio.size == 0 or not ffmpeg_bin:
        return audio, 0.0, False
    t0 = time.perf_counter()
    try:
        wav_bytes = float32_to_wav_bytes(audio)
        proc = subprocess.run(
            [
                ffmpeg_bin,
                "-hide_banner",
                "-loglevel",
                "error",
                "-f",
                "wav",
                "-i",
                "pipe:0",
                "-af",
                filter_chain,
                "-ar",
                str(SAMPLE_RATE),
                "-ac",
                "1",
                "-f",
                "wav",
                "pipe:1",
            ],
            input=wav_bytes,
            capture_output=True,
            timeout=2.0,
            creationflags=NO_WINDOW_FLAG,
        )
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        if proc.returncode != 0 or not proc.stdout or elapsed_ms > max_ms:
            return audio, round(elapsed_ms, 2), False
        with wave.open(io.BytesIO(proc.stdout), "rb") as wf:
            frames = wf.readframes(wf.getnframes())
        if not frames:
            return audio, round(elapsed_ms, 2), False
        denoised = np.frombuffer(frames, dtype="<i2").astype(np.float32) / 32768.0
        if denoised.size == 0:
            return audio, round(elapsed_ms, 2), False
        return denoised, round(elapsed_ms, 2), True
    except Exception:
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        return audio, round(elapsed_ms, 2), False


def seed_chita_knowledge_files() -> None:
    """단일 원본(shared/) 디렉터리를 준비하고 초기 시드를 보장한다."""
    SHARED_DIR.mkdir(parents=True, exist_ok=True)
    if not GLOSSARY_PATH.is_file():
        src = (REF_JARVIS_DIR / "glossary.json") if REF_JARVIS_DIR is not None else GLOSSARY_EXAMPLE_PATH
        if not src.is_file():
            src = GLOSSARY_EXAMPLE_PATH
        if src.is_file():
            try:
                GLOSSARY_PATH.write_text(src.read_text(encoding="utf-8"), encoding="utf-8")
            except OSError:
                pass
    if not EXAMPLES_PATH.is_file():
        ref_examples = (REF_JARVIS_DIR / "router_examples.jsonl") if REF_JARVIS_DIR is not None else None
        if ref_examples is not None and ref_examples.is_file():
            try:
                EXAMPLES_PATH.write_text(ref_examples.read_text(encoding="utf-8"), encoding="utf-8")
            except OSError:
                pass
        else:
            try:
                EXAMPLES_PATH.write_text("", encoding="utf-8")
            except OSError:
                pass


def normalize_tag(tag: str) -> str:
    t = str(tag or "").strip()
    if not t:
        return "[일반]"
    if not t.startswith("["):
        t = f"[{t}]"
    upper_map = {a.upper(): a for a in ALLOWED_TAGS}
    return upper_map.get(t.upper(), "[일반]")


def load_glossary(glossary_path: Path | None = None) -> tuple[list[str], dict[str, str]]:
    path = glossary_path or GLOSSARY_PATH
    if not path.is_file() and REF_JARVIS_DIR is not None:
        path = REF_JARVIS_DIR / "glossary.json"
    if not path.is_file():
        path = GLOSSARY_EXAMPLE_PATH
    if not path.is_file():
        return [], {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        terms = [str(t).strip() for t in (data.get("terms") or []) if str(t).strip()]
        raw_pairs = data.get("replacements") or data.get("typo_pairs") or {}
        pairs = {
            str(k).strip(): str(v).strip()
            for k, v in raw_pairs.items()
            if str(k).strip() and str(v).strip()
        }
        return terms, pairs
    except Exception:
        return [], {}


def apply_glossary_replacements(
    text: str,
    glossary_path: Path | None = None,
    pairs: dict[str, str] | None = None,
) -> str:
    if not text:
        return text
    if pairs is None:
        _, pairs = load_glossary(glossary_path)
    clean_pairs = {
        str(k).strip(): str(v).strip()
        for k, v in pairs.items()
        if str(k).strip() and str(v).strip()
    }
    if not clean_pairs:
        return text
    ordered_keys = sorted(clean_pairs.keys(), key=len, reverse=True)
    pattern = re.compile("|".join(re.escape(k) for k in ordered_keys))
    return pattern.sub(lambda m: clean_pairs[m.group(0)], text)


def load_recent_examples(
    examples_path: Path | None = None,
    limit: int = INJECTED_EXAMPLES_LIMIT,
) -> list[dict[str, str]]:
    path = examples_path or EXAMPLES_PATH
    if not path.is_file() and REF_JARVIS_DIR is not None:
        path = REF_JARVIS_DIR / "router_examples.jsonl"
    if not path.is_file():
        return []
    items: list[dict[str, str]] = []
    try:
        for raw in path.read_text(encoding="utf-8", errors="ignore").splitlines():
            s = raw.strip()
            if not s:
                continue
            try:
                obj = json.loads(s)
            except Exception:
                continue
            if obj.get("raw") and obj.get("action") in ("SEND_SANTA", "LOG_ONLY"):
                items.append(obj)
        return items[-limit:]
    except Exception:
        return []


def build_router_system_prompt(
    glossary_path: Path | None = None,
    examples_path: Path | None = None,
) -> str:
    terms, pairs = load_glossary(glossary_path)
    examples = load_recent_examples(examples_path)
    sections = [BASE_ROUTER_SYSTEM_PROMPT]
    if terms or pairs:
        sections.append("\n[용어 사전]")
        if terms:
            sections.append("고유명사: " + ", ".join(terms))
        if pairs:
            pair_txt = ", ".join(f"{k}->{v}" for k, v in pairs.items())
            sections.append("자주 틀리는 오타 쌍: " + pair_txt)
    if examples:
        sections.append("\n[산타 피드백 학습 예시 (최근 판단/교정 기준)]")
        for ex in examples:
            tag = normalize_tag(str(ex.get("tag") or ""))
            out_json = json.dumps(
                {
                    "action": ex["action"],
                    "tag": tag,
                    "text": str(ex.get("text") or ex["raw"]),
                    "summary": "",
                    "reason": str(ex.get("reason") or "피드백 예시"),
                },
                ensure_ascii=False,
            )
            sections.append(f"- 입력: {ex['raw']!r} -> 출력: {out_json}")
    return "\n".join(sections)


def apply_feedback_item(
    data: dict[str, object],
    *,
    glossary_path: Path | None = None,
    examples_path: Path | None = None,
) -> tuple[bool, str]:
    g_path = glossary_path or GLOSSARY_PATH
    e_path = examples_path or EXAMPLES_PATH
    fb_type = str(data.get("type") or "").strip().lower()

    with _FEEDBACK_LOCK:
        if fb_type == "correction":
            wrong = str(data.get("wrong") or "").strip()
            right = str(data.get("right") or "").strip()
            if not wrong or not right:
                raise ValueError("wrong과 right가 필요합니다.")
            terms, pairs = load_glossary(g_path)
            if pairs.get(wrong) == right:
                return False, f"이미 등록됨: {wrong}->{right}"
            pairs[wrong] = right
            if right not in terms:
                terms.append(right)
            g_path.write_text(
                json.dumps({"terms": terms, "replacements": pairs}, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            return True, f"교정 추가: {wrong}->{right}"

        if fb_type == "term":
            term = str(data.get("term") or "").strip()
            if not term:
                raise ValueError("term이 필요합니다.")
            terms, pairs = load_glossary(g_path)
            if term in terms:
                return False, f"이미 등록된 용어: {term}"
            terms.append(term)
            g_path.write_text(
                json.dumps({"terms": terms, "replacements": pairs}, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            return True, f"용어 추가: {term}"

        if fb_type == "example":
            raw_in = str(data.get("raw") or "").strip()
            action = str(data.get("action") or "").strip().upper()
            if not raw_in or action not in ("SEND_SANTA", "LOG_ONLY"):
                raise ValueError("raw와 유효한 action(SEND_SANTA|LOG_ONLY)이 필요합니다.")
            entry = {
                "raw": raw_in,
                "action": action,
                "tag": normalize_tag(str(data.get("tag") or "")),
                "text": str(data.get("text") or raw_in).strip(),
                "reason": str(data.get("reason") or "피드백 예시").strip(),
            }
            existing = load_recent_examples(e_path, limit=MAX_STORED_EXAMPLES)
            if existing and existing[-1] == entry:
                return False, f"중복 예시 생략: {raw_in}"
            existing.append(entry)
            kept = existing[-MAX_STORED_EXAMPLES:]
            e_path.write_text(
                "\n".join(json.dumps(it, ensure_ascii=False) for it in kept) + "\n",
                encoding="utf-8",
            )
            return True, f"예시 추가({action} {entry['tag']}): {entry['text']}"

        raise ValueError(f"지원하지 않는 feedback type: {fb_type!r}")


def clean_transcript(text: str) -> str:
    cleaned = re.sub(r"\s+", " ", text).strip()
    if not cleaned:
        return ""
    alnum = re.sub(r"[\W_]+", "", cleaned, flags=re.UNICODE)
    if len(alnum) < 2:
        return ""
    norm = re.sub(r"[.!?,~\s]+", "", cleaned).lower()
    for phrase in HALLUCINATION_PHRASES:
        if norm == phrase.replace(" ", "").lower():
            return ""
    return cleaned


def audio_has_energy(audio: np.ndarray) -> bool:
    if audio.size < int(SAMPLE_RATE * 0.25):
        return False
    rms = float(np.sqrt(np.mean(audio * audio)))
    peak = float(np.max(np.abs(audio)))
    return rms >= 0.0025 and peak >= 0.010


def float32_to_wav_bytes(audio: np.ndarray) -> bytes:
    pcm16 = (np.clip(audio, -1.0, 1.0) * 32767.0).astype("<i2")
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(SAMPLE_RATE)
        wf.writeframes(pcm16.tobytes())
    return buf.getvalue()


def decode_incoming_audio(raw_bytes: bytes, content_type: str = "", fmt: str = "") -> np.ndarray:
    """수신된 WAV 또는 raw PCM16 바이트를 16kHz mono float32 numpy 배열로 변환한다."""
    if not raw_bytes:
        return np.zeros(0, dtype=np.float32)

    is_wav = raw_bytes[:4] == b"RIFF" and raw_bytes[8:12] == b"WAVE"
    if is_wav:
        with wave.open(io.BytesIO(raw_bytes), "rb") as wf:
            nchannels = wf.getnchannels()
            sampwidth = wf.getsampwidth()
            framerate = wf.getframerate()
            frames = wf.readframes(wf.getnframes())
        if sampwidth == 2:
            arr = np.frombuffer(frames, dtype="<i2").astype(np.float32) / 32768.0
        elif sampwidth == 1:
            arr = (np.frombuffer(frames, dtype=np.uint8).astype(np.float32) - 128.0) / 128.0
        elif sampwidth == 4:
            arr = np.frombuffer(frames, dtype="<i4").astype(np.float32) / 2147483648.0
        else:
            raise ValueError(f"지원하지 않는 WAV 비트 폭: {sampwidth * 8}bit")

        if nchannels > 1:
            arr = arr.reshape(-1, nchannels).mean(axis=1)
        if framerate != SAMPLE_RATE and arr.size > 0:
            duration = arr.size / float(framerate)
            target_len = max(1, int(round(duration * SAMPLE_RATE)))
            arr = np.interp(
                np.linspace(0.0, arr.size - 1, target_len),
                np.arange(arr.size, dtype=np.float64),
                arr,
            ).astype(np.float32)
        return arr

    # Raw PCM16 mono 16kHz
    if fmt.lower() in ("pcm", "pcm16", "") or "octet-stream" in content_type or "audio/pcm" in content_type:
        even_len = len(raw_bytes) - (len(raw_bytes) % 2)
        if even_len <= 0:
            return np.zeros(0, dtype=np.float32)
        return np.frombuffer(raw_bytes[:even_len], dtype="<i2").astype(np.float32) / 32768.0

    raise ValueError("지원하지 않는 오디오 형식입니다 (WAV 또는 PCM16 필요).")


def parse_multipart_audio(raw_body: bytes, content_type: str) -> tuple[bytes, dict[str, str]]:
    """multipart/form-data 본문에서 오디오 파일과 보조 필드를 추출한다."""
    header_bytes = f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode("utf-8")
    msg = BytesParser(policy=email_policy).parsebytes(header_bytes + raw_body)
    audio_bytes = b""
    fields: dict[str, str] = {}
    if msg.is_multipart():
        for part in msg.iter_parts():
            name = part.get_param("name", header="content-disposition") or ""
            payload = part.get_payload(decode=True) or b""
            if name in ("file", "audio") or part.get_filename():
                if payload:
                    audio_bytes = payload
            elif name:
                fields[name] = payload.decode("utf-8", errors="replace").strip()
    return audio_bytes, fields


def prepare_scribe_keyterms(
    terms: list[str] | None = None,
    *,
    enabled: bool | None = None,
    max_terms: int = MAX_SCRIBE_KEYTERMS,
    glossary_path: Path | None = None,
) -> list[str]:
    """ElevenLabs Scribe v2 keyterms 규격(중복·공백·금지문자 제거, 최대 1000개/50자/5단어)으로 정제한다."""
    is_enabled = env_flag("ENABLE_SCRIBE_KEYTERMS", True) if enabled is None else enabled
    if not is_enabled:
        return []
    if terms is None:
        terms, _ = load_glossary(glossary_path)
    cap = max(0, min(int(max_terms), MAX_SCRIBE_KEYTERMS))
    if cap == 0:
        return []

    seen: set[str] = set()
    cleaned: list[str] = []
    for raw in terms:
        item = _SCRIBE_DISALLOWED_CHARS_RE.sub("", str(raw or ""))
        item = re.sub(r"\s+", " ", item).strip()
        if not item:
            continue
        if len(item) > MAX_SCRIBE_KEYTERM_LEN or len(item.split()) > MAX_SCRIBE_KEYTERM_WORDS:
            continue
        if item in seen:
            continue
        seen.add(item)
        cleaned.append(item)
        if len(cleaned) >= cap:
            break
    return cleaned


def build_scribe_multipart_body(
    wav_bytes: bytes,
    *,
    model_id: str,
    language: str,
    keyterms: list[str] | None = None,
    boundary: str | None = None,
) -> tuple[bytes, str]:
    """Scribe v2 multipart/form-data 본문을 생성한다(keyterms는 반복 필드로 직렬화)."""
    bnd = boundary or f"----ChitaBridgeBoundary{uuid.uuid4().hex}"
    parts: list[bytes] = []

    def add_field(name: str, value: str) -> None:
        parts.append(
            f"--{bnd}\r\n"
            f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
            f"{value}\r\n".encode("utf-8")
        )

    add_field("model_id", model_id)
    add_field("language_code", language)
    add_field("tag_audio_events", "false")
    for term in (keyterms or []):
        add_field("keyterms", term)

    parts.append(
        f"--{bnd}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="speech.wav"\r\n'
        f"Content-Type: audio/wav\r\n\r\n".encode("utf-8")
        + wav_bytes
        + f"\r\n--{bnd}--\r\n".encode("utf-8")
    )
    return b"".join(parts), bnd


def transcribe_elevenlabs(
    audio: np.ndarray,
    *,
    api_key: str,
    model_id: str = DEFAULT_SCRIBE_MODEL,
    language: str = "ko",
    timeout: float = DEFAULT_SCRIBE_TIMEOUT,
    keyterms: list[str] | None = None,
    urlopen_fn: Callable[..., object] = urllib.request.urlopen,
) -> str:
    if not api_key:
        raise RuntimeError("ELEVENLABS_API_KEY 없음")
    if not audio_has_energy(audio):
        return ""

    wav_bytes = float32_to_wav_bytes(audio)
    active_keyterms = prepare_scribe_keyterms() if keyterms is None else prepare_scribe_keyterms(keyterms, enabled=True)

    def _send(use_terms: list[str]) -> str:
        body, boundary = build_scribe_multipart_body(
            wav_bytes,
            model_id=model_id,
            language=language,
            keyterms=use_terms,
        )
        req = urllib.request.Request(
            DEFAULT_SCRIBE_URL,
            data=body,
            method="POST",
            headers={
                "xi-api-key": api_key,
                "Content-Type": f"multipart/form-data; boundary={boundary}",
                "Accept": "application/json",
            },
        )
        with urlopen_fn(req, timeout=timeout) as resp:
            return resp.read().decode("utf-8", errors="replace")

    try:
        raw = _send(active_keyterms)
    except urllib.error.HTTPError as exc:
        if 400 <= exc.code < 500 and active_keyterms:
            try:
                raw = _send([])
            except urllib.error.HTTPError as exc2:
                raise RuntimeError(f"Scribe HTTP {exc2.code}") from None
            except urllib.error.URLError as exc2:
                raise RuntimeError(f"Scribe 네트워크 오류({exc2.reason})") from None
        else:
            raise RuntimeError(f"Scribe HTTP {exc.code}") from None
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Scribe 네트워크 오류({exc.reason})") from None

    data = json.loads(raw)
    return clean_transcript(str(data.get("text") or ""))


def has_wake_word(text: str) -> bool:
    compact = re.sub(r"\s+", "", text)
    return any(word in compact for word in WAKE_WORDS)


def check_myai_health(myai_chat_url: str, timeout: float = 2.5) -> tuple[bool, str]:
    tags_url = myai_chat_url.rsplit("/api/", 1)[0] + "/api/tags"
    try:
        with urllib.request.urlopen(tags_url, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
        names = [m.get("name", "") for m in (data.get("models") or [])]
        return any("my-ai" in n for n in names), ", ".join(names) or "(none)"
    except Exception as exc:
        return False, str(exc)


def route_with_myai(
    raw_text: str,
    recent_lines: list[str],
    *,
    spk_active: bool = False,
    myai_url: str = DEFAULT_MYAI_URL,
    myai_model: str = DEFAULT_MYAI_MODEL,
    timeout: float = DEFAULT_MYAI_TIMEOUT,
) -> RouteDecision:
    ctx_block = "\n".join(recent_lines[-3:]) if recent_lines else "(없음)"
    spk_line = (
        "spk_active=true (기기 미디어 출력이 활성 상태 — 산타/오르카 호출이나 명확한 지시가 아니라 영상 대사 같으면 LOG_ONLY)"
        if spk_active
        else "spk_active=false (스피커 조용함)"
    )
    sys_prompt = build_router_system_prompt()
    user_prompt = (
        f"[최근 맥락]\n{ctx_block}\n\n"
        f"[스피커 상태]\n{spk_line}\n\n"
        f"[문장 길이]\n{len(raw_text)}자\n\n"
        f"[방금 전사]\n{raw_text}"
    )
    payload = {
        "model": myai_model,
        "stream": False,
        "think": False,
        "format": "json",
        "keep_alive": -1,
        "options": {"temperature": 0.0, "num_predict": 320},
        "messages": [
            {"role": "system", "content": sys_prompt},
            {"role": "user", "content": user_prompt},
        ],
    }
    req = urllib.request.Request(
        myai_url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            outer = json.loads(resp.read().decode("utf-8", errors="replace"))
        content = ((outer.get("message") or {}).get("content") or "").strip()
        parsed = json.loads(content)
        action = str(parsed.get("action") or "").strip().upper()
        if action not in ("SEND_SANTA", "LOG_ONLY"):
            raise ValueError(f"알 수 없는 action: {action!r}")
        tag = normalize_tag(str(parsed.get("tag") or ""))
        raw_corrected = str(parsed.get("text") or "").strip() or raw_text
        corrected = apply_glossary_replacements(raw_corrected)
        summary = str(parsed.get("summary") or "").strip()
        if len(raw_text) < 95 and len(corrected) < 95:
            summary = ""
        elif summary:
            summary = apply_glossary_replacements(summary)
        reason = str(parsed.get("reason") or "").strip() or "my-ai 판단"
        return RouteDecision(
            action=action,
            text=corrected,
            reason=reason,
            source="my-ai",
            tag=tag,
            summary=summary,
        )
    except Exception:
        fixed_raw = apply_glossary_replacements(raw_text)
        cleaned = clean_transcript(fixed_raw)
        if not cleaned or (spk_active and not has_wake_word(fixed_raw)):
            return RouteDecision(
                action="LOG_ONLY",
                text=fixed_raw,
                reason="에코/잡음 필터 폴백" if cleaned else "빈 결과 폴백",
                source="passthrough-fallback",
                tag="[일반]",
                summary="",
            )
        return RouteDecision(
            action="SEND_SANTA",
            text=cleaned,
            reason="라우터 실패 무손실 패스스루",
            source="passthrough-fallback",
            tag="[일반]",
            summary="",
        )


def normalize_voice_client(raw_client: str) -> str:
    cleaned = str(raw_client or "").strip().lower()
    if cleaned in ("jarvis", "자비스"):
        return "jarvis"
    return "chita"


def format_santa_message(now_dt: datetime, decision: RouteDecision, *, client: str = "chita") -> str:
    label = "자비스" if normalize_voice_client(client) == "jarvis" else "치타"
    prefix = f"[{label} {now_dt:%H:%M}]{decision.tag}"
    if decision.summary:
        return f"{prefix} 핵심: {decision.summary}\n원문: {decision.text}"
    return f"{prefix} {decision.text}"


def append_daily_log(logs_dir: Path, now_dt: datetime, text: str) -> None:
    try:
        with _LOG_LOCK:
            logs_dir.mkdir(parents=True, exist_ok=True)
            log_path = logs_dir / f"{now_dt:%Y-%m-%d}.txt"
            with log_path.open("a", encoding="utf-8") as fh:
                fh.write(f"[{now_dt:%H:%M:%S}] {text}\n")
    except OSError:
        pass


class SantaSender:
    """orca bot chats + orca agent send로 로컬 Orca bot Home 채팅에 전송한다."""

    def __init__(
        self,
        orca_bin: str,
        server: str = TARGET_SERVER,
        bot_name: str = TARGET_BOT,
        *,
        logs_dir: Path = LOGS_DIR,
        retry_delays: tuple[float, ...] = (0.5, 1.5, 3.0),
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self.orca_bin = orca_bin
        self.server = server
        self.bot_name = bot_name
        self.logs_dir = logs_dir
        self.retry_delays = tuple(retry_delays)
        self.sleep_fn = sleep_fn
        self._chat_id: str | None = None
        self._lock = threading.Lock()

    def _record_failed_delivery(self, text: str, attempts: int, error: str) -> Path | None:
        path = self.logs_dir / "failed_deliveries.jsonl"
        record = {
            "ts": datetime.now().isoformat(timespec="seconds"),
            "server": self.server,
            "bot": self.bot_name,
            "attempts": attempts,
            "error": error,
            "payload": text,
        }
        try:
            self.logs_dir.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")
            return path
        except OSError:
            return None

    def resolve_chat_id(self, force_refresh: bool = False) -> str:
        if self._chat_id and not force_refresh:
            return self._chat_id

        cmd = [
            self.orca_bin,
            "bot",
            "chats",
            "--environment",
            self.server,
            "--bot",
            self.bot_name,
            "--json",
        ]
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
            creationflags=NO_WINDOW_FLAG,
        )
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or "").strip()
            raise RuntimeError(f"bot chats 조회 실패: {err}")

        data = json.loads(proc.stdout)
        chats = (data.get("result") or {}).get("chats") or []
        open_chats = [c for c in chats if not c.get("closed")]
        chosen = next((c for c in open_chats if c.get("home")), None)
        if chosen is None and open_chats:
            chosen = open_chats[0]
        if chosen is None:
            raise RuntimeError(f"{self.server}의 bot:{self.bot_name} 활성 채팅을 찾지 못했습니다.")

        self._chat_id = f"orca_session_id:{chosen['id']}"
        return self._chat_id

    def send(self, text: str, *, dry_run: bool = False) -> tuple[bool, str]:
        with self._lock:
            if dry_run:
                chat_id = self._chat_id or f"orca_session_id:{self.bot_name}"
                if self._chat_id is None:
                    try:
                        chat_id = self.resolve_chat_id()
                    except Exception:
                        pass
                return True, f"[DRY-RUN] target={chat_id}"

            max_attempts = 1 + len(self.retry_delays)
            last_err = ""
            force_refresh = False

            for attempt in range(1, max_attempts + 1):
                try:
                    chat_id = self.resolve_chat_id(force_refresh=force_refresh)
                    force_refresh = False
                    cmd = [
                        self.orca_bin,
                        "agent",
                        "send",
                        "--environment",
                        self.server,
                        chat_id,
                        text,
                        "--json",
                    ]
                    proc = subprocess.run(
                        cmd,
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        timeout=30,
                        creationflags=NO_WINDOW_FLAG,
                    )
                    raw_out = (proc.stdout or proc.stderr or "").strip()
                    if proc.returncode == 0:
                        return True, raw_out
                    last_err = raw_out or f"returncode={proc.returncode}"
                    if "agent_unknown" in raw_out or "closed" in raw_out:
                        force_refresh = True
                except Exception as exc:
                    last_err = str(exc)

                if attempt < max_attempts:
                    delay = self.retry_delays[attempt - 1]
                    if delay > 0:
                        self.sleep_fn(delay)

            saved_path = self._record_failed_delivery(text, max_attempts, last_err)
            suffix = f" | 백업: {saved_path}" if saved_path else ""
            return False, f"재시도 {max_attempts}회 모두 실패({last_err}){suffix}"


class EventHub:
    """APK /events 롱폴링용 스레드 안전 이벤트 큐."""

    def __init__(self, maxlen: int = MAX_EVENTS_HISTORY) -> None:
        self._cond = threading.Condition()
        self._seq = 0
        self._events: deque[dict[str, object]] = deque(maxlen=maxlen)
        self._state = "idle"
        self._recent_lines: deque[str] = deque(maxlen=12)

    @property
    def last_id(self) -> int:
        with self._cond:
            return self._seq

    @property
    def current_state(self) -> str:
        with self._cond:
            return self._state

    def recent_context(self) -> list[str]:
        with self._cond:
            return list(self._recent_lines)

    def add_context_line(self, line: str) -> None:
        with self._cond:
            if line:
                self._recent_lines.append(line)

    def push(
        self,
        *,
        ev_type: str,
        state: str | None = None,
        text: str = "",
        tag: str = "",
        ttl_ms: int = 7000,
        cmd: str = "",
        args: dict[str, object] | None = None,
    ) -> int:
        with self._cond:
            self._seq += 1
            if state is not None:
                self._state = state
            item: dict[str, object] = {
                "id": self._seq,
                "ts": datetime.now().isoformat(timespec="seconds"),
                "ts_epoch_ms": int(time.time() * 1000),
                "type": ev_type,
                "state": self._state,
                "text": text,
                "tag": tag,
                "ttl_ms": ttl_ms,
            }
            if ev_type == "command":
                item["cmd"] = cmd
                item["args"] = args or {}
            self._events.append(item)
            self._cond.notify_all()
            return self._seq

    def wait_since(self, since_id: int, wait_sec: float = 1.0) -> tuple[int, str, list[dict[str, object]]]:
        wait_clamped = max(0.0, min(wait_sec, 5.0))
        deadline = time.monotonic() + wait_clamped
        with self._cond:
            while True:
                items = [ev for ev in self._events if int(ev["id"]) > since_id]
                if items or wait_clamped <= 0.0:
                    return self._seq, self._state, items
                remaining = deadline - time.monotonic()
                if remaining <= 0.0:
                    return self._seq, self._state, []
                self._cond.wait(timeout=remaining)


def render_install_page(apk_path: Path) -> str:
    exists = apk_path.is_file()
    if exists:
        st = apk_path.stat()
        size_mb = st.st_size / (1024.0 * 1024.0)
        mtime = datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M:%S")
        meta = (
            f"버전 v{CHITA_APP_VERSION_NAME} (code {CHITA_APP_VERSION_CODE}) · "
            f"{size_mb:.2f} MB ({st.st_size:,} bytes) · 빌드 {mtime}"
        )
        btn_html = f'<a class="btn" href="/chita.apk">Chita v{CHITA_APP_VERSION_NAME} APK 다운로드 및 설치</a>'
    else:
        meta = "APK가 아직 빌드되지 않았습니다 (dist/chita.apk 없음)"
        btn_html = '<span class="btn disabled">APK 준비 중...</span>'

    return f"""<!doctype html>
<html lang="ko">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Chita 모바일 설치 (폴드5)</title>
<style>
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0; padding: 24px 18px 40px;
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
    background: radial-gradient(circle at 30% 20%, #152232 0%, #0b1019 65%, #070a10 100%);
    color: #f1f5f9; min-height: 100vh;
    display: flex; align-items: center; justify-content: center;
  }}
  .card {{
    width: 100%; max-width: 440px;
    background: rgba(15, 23, 42, 0.88);
    border: 1px solid rgba(110, 231, 183, 0.25);
    border-radius: 22px; padding: 26px 22px;
    box-shadow: 0 24px 48px rgba(0, 0, 0, 0.55);
  }}
  .badge {{
    display: inline-block; padding: 4px 10px; border-radius: 999px;
    background: rgba(110, 231, 183, 0.16); color: #6ee7b7;
    font-size: 12px; font-weight: 700; margin-bottom: 10px;
  }}
  h1 {{ margin: 0 0 8px; font-size: 24px; letter-spacing: -0.3px; }}
  .sub {{ margin: 0 0 18px; color: #94a3b8; font-size: 14px; line-height: 1.5; }}
  .meta {{
    background: rgba(30, 41, 59, 0.7); border-radius: 12px;
    padding: 10px 12px; font-size: 12px; color: #cbd5e1; margin-bottom: 18px;
  }}
  .btn {{
    display: block; width: 100%; text-align: center; text-decoration: none;
    background: linear-gradient(135deg, #6ee7b7, #10b981);
    color: #052e22; font-size: 17px; font-weight: 800;
    padding: 16px 18px; border-radius: 14px;
    box-shadow: 0 10px 24px rgba(16, 185, 129, 0.35);
  }}
  .btn.disabled {{ background: #334155; color: #94a3b8; box-shadow: none; }}
  .steps {{ margin: 22px 0 0; padding-left: 18px; color: #cbd5e1; font-size: 13px; line-height: 1.65; }}
  .steps li {{ margin-bottom: 6px; }}
  code {{ background: rgba(15, 23, 42, 0.9); padding: 2px 6px; border-radius: 6px; color: #6ee7b7; }}
</style>
</head>
<body>
  <main class="card">
    <span class="badge">Tailscale 보안 전용 · API 키 내장 없음</span>
    <h1>Chita (치타 속기사)</h1>
    <p class="sub">Android 화면 위에 투명 배경 치타 오버레이를 띄우고, 말한 내용을 PC 브릿지(Scribe v2 → Ollama my-ai → Orca)로 바로 전달합니다.</p>
    <div class="meta">{meta}</div>
    {btn_html}
    <ol class="steps">
      <li>위 버튼을 눌러 <code>chita.apk</code>를 다운로드·열기(출처를 알 수 없는 앱 허용).</li>
      <li>앱 실행 후 <b>마이크 권한</b>, <b>알림 권한</b>, <b>다른 앱 위에 표시</b> 3가지를 허용.</li>
      <li><b>치타 시작</b> 버튼을 누르면 다른 앱 위에도 치타가 떠서 즉시 듣고 전송합니다.</li>
    </ol>
  </main>
</body>
</html>"""


_COMPLETE_ENDING_CHARS = ("요", "다", "까", "냐", "지", "줘", "해", "어", "야", "네", "음", "죠")
_COMPLETE_EXACT_WORDS = frozenset({
    "맞아", "맞냐", "있어", "없어", "했어", "해요", "돼요", "아니야", "아닌가",
    "인가", "건가", "맞지", "그래", "응", "네", "어", "야", "좋아", "알았어",
    "알겠어", "고마워", "미안해", "확인했어", "보내줘", "들어가셨네요", "괜찮아",
    "습니다", "입니다", "했어요", "같아", "같애", "몰라", "싫어", "하자", "가자",
    "보자", "줄게", "할게", "볼게", "갈게", "왔어", "갔어", "봤어", "됐어",
})
_DANGLING_EXACT_WORDS = frozenset({
    "아니", "근데", "그런데", "그리고", "그래서", "그러면", "그럼",
    "그냥", "그", "저", "이", "뭐", "혹시", "만약", "일단", "사실",
})
_DANGLING_LONG_SUFFIXES = (
    "에서는", "으로는", "에게는", "한테는", "까지는", "부터는",
    "이라서", "하는데", "되는데", "있는데", "없는데",
    "하니까", "되니까", "있으니까", "없으니까",
    "들이", "에서", "으로", "에게", "한테", "까지", "부터",
    "처럼", "보다", "는데", "은데", "던데", "지만", "면서",
    "거든", "니까", "다면", "라면", "려면", "으면",
    "하고", "되고", "있고", "없고", "있는", "없는", "하는", "되는",
    "같은", "싶은", "라는", "이라는",
)
_DANGLING_SINGLE_PARTICLES = ("는", "은", "을", "를", "이", "가", "고", "면")
_SAFE_NON_DANGLING_WORDS = frozenset({
    "여기", "거기", "저기", "어디", "누구", "누가", "뭐가", "어디가",
    "그거", "이거", "저거", "하나", "오늘", "내일", "어제", "지금",
    "방금", "아까", "진짜", "정말", "완전", "바로", "빨리", "천천히",
    "같이", "혼자", "다시", "이미", "아직", "많이", "조금", "엄청",
    "너무", "매우", "고양이", "강아지", "토요일", "일요일", "월요일",
    "화요일", "수요일", "목요일", "금요일", "어머니", "아버지", "할머니",
    "할아버지", "오빠", "언니", "누나", "형아", "동생",
})


def has_incomplete_korean_ending(text: str) -> bool:
    """한국어 발화 끝이 조사·관형형·접속어미 등으로 끊긴 미완성 조각인지 결정론적으로 판별한다."""
    s = re.sub(r"\s+", " ", str(text or "")).strip()
    if not s:
        return False
    if s.endswith(("?", "!", ".")):
        return False
    s_clean = s.rstrip(",~·…").strip()
    if not s_clean or s_clean.endswith(("?", "!", ".")):
        return False

    last_word = s_clean.split(" ")[-1].strip(",~·…\"'()[]{}")
    if not last_word:
        return False
    if last_word in _DANGLING_EXACT_WORDS:
        return True
    if last_word in _COMPLETE_EXACT_WORDS or last_word in _SAFE_NON_DANGLING_WORDS:
        return False
    if last_word.endswith(("습니다", "입니다", "했어요", "였어요", "았어요", "었어요", "겠어요", "할게요", "볼게요")):
        return False
    if last_word.endswith(_COMPLETE_ENDING_CHARS):
        return False
    if len(last_word) >= 2 and last_word.endswith(_DANGLING_LONG_SUFFIXES):
        return True
    if len(last_word) >= 2 and last_word.endswith(_DANGLING_SINGLE_PARTICLES):
        return True
    return False


_CONTINUATION_LEAD_TOKENS = (
    "있는",
    "이래",
    "이래서",
    "그래",
    "그래서",
    "그러니까",
    "그런데",
    "근데",
    "그리고",
    "그거",
    "그게",
    "저거",
    "저게",
    "이거",
    "이게",
    "아니",
    "아니면",
    "또는",
    "혹은",
    "대신",
    "말고",
    "거기",
    "거기에",
    "그때",
    "아무튼",
    "어쨌든",
    "게다가",
    "심지어",
    "오히려",
    "특히",
    "결국",
    "그렇게",
    "이렇게",
    "저렇게",
    "있잖아",
    "있잖아요",
    "거야",
    "거든",
    "거든요",
    "잖아",
    "잖아요",
    "더라",
    "더라고",
    "인데요",
    "인데",
    "이고",
    "이라",
    "이라서",
    "이거든",
    "이라고",
    "하고",
    "해서",
    "하면",
    "하면서",
    "때문에",
    "위한",
    "관련해서",
    "대해서",
    "부터",
    "까지",
    "에서",
    "으로",
    "이랑",
    "보다",
    "처럼",
    "같이",
    "하는",
    "되는",
    "같은",
)


def looks_like_continuation(prev_text: str, new_text: str) -> bool:
    """직전 발화와 새 발화가 문장 중간 끊김으로 이어지는지 휴리스틱으로 판별한다."""
    prev_clean = re.sub(r"\s+", " ", str(prev_text or "")).strip().rstrip(",~·…")
    new_clean = re.sub(r"\s+", " ", str(new_text or "")).strip()
    if not prev_clean or not new_clean:
        return False
    if has_wake_word(new_clean):
        return False

    new_first = new_clean.split(" ")[0].strip(",~·…\"'()[]{}.!?")
    prev_last = prev_clean.split(" ")[-1].strip(",~·…\"'()[]{}.!?")
    if not new_first:
        return False

    # 직전 어절과 새 시작 어절이 겹치는 경우 (예: "지금 내가 일하고 있는" | "있는 거 있잖아")
    if prev_last and len(prev_last) >= 2 and (new_first == prev_last or new_first.startswith(prev_last)):
        return True

    if new_first in _CONTINUATION_LEAD_TOKENS:
        return True
    for tok in ("이래", "그거", "그게", "아니", "근데", "그래서", "그런데", "그리고", "있잖아", "거든", "잖아"):
        if new_first.startswith(tok) and len(new_first) <= len(tok) + 2:
            return True
    return False


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return DEFAULT_SMART_TURN_MERGE_HOLD_SEC
    ordered = sorted(float(v) for v in values)
    if len(ordered) == 1:
        return ordered[0]
    pos = max(0.0, min(1.0, pct)) * (len(ordered) - 1)
    lo = int(pos)
    hi = min(len(ordered) - 1, lo + 1)
    frac = pos - lo
    return ordered[lo] * (1.0 - frac) + ordered[hi] * frac


def _median(values: list[float]) -> float:
    return _percentile(values, 0.5)


def _blend_daily_weekly(
    daily_vals: list[float],
    weekly_vals: list[float],
    stat_fn: Callable[[list[float], float], float] | Callable[[list[float]], float],
    pct: float | None = None,
) -> tuple[float | None, float | None, float | None, float]:
    """일간(오늘)과 주간(최근 7일) 통계를 표본 수 가중치(0.35 / 0.65)로 혼합한다."""
    d_n = len(daily_vals)
    w_n = len(weekly_vals)
    d_stat = round(stat_fn(daily_vals, pct) if pct is not None else stat_fn(daily_vals), 2) if d_n >= 1 else None  # type: ignore[arg-type]
    w_stat = round(stat_fn(weekly_vals, pct) if pct is not None else stat_fn(weekly_vals), 2) if w_n >= 1 else None  # type: ignore[arg-type]

    if d_stat is None and w_stat is None:
        return None, None, None, 0.0
    if d_stat is not None and (w_stat is None or d_n == w_n):
        return d_stat, w_stat, d_stat, 1.0
    if d_stat is None and w_stat is not None:
        return None, w_stat, w_stat, 0.0

    assert d_stat is not None and w_stat is not None
    weight = 0.35 if d_n <= 2 else 0.65
    blended = round(weight * d_stat + (1.0 - weight) * w_stat, 2)
    return d_stat, w_stat, blended, weight


class VoiceAutoCalibrator:
    """client별 실제 끊김 간격(일간 오늘 + 주간 7일 가중 혼합)을 자가 분석해 hold/silence 임계치를 자동 보정·영속화한다."""

    def __init__(
        self,
        profile_path: Path | None = VOICE_PROFILE_PATH,
        *,
        now_fn: Callable[[], float] | None = None,
    ) -> None:
        self.profile_path = profile_path
        self._now = time.time if now_fn is None else now_fn
        self._lock = threading.Lock()
        self._clients: dict[str, dict[str, object]] = {}
        self._load_locked()

    @staticmethod
    def _default_profile() -> dict[str, object]:
        return {
            "last_sent_ts": None,
            "last_sent_text": "",
            "last_incomplete_hint": False,
            "last_turn_prob": None,
            "cutoff_events": [],
            "cutoff_gaps_sec": [],
            "clean_complete_count": 0,
            "cutoffs_since_silence_cmd": 0,
            "auto_hold_sec": DEFAULT_SMART_TURN_MERGE_HOLD_SEC,
            "auto_silence_sec": DEFAULT_AUTO_SILENCE_SEC,
            "last_emitted_silence_sec": DEFAULT_AUTO_SILENCE_SEC,
            "last_silence_cmd_ts": 0.0,
        }

    @staticmethod
    def _prune_events(events: list[dict[str, float]], now_ts: float) -> list[dict[str, float]]:
        cutoff_min = float(now_ts) - WEEKLY_CUTOFF_RETENTION_SEC
        kept = [
            {"ts": float(ev["ts"]), "gap_sec": round(float(ev["gap_sec"]), 2)}
            for ev in events
            if float(ev["ts"]) >= cutoff_min and 0.0 < float(ev["gap_sec"]) <= MAX_CUTOFF_SPLIT_GAP_SEC
        ]
        if len(kept) > MAX_CUTOFF_GAPS_WINDOW:
            kept = kept[-MAX_CUTOFF_GAPS_WINDOW:]
        return kept

    @classmethod
    def _window_stats(cls, events: list[dict[str, float]], now_ts: float) -> dict[str, object]:
        weekly_events = cls._prune_events(events, now_ts)
        today_date = datetime.fromtimestamp(float(now_ts)).date()
        daily_gaps = [
            float(ev["gap_sec"])
            for ev in weekly_events
            if datetime.fromtimestamp(float(ev["ts"])).date() == today_date
        ]
        weekly_gaps = [float(ev["gap_sec"]) for ev in weekly_events]

        daily_p75, weekly_p75, blended_p75, daily_weight = _blend_daily_weekly(
            daily_gaps,
            weekly_gaps,
            _percentile,
            pct=0.75,
        )
        _, _, blended_med, _ = _blend_daily_weekly(daily_gaps, weekly_gaps, _median)
        return {
            "weekly_events": weekly_events,
            "weekly_gaps": weekly_gaps,
            "daily_samples": len(daily_gaps),
            "daily_p75_sec": daily_p75,
            "weekly_samples": len(weekly_gaps),
            "weekly_p75_sec": weekly_p75,
            "blended_p75_sec": blended_p75,
            "blended_median_sec": blended_med,
            "daily_weight": daily_weight,
        }

    def _normalize_profile(self, raw: object, now_ts: float | None = None) -> dict[str, object]:
        base = self._default_profile()
        if not isinstance(raw, dict):
            return base
        ref_ts = self._now() if now_ts is None else float(now_ts)
        if raw.get("last_sent_ts") is not None:
            try:
                base["last_sent_ts"] = float(raw["last_sent_ts"])
            except (TypeError, ValueError):
                pass
        base["last_sent_text"] = str(raw.get("last_sent_text") or "")
        base["last_incomplete_hint"] = bool(raw.get("last_incomplete_hint", False))
        if raw.get("last_turn_prob") is not None:
            try:
                base["last_turn_prob"] = float(raw.get("last_turn_prob"))
            except (TypeError, ValueError):
                pass

        clean_events: list[dict[str, float]] = []
        raw_events = raw.get("cutoff_events")
        if isinstance(raw_events, list):
            for item in raw_events:
                if not isinstance(item, dict):
                    continue
                try:
                    ev_ts = float(item.get("ts"))  # type: ignore[arg-type]
                    ev_gap = float(item.get("gap_sec"))  # type: ignore[arg-type]
                except (TypeError, ValueError):
                    continue
                if 0.0 < ev_gap <= MAX_CUTOFF_SPLIT_GAP_SEC:
                    clean_events.append({"ts": ev_ts, "gap_sec": round(ev_gap, 2)})
        elif isinstance(raw.get("cutoff_gaps_sec"), list):
            # 레거시 float 전용 cutoff_gaps_sec 마이그레이션
            fallback_ts = float(base["last_sent_ts"]) if base["last_sent_ts"] is not None else ref_ts
            for idx, item in enumerate(raw["cutoff_gaps_sec"][-MAX_CUTOFF_GAPS_WINDOW:]):
                try:
                    val = float(item)
                except (TypeError, ValueError):
                    continue
                if 0.0 < val <= MAX_CUTOFF_SPLIT_GAP_SEC:
                    clean_events.append({"ts": fallback_ts + idx * 0.001, "gap_sec": round(val, 2)})

        pruned = self._prune_events(clean_events, ref_ts)
        base["cutoff_events"] = pruned
        base["cutoff_gaps_sec"] = [round(float(ev["gap_sec"]), 2) for ev in pruned]

        for key in ("clean_complete_count", "cutoffs_since_silence_cmd"):
            try:
                base[key] = max(0, int(raw.get(key) or 0))
            except (TypeError, ValueError):
                pass
        try:
            hold_val = float(raw.get("auto_hold_sec", DEFAULT_SMART_TURN_MERGE_HOLD_SEC))
            base["auto_hold_sec"] = round(max(SMART_TURN_HOLD_MIN_SEC, min(SMART_TURN_HOLD_MAX_SEC, hold_val)), 2)
        except (TypeError, ValueError):
            pass
        try:
            sil_val = float(raw.get("auto_silence_sec", DEFAULT_AUTO_SILENCE_SEC))
            base["auto_silence_sec"] = round(max(AUTO_SILENCE_MIN_SEC, min(AUTO_SILENCE_MAX_SEC, sil_val)), 2)
        except (TypeError, ValueError):
            pass
        try:
            emitted_val = float(raw.get("last_emitted_silence_sec", base["auto_silence_sec"]))
            base["last_emitted_silence_sec"] = round(max(AUTO_SILENCE_MIN_SEC, min(AUTO_SILENCE_MAX_SEC, emitted_val)), 2)
        except (TypeError, ValueError):
            pass
        try:
            base["last_silence_cmd_ts"] = max(0.0, float(raw.get("last_silence_cmd_ts") or 0.0))
        except (TypeError, ValueError):
            pass
        return base

    def _load_locked(self) -> None:
        if self.profile_path is None or not self.profile_path.is_file():
            return
        try:
            payload = json.loads(self.profile_path.read_text(encoding="utf-8"))
        except Exception:
            return
        ref_ts = self._now()
        clients_raw = payload.get("clients") if isinstance(payload, dict) else None
        if isinstance(clients_raw, dict):
            for cid, pdata in clients_raw.items():
                self._clients[str(cid)] = self._normalize_profile(pdata, now_ts=ref_ts)

    def _save_locked(self) -> None:
        if self.profile_path is None:
            return
        self.profile_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": 2,
            "updated_at": datetime.fromtimestamp(self._now()).isoformat(timespec="seconds"),
            "clients": self._clients,
        }
        tmp = self.profile_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self.profile_path)

    def _get_or_init_locked(self, client: str) -> dict[str, object]:
        if client not in self._clients:
            self._clients[client] = self._default_profile()
        return self._clients[client]

    def get_auto_hold_sec(self, client: str) -> float:
        with self._lock:
            prof = self._get_or_init_locked(client)
            return float(prof["auto_hold_sec"])

    def get_auto_silence_sec(self, client: str) -> float:
        with self._lock:
            prof = self._get_or_init_locked(client)
            return float(prof["auto_silence_sec"])

    def observe_turn(
        self,
        *,
        client: str,
        text: str,
        incomplete_hint: bool,
        turn_prob: float | None,
        merged_chunks: int = 1,
        now_ts: float | None = None,
        dry_run: bool = False,
    ) -> dict[str, object]:
        ts = self._now() if now_ts is None else float(now_ts)
        with self._lock:
            prof = self._get_or_init_locked(client)
            prev_ts = prof.get("last_sent_ts")
            prev_text = str(prof.get("last_sent_text") or "")
            prev_incomplete = bool(prof.get("last_incomplete_hint", False))
            prev_prob = prof.get("last_turn_prob")

            gap_sec: float | None = None
            if prev_ts is not None:
                gap_sec = max(0.0, round(ts - float(prev_ts), 2))

            continuation_detected = bool(prev_text) and looks_like_continuation(prev_text, text)
            prev_prob_low = prev_prob is not None and float(prev_prob) < SMART_TURN_INCOMPLETE_PROB_THRESH
            is_cutoff = (
                gap_sec is not None
                and 0.0 < gap_sec <= MAX_CUTOFF_SPLIT_GAP_SEC
                and (prev_incomplete or prev_prob_low or continuation_detected)
            )

            emit_silence_sec: float | None = None
            events: list[dict[str, float]] = list(prof.get("cutoff_events") or [])  # type: ignore[arg-type]
            stats = self._window_stats(events, ts)

            if not dry_run:
                pruned_events: list[dict[str, float]] = list(stats["weekly_events"])  # type: ignore[arg-type]
                if is_cutoff and gap_sec is not None:
                    pruned_events.append({"ts": ts, "gap_sec": gap_sec})
                    if len(pruned_events) > MAX_CUTOFF_GAPS_WINDOW:
                        pruned_events = pruned_events[-MAX_CUTOFF_GAPS_WINDOW:]
                    stats = self._window_stats(pruned_events, ts)
                    prof["cutoff_events"] = stats["weekly_events"]
                    prof["cutoff_gaps_sec"] = stats["weekly_gaps"]
                    prof["clean_complete_count"] = 0
                    prof["cutoffs_since_silence_cmd"] = int(prof["cutoffs_since_silence_cmd"]) + 1

                    # 일간/주간 가중 혼합 p75 * 1.15 clamped to [3.5, 14.0]
                    blended_p75 = stats["blended_p75_sec"]
                    if blended_p75 is not None:
                        target_hold = round(
                            max(SMART_TURN_HOLD_MIN_SEC, min(SMART_TURN_HOLD_MAX_SEC, float(blended_p75) * 1.15)),
                            2,
                        )
                        prof["auto_hold_sec"] = target_hold

                    # 2+ cutoffs -> adapt auto_silence_sec using blended median gap
                    if int(prof["cutoffs_since_silence_cmd"]) >= 2:
                        blended_med = float(stats["blended_median_sec"] or gap_sec)
                        cur_silence = float(prof["auto_silence_sec"])
                        step = 0.4 if blended_med >= 8.0 else 0.2
                        new_silence = round(
                            max(AUTO_SILENCE_MIN_SEC, min(AUTO_SILENCE_MAX_SEC, cur_silence + step)),
                            2,
                        )
                        prof["auto_silence_sec"] = new_silence
                        last_emitted = float(prof["last_emitted_silence_sec"])
                        last_cmd_ts = float(prof["last_silence_cmd_ts"])
                        if (
                            abs(new_silence - last_emitted) >= AUTO_SILENCE_STEP_MIN_DELTA - 1e-6
                            and (ts - last_cmd_ts) >= AUTO_SILENCE_CMD_COOLDOWN_SEC
                        ):
                            if client == "chita":
                                emit_silence_sec = new_silence
                            prof["last_emitted_silence_sec"] = new_silence
                            prof["last_silence_cmd_ts"] = ts
                            prof["cutoffs_since_silence_cmd"] = 0
                else:
                    prof["cutoff_events"] = stats["weekly_events"]
                    prof["cutoff_gaps_sec"] = stats["weekly_gaps"]
                    is_clean_complete = (
                        merged_chunks <= 1
                        and not incomplete_hint
                        and (turn_prob is None or float(turn_prob) >= SMART_TURN_INCOMPLETE_PROB_THRESH)
                    )
                    if is_clean_complete:
                        clean_cnt = int(prof["clean_complete_count"]) + 1
                        if clean_cnt >= SMART_TURN_HOLD_CLEAN_DECAY_TURNS:
                            prof["clean_complete_count"] = 0
                            cur_hold = float(prof["auto_hold_sec"])
                            prof["auto_hold_sec"] = round(
                                max(SMART_TURN_HOLD_MIN_SEC, cur_hold - SMART_TURN_HOLD_CLEAN_DECAY_STEP),
                                2,
                            )
                            cur_sil = float(prof["auto_silence_sec"])
                            new_sil = round(
                                max(AUTO_SILENCE_MIN_SEC, cur_sil - AUTO_SILENCE_CLEAN_DECAY_STEP),
                                2,
                            )
                            prof["auto_silence_sec"] = new_sil
                            last_emitted = float(prof["last_emitted_silence_sec"])
                            last_cmd_ts = float(prof["last_silence_cmd_ts"])
                            if (
                                abs(new_sil - last_emitted) >= AUTO_SILENCE_STEP_MIN_DELTA - 1e-6
                                and (ts - last_cmd_ts) >= AUTO_SILENCE_CMD_COOLDOWN_SEC
                            ):
                                if client == "chita":
                                    emit_silence_sec = new_sil
                                prof["last_emitted_silence_sec"] = new_sil
                                prof["last_silence_cmd_ts"] = ts
                        else:
                            prof["clean_complete_count"] = clean_cnt

                prof["last_sent_ts"] = ts
                prof["last_sent_text"] = text
                prof["last_incomplete_hint"] = bool(incomplete_hint)
                prof["last_turn_prob"] = float(turn_prob) if turn_prob is not None else None
                self._save_locked()

            return {
                "continuation_detected": continuation_detected,
                "cutoff_detected": bool(is_cutoff),
                "gap_sec": gap_sec,
                "auto_hold_sec": float(prof["auto_hold_sec"]),
                "auto_silence_sec": float(prof["auto_silence_sec"]),
                "emit_silence_sec": emit_silence_sec,
                "clean_complete_count": int(prof["clean_complete_count"]),
                "cutoff_samples": int(stats["weekly_samples"]),
                "daily_samples": int(stats["daily_samples"]),
                "daily_p75_sec": stats["daily_p75_sec"],
                "weekly_samples": int(stats["weekly_samples"]),
                "weekly_p75_sec": stats["weekly_p75_sec"],
                "blended_p75_sec": stats["blended_p75_sec"],
                "daily_weight": float(stats["daily_weight"]),
            }

    def snapshot(self, now_ts: float | None = None) -> dict[str, dict[str, object]]:
        ref_ts = self._now() if now_ts is None else float(now_ts)
        with self._lock:
            out: dict[str, dict[str, object]] = {}
            for cid, prof in self._clients.items():
                events = list(prof.get("cutoff_events") or [])  # type: ignore[arg-type]
                stats = self._window_stats(events, ref_ts)
                out[cid] = {
                    "daily_samples": int(stats["daily_samples"]),
                    "daily_p75_sec": stats["daily_p75_sec"],
                    "weekly_samples": int(stats["weekly_samples"]),
                    "weekly_p75_sec": stats["weekly_p75_sec"],
                    "blended_p75_sec": stats["blended_p75_sec"],
                    "daily_weight": float(stats["daily_weight"]),
                    "auto_hold_sec": float(prof.get("auto_hold_sec", DEFAULT_SMART_TURN_MERGE_HOLD_SEC)),
                    "auto_silence_sec": float(prof.get("auto_silence_sec", DEFAULT_AUTO_SILENCE_SEC)),
                    "clean_complete_count": int(prof.get("clean_complete_count", 0)),
                    "cutoff_samples": int(stats["weekly_samples"]),
                    "cutoff_gaps_sec": list(stats["weekly_gaps"]),  # type: ignore[arg-type]
                    "last_emitted_silence_sec": float(prof.get("last_emitted_silence_sec", DEFAULT_AUTO_SILENCE_SEC)),
                }
            return out


def format_turn_log_meta(
    *,
    turn_prob: float | None,
    turn_hold: bool,
    incomplete_hint: bool,
    hold_sec: float,
    merged_chunks: int,
    continuation_detected: bool = False,
    gap_sec: float | None = None,
    auto_hold_sec: float | None = None,
    auto_silence_sec: float | None = None,
) -> str:
    prob_str = f"{turn_prob:.3f}" if turn_prob is not None else "None"
    gap_str = f"{gap_sec:.2f}" if gap_sec is not None else "None"
    ahold = hold_sec if auto_hold_sec is None else auto_hold_sec
    asil = DEFAULT_AUTO_SILENCE_SEC if auto_silence_sec is None else auto_silence_sec
    return (
        f"turn_prob={prob_str} incomplete_hint={incomplete_hint} "
        f"continuation_detected={continuation_detected} gap_sec={gap_str} "
        f"auto_hold_sec={ahold:.2f} auto_silence_sec={asil:.2f} "
        f"turn_hold={turn_hold} merged_chunks={merged_chunks}"
    )


@dataclass
class PendingTurnChunk:
    client: str
    client_label: str
    raw_text: str
    chunks: int
    spk_active: bool
    stt_sec: float
    denoise_ms: float
    denoise_applied: bool
    turn_complete: bool | None
    turn_prob: float | None
    turn_ms: float
    incomplete_hint: bool = False
    turn_hold: bool = False
    hold_sec: float = DEFAULT_SMART_TURN_MERGE_HOLD_SEC
    created_ts: float = field(default_factory=time.time)
    timer: threading.Timer | None = None


class PendingTurnMerger:
    """client별 미완성 발화(smart-turn 또는 한국어 미완성 어미)를 동적 auto_hold_sec초 보류 후 병합/flush한다."""

    def __init__(
        self,
        *,
        enabled: bool = True,
        hold_sec: float = DEFAULT_SMART_TURN_MERGE_HOLD_SEC,
        hold_sec_provider: Callable[[str], float] | None = None,
        on_flush: Callable[[PendingTurnChunk], None],
    ) -> None:
        self.enabled = enabled
        self.hold_sec = max(0.05, float(hold_sec))
        self.hold_sec_provider = hold_sec_provider
        self.on_flush = on_flush
        self._lock = threading.Lock()
        self._pending: dict[str, PendingTurnChunk] = {}

    def _timer_fire(self, client: str, token: PendingTurnChunk) -> None:
        with self._lock:
            cur = self._pending.get(client)
            if cur is not token:
                return
            del self._pending[client]
        self.on_flush(token)

    def submit(
        self,
        *,
        client: str,
        client_label: str,
        raw_text: str,
        spk_active: bool,
        stt_sec: float,
        denoise_ms: float,
        denoise_applied: bool,
        turn_complete: bool | None,
        turn_prob: float | None,
        turn_ms: float,
        dry_run: bool,
    ) -> tuple[bool, PendingTurnChunk]:
        """(held_pending, chunk) 반환. held_pending=True면 아직 전송하지 않고 타이머 대기 중."""
        flush_detached: PendingTurnChunk | None = None
        with self._lock:
            prev = self._pending.pop(client, None)
            if prev is not None and prev.timer is not None:
                prev.timer.cancel()

            # 명확한 새 호출어 명령이나 긴 문장이 오면 이전 보류 조각을 분리 flush하고 새 문장은 독립 처리
            if prev is not None and (
                len(raw_text) >= SMART_TURN_INCOMPLETE_MAX_CHARS
                or (has_wake_word(raw_text) and not has_wake_word(prev.raw_text) and len(raw_text) >= 12)
            ):
                flush_detached = prev
                prev = None

            merged_raw = f"{prev.raw_text} {raw_text}".strip() if prev is not None else raw_text
            chunks = (prev.chunks + 1) if prev is not None else 1
            merged_spk = bool(spk_active or (prev.spk_active if prev is not None else False))
            total_stt = round(stt_sec + (prev.stt_sec if prev is not None else 0.0), 3)
            incomplete_hint = has_incomplete_korean_ending(merged_raw)

            prob_hold = turn_prob is not None and float(turn_prob) < SMART_TURN_INCOMPLETE_PROB_THRESH
            hint_hold = incomplete_hint and (turn_prob is None or float(turn_prob) < SMART_TURN_HINT_PROB_THRESH)
            should_hold = (
                self.enabled
                and not dry_run
                and chunks < SMART_TURN_MAX_PENDING_CHUNKS
                and len(merged_raw) < SMART_TURN_INCOMPLETE_MAX_CHARS
                and (prob_hold or hint_hold)
            )

            hold_sec = self.hold_sec
            if self.hold_sec_provider is not None:
                try:
                    hold_sec = max(0.05, float(self.hold_sec_provider(client)))
                except Exception:
                    hold_sec = self.hold_sec

            entry = PendingTurnChunk(
                client=client,
                client_label=client_label,
                raw_text=merged_raw,
                chunks=chunks,
                spk_active=merged_spk,
                stt_sec=total_stt,
                denoise_ms=denoise_ms,
                denoise_applied=denoise_applied,
                turn_complete=turn_complete,
                turn_prob=turn_prob,
                turn_ms=turn_ms,
                incomplete_hint=incomplete_hint,
                turn_hold=should_hold,
                hold_sec=hold_sec,
            )

            if should_hold:
                t = threading.Timer(hold_sec, self._timer_fire, args=(client, entry))
                t.daemon = True
                entry.timer = t
                self._pending[client] = entry
                t.start()

        if flush_detached is not None:
            self.on_flush(flush_detached)

        return should_hold, entry

    def flush_all(self) -> int:
        with self._lock:
            items = list(self._pending.values())
            self._pending.clear()
            for item in items:
                if item.timer is not None:
                    item.timer.cancel()
        for item in items:
            self.on_flush(item)
        return len(items)

    def pending_count(self) -> int:
        with self._lock:
            return len(self._pending)


class BridgeApp:
    def __init__(
        self,
        *,
        elevenlabs_key: str,
        myai_url: str,
        myai_model: str,
        sender: SantaSender,
        apk_path: Path = DIST_APK_PATH,
        logs_dir: Path = LOGS_DIR,
        ffmpeg_bin: str | None = None,
        denoise_enabled: bool | None = None,
        smart_turn: SmartTurnDetector | None = None,
        smart_turn_merge_enabled: bool | None = None,
        merge_hold_sec: float | None = None,
        profile_path: Path | None = VOICE_PROFILE_PATH,
        calibrator: VoiceAutoCalibrator | None = None,
    ) -> None:
        self.elevenlabs_key = elevenlabs_key
        self.myai_url = myai_url
        self.myai_model = myai_model
        self.sender = sender
        self.apk_path = apk_path
        self.logs_dir = logs_dir
        self.events = EventHub()
        self.ffmpeg_bin = find_ffmpeg() if ffmpeg_bin is None else ffmpeg_bin
        self.denoise_enabled = env_flag("ENABLE_SERVER_DENOISE", True) if denoise_enabled is None else denoise_enabled
        self.smart_turn = smart_turn if smart_turn is not None else SmartTurnDetector()
        self.calibrator = calibrator if calibrator is not None else VoiceAutoCalibrator(profile_path=profile_path)
        merge_on = (
            env_flag("ENABLE_SMART_TURN_MERGE", True)
            if smart_turn_merge_enabled is None
            else smart_turn_merge_enabled
        )
        pinned_hold = None if merge_hold_sec is None else max(0.05, float(merge_hold_sec))
        raw_env_hold = os.environ.get("SMART_TURN_MERGE_HOLD_SEC", "").strip()
        if pinned_hold is None and raw_env_hold:
            pinned_hold = parse_hold_sec_env(raw_env_hold)
        self._pinned_hold_sec = pinned_hold
        self.turn_merger = PendingTurnMerger(
            enabled=merge_on,
            hold_sec=pinned_hold if pinned_hold is not None else DEFAULT_SMART_TURN_MERGE_HOLD_SEC,
            hold_sec_provider=(None if pinned_hold is not None else self.calibrator.get_auto_hold_sec),
            on_flush=lambda chunk: self.finalize_voice_chunk(chunk, dry_run=False),
        )

    def current_hold_sec(self, client: str = "chita") -> float:
        if self._pinned_hold_sec is not None:
            return self._pinned_hold_sec
        return self.calibrator.get_auto_hold_sec(client)

    def finalize_voice_chunk(self, chunk: PendingTurnChunk, *, dry_run: bool = False) -> dict[str, object]:
        cal_info = self.calibrator.observe_turn(
            client=chunk.client,
            text=chunk.raw_text,
            incomplete_hint=chunk.incomplete_hint,
            turn_prob=chunk.turn_prob,
            merged_chunks=chunk.chunks,
            now_ts=chunk.created_ts,
            dry_run=dry_run,
        )
        decision = route_with_myai(
            chunk.raw_text,
            self.events.recent_context(),
            spk_active=chunk.spk_active,
            myai_url=self.myai_url,
            myai_model=self.myai_model,
        )
        now_dt = datetime.now()
        merge_tag = f" [MERGED x{chunk.chunks}]" if chunk.chunks > 1 else ""
        turn_meta = format_turn_log_meta(
            turn_prob=chunk.turn_prob,
            turn_hold=chunk.turn_hold,
            incomplete_hint=chunk.incomplete_hint,
            hold_sec=chunk.hold_sec,
            merged_chunks=chunk.chunks,
            continuation_detected=bool(cal_info["continuation_detected"]),
            gap_sec=cal_info["gap_sec"],  # type: ignore[arg-type]
            auto_hold_sec=float(cal_info["auto_hold_sec"]),
            auto_silence_sec=float(cal_info["auto_silence_sec"]),
        )
        emit_sil = cal_info.get("emit_silence_sec")
        if emit_sil is not None and not dry_run:
            sil_val = float(emit_sil)
            self.events.push(
                ev_type="command",
                cmd="silence_sec",
                args={"sec": sil_val},
                text=f"침묵 대기 자동 보정: {sil_val:.1f}초",
                ttl_ms=5000,
            )
            append_daily_log(
                self.logs_dir,
                now_dt,
                f"[{chunk.client_label}][AUTO_CALIBRATE] cmd=silence_sec sec={sil_val:.2f} auto_hold_sec={float(cal_info['auto_hold_sec']):.2f} samples={cal_info['cutoff_samples']}",
            )
        if decision.action == "SEND_SANTA":
            self.events.add_context_line(decision.text)
            msg = format_santa_message(now_dt, decision, client=chunk.client)
            delivered, detail = self.sender.send(msg, dry_run=dry_run)
            append_daily_log(
                self.logs_dir,
                now_dt,
                f"[{chunk.client_label}]{decision.tag}{merge_tag} [RAW] raw={chunk.raw_text!r} | [ROUTED] out={decision.text!r} | {turn_meta} | src={decision.source} ({detail})",
            )
            reply_hint = f"{decision.tag} {decision.summary or decision.text}"
            if len(reply_hint) > 68:
                reply_hint = reply_hint[:65] + "..."
            state = "sent" if delivered else "idle"
            if chunk.client == "chita":
                self.events.push(
                    ev_type="sent" if delivered else "state",
                    state=state,
                    text=reply_hint if delivered else "산타 전송 실패(백업 저장)",
                    tag=decision.tag,
                    ttl_ms=7000,
                )
            return {
                "ok": True,
                "client": chunk.client,
                "prefix": f"[{chunk.client_label} {now_dt:%H:%M}]",
                "action": decision.action,
                "tag": decision.tag,
                "text": decision.text,
                "summary": decision.summary,
                "reply_hint": reply_hint,
                "state": state,
                "delivered": delivered,
                "reason": decision.reason,
                "source": decision.source,
                "stt_sec": chunk.stt_sec,
                "dry_run": dry_run,
                "merged_pending": False,
                "merged_chunks": chunk.chunks,
                "turn_hold": chunk.turn_hold,
                "incomplete_hint": chunk.incomplete_hint,
                "hold_sec": chunk.hold_sec,
                "continuation_detected": cal_info["continuation_detected"],
                "gap_sec": cal_info["gap_sec"],
                "auto_hold_sec": cal_info["auto_hold_sec"],
                "auto_silence_sec": cal_info["auto_silence_sec"],
                "turn_complete": chunk.turn_complete,
                "turn_prob": chunk.turn_prob,
                "turn_ms": chunk.turn_ms,
                "denoise_ms": chunk.denoise_ms,
                "denoise_applied": chunk.denoise_applied,
            }

        append_daily_log(
            self.logs_dir,
            now_dt,
            f"[{chunk.client_label}][LOG_ONLY]{decision.tag}{merge_tag} [RAW] raw={chunk.raw_text!r} | [ROUTED] out={decision.text!r} | {turn_meta} | src={decision.source} ({decision.reason})",
        )
        if chunk.client == "chita":
            self.events.push(ev_type="state", state="idle", text="", ttl_ms=3000)
        return {
            "ok": True,
            "client": chunk.client,
            "prefix": f"[{chunk.client_label} {now_dt:%H:%M}]",
            "action": decision.action,
            "tag": decision.tag,
            "text": decision.text,
            "reply_hint": "",
            "state": "idle",
            "delivered": False,
            "reason": decision.reason,
            "source": decision.source,
            "stt_sec": chunk.stt_sec,
            "dry_run": dry_run,
            "merged_pending": False,
            "merged_chunks": chunk.chunks,
            "turn_hold": chunk.turn_hold,
            "incomplete_hint": chunk.incomplete_hint,
            "hold_sec": chunk.hold_sec,
            "continuation_detected": cal_info["continuation_detected"],
            "gap_sec": cal_info["gap_sec"],
            "auto_hold_sec": cal_info["auto_hold_sec"],
            "auto_silence_sec": cal_info["auto_silence_sec"],
            "turn_complete": chunk.turn_complete,
            "turn_prob": chunk.turn_prob,
            "turn_ms": chunk.turn_ms,
            "denoise_ms": chunk.denoise_ms,
            "denoise_applied": chunk.denoise_applied,
        }

    @property
    def denoise_backend(self) -> str:
        if not self.denoise_enabled:
            return "disabled"
        if self.ffmpeg_bin:
            return "ffmpeg"
        return "unavailable"


def make_handler(app: BridgeApp) -> type[BaseHTTPRequestHandler]:
    class _Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: object) -> None:
            pass

        def _client_ip(self) -> str:
            ip = str(self.client_address[0] or "")
            if ip.startswith("::ffff:"):
                ip = ip[7:]
            return ip

        def _check_access(self) -> bool:
            ip = self._client_ip()
            if not is_allowed_ip(ip):
                self._send_json(403, {"ok": False, "error": "forbidden_ip"})
                return False
            return True

        def _send_bytes(self, status: int, content_type: str, body: bytes, extra_headers: dict[str, str] | None = None) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            if extra_headers:
                for k, v in extra_headers.items():
                    self.send_header(k, v)
            self.end_headers()
            if body:
                self.wfile.write(body)

        def _send_json(self, status: int, obj: dict[str, object]) -> None:
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self._send_bytes(status, "application/json; charset=utf-8", body)

        def do_HEAD(self) -> None:
            if not self._check_access():
                return
            parsed = urllib.parse.urlsplit(self.path)
            if parsed.path == "/chita.apk" and not parsed.query:
                if not app.apk_path.is_file():
                    self.send_response(404)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                size = app.apk_path.stat().st_size
                self.send_response(200)
                self.send_header("Content-Type", "application/vnd.android.package-archive")
                self.send_header("Content-Disposition", 'attachment; filename="chita.apk"')
                self.send_header("Content-Length", str(size))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                return
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_GET(self) -> None:
            if not self._check_access():
                return
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path

            if path == "/" and not parsed.query:
                html = render_install_page(app.apk_path).encode("utf-8")
                self._send_bytes(200, "text/html; charset=utf-8", html)
                return

            if path == "/chita.apk" and not parsed.query:
                if not app.apk_path.is_file():
                    self._send_json(404, {"ok": False, "error": "apk_not_built"})
                    return
                data = app.apk_path.read_bytes()
                self._send_bytes(
                    200,
                    "application/vnd.android.package-archive",
                    data,
                    extra_headers={"Content-Disposition": 'attachment; filename="chita.apk"'},
                )
                return

            if path == "/health":
                myai_ok, myai_info = check_myai_health(app.myai_url, timeout=2.0)
                apk_exists = app.apk_path.is_file()
                apk_size = app.apk_path.stat().st_size if apk_exists else 0
                chat_id = None
                try:
                    chat_id = app.sender.resolve_chat_id()
                except Exception:
                    pass
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "service": "chita-mobile-bridge",
                        "port": DEFAULT_PORT,
                        "versionCode": CHITA_APP_VERSION_CODE,
                        "versionName": CHITA_APP_VERSION_NAME,
                        "elevenlabs_key": "SET" if app.elevenlabs_key else "MISSING",
                        "myai": myai_ok,
                        "myai_models": myai_info,
                        "apk_exists": apk_exists,
                        "apk_size": apk_size,
                        "orca_chat_id": chat_id,
                        "state": app.events.current_state,
                        "last_event_id": app.events.last_id,
                        "keyterms_count": len(prepare_scribe_keyterms()),
                        "denoise_backend": app.denoise_backend,
                        "smart_turn_backend": app.smart_turn.backend_status,
                        "smart_turn_merge": app.turn_merger.enabled,
                        "hold_sec": app.current_hold_sec("chita"),
                        "voice_profiles": app.calibrator.snapshot(),
                    },
                )
                return

            if path == "/version.json":
                apk_exists = app.apk_path.is_file()
                apk_size = app.apk_path.stat().st_size if apk_exists else 0
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "versionCode": CHITA_APP_VERSION_CODE,
                        "versionName": CHITA_APP_VERSION_NAME,
                        "apkUrl": "/chita.apk",
                        "sizeBytes": apk_size,
                        "notes": CHITA_APP_RELEASE_NOTES,
                    },
                )
                return

            if path == "/memory":
                qs = urllib.parse.parse_qs(parsed.query)
                try:
                    limit = max(1, min(MAX_STORED_EXAMPLES, int((qs.get("limit") or [str(MAX_STORED_EXAMPLES)])[0])))
                except ValueError:
                    limit = MAX_STORED_EXAMPLES
                terms, pairs = load_glossary(GLOSSARY_PATH)
                examples = load_recent_examples(EXAMPLES_PATH, limit=limit)
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "glossary": {"terms": terms, "replacements": pairs},
                        "examples": examples,
                        "counts": {
                            "terms": len(terms),
                            "replacements": len(pairs),
                            "examples": len(examples),
                        },
                        "ssot_dir": str(SHARED_DIR),
                    },
                )
                return

            if path == "/events":
                qs = urllib.parse.parse_qs(parsed.query)
                raw_since = (qs.get("since") or ["0"])[0].strip().lower()
                if raw_since in ("latest", "-1"):
                    self._send_json(
                        200,
                        {
                            "ok": True,
                            "last_id": app.events.last_id,
                            "state": app.events.current_state,
                            "events": [],
                        },
                    )
                    return
                try:
                    since = int(raw_since)
                except ValueError:
                    since = 0
                try:
                    wait_sec = float((qs.get("wait") or ["1.0"])[0])
                except ValueError:
                    wait_sec = 1.0
                last_id, state, items = app.events.wait_since(since, wait_sec=wait_sec)
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "last_id": last_id,
                        "state": state,
                        "events": items,
                    },
                )
                return

            self._send_json(404, {"ok": False, "error": "not_found"})

        def do_POST(self) -> None:
            if not self._check_access():
                return
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path.rstrip("/") or "/"

            if path in ("/feedback", "/reply"):
                self._handle_feedback(path)
                return

            if path == "/voice":
                self._handle_voice(parsed.query)
                return

            self._send_json(404, {"ok": False, "error": "not_found"})

        def _handle_feedback(self, path: str) -> None:
            try:
                length = int(self.headers.get("Content-Length") or "0")
                if length <= 0 or length > MAX_JSON_BYTES:
                    self._send_json(400, {"ok": False, "error": "invalid_content_length"})
                    return
                raw = self.rfile.read(length).decode("utf-8", errors="replace")
                data = json.loads(raw)
            except Exception:
                self._send_json(400, {"ok": False, "error": "invalid_json"})
                return

            if path == "/reply" and "type" not in data:
                data["type"] = "reply"

            fb_type = str(data.get("type") or "").strip().lower()
            if fb_type == "reply":
                text = re.sub(r"\s+", " ", str(data.get("text") or "")).strip()
                if not text:
                    self._send_json(400, {"ok": False, "error": "empty_text"})
                    return
                short_bubble = text if len(text) <= 68 else (text[:65] + "...")
                ev_id = app.events.push(
                    ev_type="reply",
                    state="idle",
                    text=f"산타: {short_bubble}",
                    tag="[산타]",
                    ttl_ms=7000,
                )
                append_daily_log(app.logs_dir, datetime.now(), f"[산타] {text}")
                self._send_json(200, {"ok": True, "type": "reply", "event_id": ev_id})
                return

            if fb_type == "state":
                st = str(data.get("state") or "idle").strip().lower()
                if st not in ("idle", "listen", "think", "sent", "paused"):
                    self._send_json(400, {"ok": False, "error": "invalid_state"})
                    return
                msg = str(data.get("text") or "").strip()
                ev_id = app.events.push(ev_type="state", state=st, text=msg, ttl_ms=7000)
                self._send_json(200, {"ok": True, "type": "state", "state": st, "event_id": ev_id})
                return

            if fb_type == "command":
                cmd = str(data.get("cmd") or "").strip().lower()
                if cmd not in ALLOWED_REMOTE_COMMANDS:
                    self._send_json(400, {"ok": False, "error": f"unsupported_command: {cmd!r}"})
                    return
                raw_args = data.get("args")
                if raw_args is not None and not isinstance(raw_args, dict):
                    self._send_json(400, {"ok": False, "error": "invalid_args"})
                    return
                cmd_args = raw_args or {}
                opt_text = re.sub(r"\s+", " ", str(data.get("text") or "")).strip()
                ev_id = app.events.push(
                    ev_type="command",
                    text=opt_text,
                    ttl_ms=7000,
                    cmd=cmd,
                    args=cmd_args,
                )
                append_daily_log(
                    app.logs_dir,
                    datetime.now(),
                    f"[CMD] {cmd} {json.dumps(cmd_args, ensure_ascii=False)}",
                )
                self._send_json(
                    200,
                    {"ok": True, "type": "command", "cmd": cmd, "args": cmd_args, "event_id": ev_id},
                )
                return

            if fb_type == "cmd_ack":
                cmd = str(data.get("cmd") or "").strip().lower()
                ok_flag = bool(data.get("ok", True))
                msg = re.sub(r"\s+", " ", str(data.get("message") or "")).strip()
                append_daily_log(
                    app.logs_dir,
                    datetime.now(),
                    f"[CMD_ACK] cmd={cmd} ok={ok_flag} msg={msg}",
                )
                self._send_json(200, {"ok": True, "type": "cmd_ack"})
                return

            try:
                updated, note = apply_feedback_item(data)
            except ValueError as exc:
                self._send_json(400, {"ok": False, "error": str(exc)})
                return

            ev_id = app.events.push(
                ev_type="feedback",
                text=f"학습: {note[:54]}",
                ttl_ms=6000,
            )
            self._send_json(
                200,
                {"ok": True, "type": fb_type, "updated": updated, "note": note, "event_id": ev_id},
            )

        def _handle_voice(self, query: str) -> None:
            try:
                length = int(self.headers.get("Content-Length") or "0")
            except ValueError:
                self._send_json(400, {"ok": False, "error": "invalid_content_length"})
                return
            if length <= 0 or length > MAX_AUDIO_BYTES:
                self._send_json(400, {"ok": False, "error": "audio_size_out_of_range"})
                return

            raw_body = self.rfile.read(length)
            qs = urllib.parse.parse_qs(query)
            ctype = (self.headers.get("Content-Type") or "").lower()
            fmt = (qs.get("format") or [""])[0]
            dry_run = (qs.get("dry_run") or ["0"])[0] in ("1", "true", "yes") or (
                self.headers.get("X-Dry-Run", "").lower() in ("1", "true", "yes")
            )
            spk_active = (qs.get("spk_active") or ["0"])[0] in ("1", "true", "yes") or (
                self.headers.get("X-Spk-Active", "").lower() in ("1", "true", "yes")
            )
            test_text = (qs.get("test_text") or [""])[0].strip()
            denoise_bypass = (qs.get("denoise") or [""])[0].strip().lower() in ("0", "false", "no", "off") or (
                self.headers.get("X-Denoise", "").strip().lower() in ("0", "false", "no", "off")
            )
            raw_client = (qs.get("client") or [""])[0] or self.headers.get("X-Chita-Client", "")

            fields: dict[str, str] = {}
            audio_bytes = raw_body
            if "multipart/form-data" in ctype:
                audio_bytes, fields = parse_multipart_audio(raw_body, self.headers.get("Content-Type") or "")
                if fields.get("spk_active", "").lower() in ("1", "true", "yes"):
                    spk_active = True
                if fields.get("dry_run", "").lower() in ("1", "true", "yes"):
                    dry_run = True
                if fields.get("denoise", "").strip().lower() in ("0", "false", "no", "off"):
                    denoise_bypass = True
                if not raw_client and fields.get("client"):
                    raw_client = fields["client"]
                if not test_text and fields.get("test_text"):
                    test_text = fields["test_text"].strip()

            client = normalize_voice_client(raw_client)
            client_label = "자비스" if client == "jarvis" else "치타"

            try:
                audio = decode_incoming_audio(audio_bytes, content_type=ctype, fmt=fmt)
            except Exception as exc:
                self._send_json(400, {"ok": False, "error": f"audio_decode_error: {exc}"})
                return

            audio_for_stt = audio
            denoise_ms = 0.0
            denoise_applied = False
            if not denoise_bypass and app.denoise_enabled and app.ffmpeg_bin and audio.size > 0:
                audio_for_stt, denoise_ms, denoise_applied = denoise_audio_ffmpeg(
                    audio,
                    ffmpeg_bin=app.ffmpeg_bin,
                )

            turn_pred = app.smart_turn.predict(audio_for_stt) if audio_for_stt.size > 0 else None
            turn_complete = turn_pred.turn_complete if turn_pred else None
            turn_prob = turn_pred.turn_prob if turn_pred else None
            turn_ms = turn_pred.latency_ms if turn_pred else 0.0

            if not audio_has_energy(audio_for_stt) and not (dry_run and test_text):
                if client == "chita":
                    app.events.push(ev_type="state", state="idle", text="", ttl_ms=3000)
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "client": client,
                        "action": "LOG_ONLY",
                        "tag": "[일반]",
                        "text": "",
                        "reply_hint": "",
                        "state": "idle",
                        "reason": "silence",
                        "turn_complete": turn_complete,
                        "turn_prob": turn_prob,
                        "turn_ms": turn_ms,
                        "denoise_ms": denoise_ms,
                        "denoise_applied": denoise_applied,
                    },
                )
                return

            if client == "chita":
                app.events.push(ev_type="state", state="think", text="3090 정리 중…", ttl_ms=7000)

            t0 = time.perf_counter()
            if dry_run and test_text:
                raw_text = clean_transcript(test_text)
                stt_sec = 0.0
            else:
                try:
                    raw_text = transcribe_elevenlabs(audio_for_stt, api_key=app.elevenlabs_key)
                except Exception as exc:
                    if client == "chita":
                        app.events.push(ev_type="state", state="idle", text=f"전사 오류: {exc}", ttl_ms=5000)
                    self._send_json(502, {"ok": False, "error": f"stt_failed: {exc}", "state": "idle", "client": client})
                    return
                stt_sec = time.perf_counter() - t0

            if not raw_text:
                if client == "chita":
                    app.events.push(ev_type="state", state="idle", text="", ttl_ms=3000)
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "client": client,
                        "action": "LOG_ONLY",
                        "tag": "[일반]",
                        "text": "",
                        "reply_hint": "",
                        "state": "idle",
                        "reason": "empty_transcript",
                        "stt_sec": round(stt_sec, 3),
                        "turn_complete": turn_complete,
                        "turn_prob": turn_prob,
                        "turn_ms": turn_ms,
                        "denoise_ms": denoise_ms,
                        "denoise_applied": denoise_applied,
                    },
                )
                return

            held, chunk = app.turn_merger.submit(
                client=client,
                client_label=client_label,
                raw_text=raw_text,
                spk_active=spk_active,
                stt_sec=round(stt_sec, 3),
                denoise_ms=denoise_ms,
                denoise_applied=denoise_applied,
                turn_complete=turn_complete,
                turn_prob=turn_prob,
                turn_ms=turn_ms,
                dry_run=dry_run,
            )
            if held:
                preview_cal = app.calibrator.observe_turn(
                    client=client,
                    text=chunk.raw_text,
                    incomplete_hint=chunk.incomplete_hint,
                    turn_prob=chunk.turn_prob,
                    merged_chunks=chunk.chunks,
                    now_ts=chunk.created_ts,
                    dry_run=True,
                )
                turn_meta = format_turn_log_meta(
                    turn_prob=chunk.turn_prob,
                    turn_hold=chunk.turn_hold,
                    incomplete_hint=chunk.incomplete_hint,
                    hold_sec=chunk.hold_sec,
                    merged_chunks=chunk.chunks,
                    continuation_detected=bool(preview_cal["continuation_detected"]),
                    gap_sec=preview_cal["gap_sec"],  # type: ignore[arg-type]
                    auto_hold_sec=float(preview_cal["auto_hold_sec"]),
                    auto_silence_sec=float(preview_cal["auto_silence_sec"]),
                )
                append_daily_log(
                    app.logs_dir,
                    datetime.now(),
                    f"[{client_label}][HOLD_PENDING] [RAW] raw={chunk.raw_text!r} | {turn_meta}",
                )
                if client == "chita":
                    app.events.push(ev_type="state", state="idle", text="", ttl_ms=3000)
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "client": client,
                        "action": "HOLD_PENDING",
                        "tag": "[일반]",
                        "text": chunk.raw_text,
                        "reply_hint": "",
                        "state": "idle",
                        "delivered": False,
                        "merged_pending": True,
                        "merged_chunks": chunk.chunks,
                        "turn_hold": chunk.turn_hold,
                        "incomplete_hint": chunk.incomplete_hint,
                        "hold_sec": chunk.hold_sec,
                        "continuation_detected": preview_cal["continuation_detected"],
                        "gap_sec": preview_cal["gap_sec"],
                        "auto_hold_sec": preview_cal["auto_hold_sec"],
                        "auto_silence_sec": preview_cal["auto_silence_sec"],
                        "stt_sec": chunk.stt_sec,
                        "dry_run": dry_run,
                        "turn_complete": turn_complete,
                        "turn_prob": turn_prob,
                        "turn_ms": turn_ms,
                        "denoise_ms": denoise_ms,
                        "denoise_applied": denoise_applied,
                    },
                )
                return

            resp_payload = app.finalize_voice_chunk(chunk, dry_run=dry_run)
            self._send_json(200, resp_payload)
            return

    return _Handler


def acquire_single_instance_mutex() -> int | None:
    """Windows Named Mutex로 중복 실행을 방지한다."""
    if os.name != "nt":
        return 1
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.CreateMutexW(None, False, "Local\\ChitaMobileBridge8798")
    last_err = kernel32.GetLastError()
    if last_err == 183:  # ERROR_ALREADY_EXISTS
        if handle:
            kernel32.CloseHandle(handle)
        return None
    return handle


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Chita 모바일 브릿지 서버 (:8798)")
    p.add_argument("--host", default=DEFAULT_HOST)
    p.add_argument("--port", type=int, default=DEFAULT_PORT)
    p.add_argument("--myai-url", default=DEFAULT_MYAI_URL)
    p.add_argument("--myai-model", default=DEFAULT_MYAI_MODEL)
    return p


def main() -> int:
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")
    args = build_parser().parse_args()
    mutex = acquire_single_instance_mutex()
    if mutex is None:
        return 0

    seed_chita_knowledge_files()
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    PID_PATH.write_text(str(os.getpid()), encoding="utf-8")

    elevenlabs_key = load_env_secret("ELEVENLABS_API_KEY")
    orca_bin = find_orca()
    sender = SantaSender(orca_bin=orca_bin, server=TARGET_SERVER, bot_name=TARGET_BOT, logs_dir=LOGS_DIR)
    app = BridgeApp(
        elevenlabs_key=elevenlabs_key,
        myai_url=args.myai_url,
        myai_model=args.myai_model,
        sender=sender,
    )
    app.smart_turn.warmup_async()

    class _Server(ThreadingHTTPServer):
        daemon_threads = True
        allow_reuse_address = True

    srv = _Server((args.host, args.port), make_handler(app))

    def _shutdown(*_args: object) -> None:
        threading.Thread(target=srv.shutdown, daemon=True).start()

    signal.signal(signal.SIGINT, _shutdown)
    signal.signal(signal.SIGTERM, _shutdown)

    try:
        srv.serve_forever()
    finally:
        app.turn_merger.flush_all()
        srv.server_close()
        try:
            if PID_PATH.is_file() and PID_PATH.read_text(encoding="utf-8").strip() == str(os.getpid()):
                PID_PATH.unlink()
        except OSError:
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
