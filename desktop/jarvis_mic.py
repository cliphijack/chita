"""자비스 입구 v1: 빠른 기동(1초) · 실시간 게이지/배지 · Scribe(폴백 Whisper) · my-ai 교정/판단."""

from __future__ import annotations

import argparse
from collections import deque
import ctypes
from ctypes import wintypes
from dataclasses import dataclass
from datetime import datetime
import faulthandler
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import queue
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import traceback
from typing import Callable
import urllib.error
import urllib.parse
import urllib.request
import uuid
import wave
import winsound

import numpy as np


def load_dotenv_into_environ(path: Path) -> None:
    """로컬 .env 파일을 읽어 아직 설정되지 않은 환경변수(os.environ)에 반영한다. 값은 출력하지 않는다."""
    if not path.is_file():
        return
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
        return


load_dotenv_into_environ(Path(__file__).resolve().parent / ".env")

HOTKEY_SEND_ID = 1
HOTKEY_PAUSE_ID = 2
WM_HOTKEY = 0x0312
PM_REMOVE = 0x0001
MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004
MOD_WIN = 0x0008
MOD_NOREPEAT = 0x4000

SAMPLE_RATE = 16000
FRAME_MS = 100
FRAME_SAMPLES = SAMPLE_RATE * FRAME_MS // 1000
FRAME_BYTES = FRAME_SAMPLES * 4

PRE_ROLL_FRAMES = 10         # 1.0초 프리롤 (앞 말 잘림 방지)
TRAILING_SILENCE_FRAMES = 3  # 0.3초 끝말 여백 (끝음절 잘림 방지)
SILENCE_CUT_FRAMES = 13      # 1.3초 침묵 시 문장 분리 (체감 지연 0.7s 단축)
MAX_UTTERANCE_FRAMES = 600   # 최대 60초 단위 분리
MIN_SPEECH_SEC = 0.6         # 0.6초 미만 짧은 잡음/기침 제외
MIN_MANUAL_SPEECH_SEC = 0.3  # F8 수동 플러시 시 최소 길이
CONTEXT_WINDOW_SEC = 30.0    # 호출 발화 시 함께 보낼 직전 맥락 시간
MANUAL_BUFFER_SEC = 180.0    # F8 수동 전송 시 모을 미전송 버퍼 최대 범위

TARGET_SERVER = os.environ.get("JARVIS_ORCA_SERVER", "local").strip()
TARGET_BOT = os.environ.get("JARVIS_ORCA_BOT", "assistant").strip()
DEFAULT_MIC_KEYWORD = os.environ.get("JARVIS_MIC_KEYWORD", "sennheiser profile").strip()
DEFAULT_MODEL = os.environ.get("JARVIS_WHISPER_MODEL", "ghost613/faster-whisper-large-v3-turbo-korean").strip()
DEFAULT_INITIAL_PROMPT = os.environ.get("JARVIS_DEFAULT_INITIAL_PROMPT", "자비스, 전송, 시작").strip()
DEFAULT_SCRIBE_URL = "https://api.elevenlabs.io/v1/speech-to-text"
DEFAULT_SCRIBE_MODEL = "scribe_v2"
DEFAULT_SCRIBE_TIMEOUT = 12.0
MAX_SCRIBE_KEYTERMS = 1000
MAX_SCRIBE_KEYTERM_LEN = 50
MAX_SCRIBE_KEYTERM_WORDS = 5
_SCRIBE_DISALLOWED_CHARS_RE = re.compile(r"[<>{}\[\]\\]")
DEFAULT_MYAI_URL = (os.environ.get("JARVIS_MYAI_URL") or "http://127.0.0.1:11434/api/chat").strip()
DEFAULT_MYAI_MODEL = os.environ.get("JARVIS_MYAI_MODEL", "my-ai:latest").strip()
DEFAULT_MYAI_TIMEOUT = float(os.environ.get("JARVIS_MYAI_TIMEOUT", "8.0") or "8.0")
DEFAULT_REPLY_PORT = int(os.environ.get("JARVIS_REPLY_PORT", "8799") or "8799")
DEFAULT_REPLY_ALLOW_IPS = tuple(
    ip.strip()
    for ip in os.environ.get("JARVIS_REPLY_ALLOW_IPS", "127.0.0.1,::1").split(",")
    if ip.strip()
)
CENTRAL_BRIDGE_URL = (os.environ.get("JARVIS_CENTRAL_BRIDGE_URL") or "http://127.0.0.1:8798").strip().rstrip("/")
DEFAULT_CENTRAL_MEMORY_URL = f"{CENTRAL_BRIDGE_URL}/memory"
DEFAULT_CENTRAL_FEEDBACK_URL = f"{CENTRAL_BRIDGE_URL}/feedback"
DEFAULT_CENTRAL_VOICE_TIMEOUT = 20.0
MAX_STORED_EXAMPLES = 50
INJECTED_EXAMPLES_LIMIT = 12
NO_WINDOW_FLAG = getattr(subprocess, "CREATE_NO_WINDOW", 0)
WAKE_WORDS = ("산타야", "산타", "오르카", "자비스")
_FEEDBACK_LOCK = threading.Lock()
_CENTRAL_CACHE_LOCK = threading.Lock()
_CENTRAL_MEMORY_CACHE: tuple[float, list[str], dict[str, str], list[dict[str, str]]] | None = None
_CENTRAL_CACHE_TTL_SEC = 5.0

_DEFAULT_PUBLIC_TAGS = (
    "[업무]",
    "[개발]",
    "[재무]",
    "[마이크]",
    "[아이디어]",
    "[일반]",
)


def _load_allowed_tags() -> tuple[str, ...]:
    raw = os.environ.get("JARVIS_ALLOWED_TAGS", "").strip()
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
    "- [마이크]: 자비스, 마이크, Scribe, Whisper, 스피커 감지, 배지, 녹음 관련\n"
    "- [아이디어]: 새 기능 구상, 기획, 자동화 아이디어\n"
    "- [일반]: 그 외 일반 질문·지시·메모"
)


def _load_tag_rules_block() -> str:
    custom_raw = os.environ.get("JARVIS_TAG_RULES_PATH", "").strip()
    if custom_raw:
        p = Path(custom_raw)
        if p.is_file():
            try:
                content = p.read_text(encoding="utf-8").strip()
                if content:
                    return content
            except OSError:
                pass
    return _DEFAULT_TAG_RULES


_TAG_ENUM_TEXT = "|".join(f'"{t}"' for t in ALLOWED_TAGS)

BASE_ROUTER_SYSTEM_PROMPT = (
    "너는 한국어 음성 비서 '자비스 모드'의 라우팅·교정·태깅·요약 게이트다.\n"
    "입력으로 [최근 맥락], [스피커 상태], [문장 길이], [방금 전사]가 주어진다.\n"
    "반드시 아래 JSON 형식 한 개만 출력하라:\n"
    '{"action": "SEND_SANTA" | "LOG_ONLY", "tag": ' + _TAG_ENUM_TEXT + ', '
    '"text": "교정/정리된 한국어 문장", "summary": "100자 이상일 때 핵심 1줄(짧으면 빈 문자열)", "reason": "한줄 이유"}\n\n'
    "판단 기준 (기본값은 SEND_SANTA):\n"
    "1. SEND_SANTA (기본): 호출어가 없더라도 오너의 생각, 아이디어, 혼잣말 메모, 질문, 피드백, 작업 지시, 할 일, 확인 요청 등 의미 있는 발화는 전부 SEND_SANTA로 보낸다.\n"
    "2. LOG_ONLY (아주 좁게만 적용): 다음 4가지에 명백히 해당할 때만 LOG_ONLY로 걸러낸다:\n"
    "   - 무음, 기침·웃음·추임새·감탄사('음', '어', '아', '하하')뿐인 소리\n"
    "   - 무슨 뜻인지 알 수 없는 의미 없는 단편 파편\n"
    "   - TV·유튜브·영화·드라마 등 영상 재생 대사(예: '절대 뒤돌아보지 마', 극중 대사·내레이션·뉴스 멘트)\n"
    "   - 비서/작업과 무관한 뚜렷한 외부 전화 통화나 타인과의 잡담\n"
    "3. 스피커 유입 주의: [스피커 상태]에 spk_active=true가 표시된 경우, 스피커에서 영상·음성이 재생 중이었으므로 명시적 호출이나 명확한 작업 지시가 아니라 영상 대사·배경음 같으면 LOG_ONLY로 분류하라.\n\n"
    "태그 분류 규칙:\n"
    + _load_tag_rules_block()
    + "\n\n긴 말 요약 및 정정/취소 규칙:\n"
    "- [문장 길이]가 100자 이상이면 핵심 내용을 30~50자 1줄로 'summary'에 요약하라(100자 미만이면 summary=\"\").\n"
    "- '아니 그게 아니라', '아까 말한 거', '그게 아니고', '정정' 등 수정 표현이 있으면 [최근 맥락] 직전 1~2줄과 합쳐 한 번에 깔끔히 정리해 'text'에 담고 SEND_SANTA로 보내라.\n"
    "- '방금 거 취소', '아까 거 취소', '취소해' 등 취소 표현이면 action=\"LOG_ONLY\", text=\"[취소] <취소 내용>\"으로 처리하라.\n\n"
    "교정 규칙:\n"
    "- 음성 전사 오타나 발음 혼동(예: '연속은'->'전송은', '취타'->'치타')을 아래 용어 사전과 맥락에 맞게 교정하되, 없는 말을 지어내지 마라."
)


def fetch_central_memory(
    memory_url: str = DEFAULT_CENTRAL_MEMORY_URL,
    timeout: float = 1.5,
) -> tuple[list[str], dict[str, str], list[dict[str, str]]] | None:
    """중앙 SSOT(:8798/memory)에서 용어사전·학습예시를 조회하고 로컬 캐시를 동기화한다."""
    global _CENTRAL_MEMORY_CACHE
    now = time.monotonic()
    with _CENTRAL_CACHE_LOCK:
        if _CENTRAL_MEMORY_CACHE is not None and (now - _CENTRAL_MEMORY_CACHE[0]) < _CENTRAL_CACHE_TTL_SEC:
            _, c_terms, c_pairs, c_examples = _CENTRAL_MEMORY_CACHE
            return list(c_terms), dict(c_pairs), list(c_examples)

    try:
        req = urllib.request.Request(memory_url, method="GET", headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
        if not data.get("ok"):
            return None
        g = data.get("glossary") or {}
        terms = [str(t).strip() for t in (g.get("terms") or []) if str(t).strip()]
        raw_pairs = g.get("replacements") or {}
        pairs = {
            str(k).strip(): str(v).strip()
            for k, v in raw_pairs.items()
            if str(k).strip() and str(v).strip()
        }
        examples = [
            ex for ex in (data.get("examples") or [])
            if isinstance(ex, dict) and ex.get("raw") and ex.get("action") in ("SEND_SANTA", "LOG_ONLY")
        ]
        with _CENTRAL_CACHE_LOCK:
            _CENTRAL_MEMORY_CACHE = (now, terms, pairs, examples)

        # 오프라인 폴백용 로컬 캐시 자동 최신화 (오류 시 무시)
        try:
            base_dir = Path(__file__).resolve().parent
            g_text = json.dumps({"terms": terms, "replacements": pairs}, ensure_ascii=False, indent=2) + "\n"
            g_local = base_dir / "glossary.json"
            if not g_local.is_file() or g_local.read_text(encoding="utf-8", errors="ignore") != g_text:
                g_local.write_text(g_text, encoding="utf-8")
            e_text = "\n".join(json.dumps(it, ensure_ascii=False) for it in examples[-MAX_STORED_EXAMPLES:])
            e_text_nl = (e_text + "\n") if e_text else ""
            e_local = base_dir / "router_examples.jsonl"
            if not e_local.is_file() or e_local.read_text(encoding="utf-8", errors="ignore") != e_text_nl:
                e_local.write_text(e_text_nl, encoding="utf-8")
        except OSError:
            pass

        return terms, pairs, examples
    except Exception:
        return None


def load_glossary(glossary_path: Path | None = None) -> tuple[list[str], dict[str, str]]:
    """중앙 :8798/memory 우선 참조 후 오프라인 시 로컬 glossary.json으로 폴백한다."""
    if glossary_path is None:
        central = fetch_central_memory()
        if central is not None:
            return central[0], central[1]

    path = glossary_path or (Path(__file__).resolve().parent / "glossary.json")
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
    """glossary.json의 오타->정답 맵을 결정론적으로 단일 패스 치환한다."""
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
    """중앙 :8798/memory 우선 참조 후 오프라인 시 로컬 router_examples.jsonl에서 최신 N개를 로드한다."""
    if examples_path is None:
        central = fetch_central_memory()
        if central is not None:
            return central[2][-limit:]

    path = examples_path or (Path(__file__).resolve().parent / "router_examples.jsonl")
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
    """glossary.json + router_examples.jsonl을 주입한 my-ai 시스템 프롬프트를 생성한다."""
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
    """산타가 보낸 correction/term/example 피드백을 영구 저장소에 반영한다."""
    global _CENTRAL_MEMORY_CACHE
    g_path = glossary_path or (Path(__file__).resolve().parent / "glossary.json")
    e_path = examples_path or (Path(__file__).resolve().parent / "router_examples.jsonl")
    fb_type = str(data.get("type") or "").strip().lower()
    use_central = glossary_path is None and examples_path is None

    def _sync_central_best_effort() -> None:
        global _CENTRAL_MEMORY_CACHE
        with _CENTRAL_CACHE_LOCK:
            _CENTRAL_MEMORY_CACHE = None
        if not use_central:
            return
        try:
            req = urllib.request.Request(
                DEFAULT_CENTRAL_FEEDBACK_URL,
                data=json.dumps(data, ensure_ascii=False).encode("utf-8"),
                method="POST",
                headers={"Content-Type": "application/json; charset=utf-8"},
            )
            with urllib.request.urlopen(req, timeout=1.5) as resp:
                resp.read()
        except Exception:
            pass

    with _FEEDBACK_LOCK:
        if fb_type == "correction":
            wrong = str(data.get("wrong") or "").strip()
            right = str(data.get("right") or "").strip()
            if not wrong or not right:
                raise ValueError("wrong과 right가 필요합니다.")
            terms, pairs = load_glossary(g_path)
            if pairs.get(wrong) == right:
                _sync_central_best_effort()
                return False, f"이미 등록됨: {wrong}->{right}"
            pairs[wrong] = right
            if right not in terms:
                terms.append(right)
            g_path.write_text(
                json.dumps({"terms": terms, "replacements": pairs}, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            _sync_central_best_effort()
            return True, f"교정 추가: {wrong}->{right}"

        if fb_type == "term":
            term = str(data.get("term") or "").strip()
            if not term:
                raise ValueError("term이 필요합니다.")
            terms, pairs = load_glossary(g_path)
            if term in terms:
                _sync_central_best_effort()
                return False, f"이미 등록된 용어: {term}"
            terms.append(term)
            g_path.write_text(
                json.dumps({"terms": terms, "replacements": pairs}, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            _sync_central_best_effort()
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
                _sync_central_best_effort()
                return False, f"중복 예시 생략: {raw_in}"
            existing.append(entry)
            kept = existing[-MAX_STORED_EXAMPLES:]
            e_path.write_text(
                "\n".join(json.dumps(it, ensure_ascii=False) for it in kept) + "\n",
                encoding="utf-8",
            )
            _sync_central_best_effort()
            return True, f"예시 추가({action} {entry['tag']}): {entry['text']}"

        raise ValueError(f"지원하지 않는 feedback type: {fb_type!r}")


def normalize_tag(tag: str) -> str:
    """my-ai가 반환한 태그를 허용된 '[태그]' 형식으로 정규화한다."""
    t = str(tag or "").strip()
    if not t:
        return "[일반]"
    if not t.startswith("["):
        t = f"[{t}]"
    upper_map = {a.upper(): a for a in ALLOWED_TAGS}
    return upper_map.get(t.upper(), "[일반]")

HALLUCINATION_PHRASES = {
    "시청해주셔서 감사합니다",
    "시청해 주셔서 감사합니다",
    "구독과 좋아요",
    "구독과 좋아요 부탁드립니다",
    "다음 영상에서 만나요",
    "자막 제공",
    "mbc 뉴스",
    "kbs 뉴스",
    "sbs 뉴스",
    "이덕영입니다",
    "감사합니다",
    "고맙습니다",
    "수고하셨습니다",
    "thank you",
    "thanks for watching",
    "bye",
}

SPECIAL_VK = {
    "space": 0x20,
    "tab": 0x09,
    "enter": 0x0D,
    "return": 0x0D,
    "esc": 0x1B,
    "escape": 0x1B,
    "pause": 0x13,
    "insert": 0x2D,
    "delete": 0x2E,
    **{f"f{i}": 0x6F + i for i in range(1, 25)},
}

MODIFIER_MAP = {
    "ctrl": MOD_CONTROL,
    "control": MOD_CONTROL,
    "alt": MOD_ALT,
    "shift": MOD_SHIFT,
    "win": MOD_WIN,
    "super": MOD_WIN,
}

_DLL_DIR_HANDLES: list[object] = []


def register_nvidia_dll_dirs() -> None:
    """가상환경 내 nvidia-* 패키지의 CUDA/cuBLAS/cuDNN DLL 경로를 등록한다."""
    candidates = [
        Path(sys.prefix) / "Lib" / "site-packages" / "nvidia",
        Path(__file__).resolve().parent / ".venv" / "Lib" / "site-packages" / "nvidia",
    ]
    seen: set[str] = set()
    extra_paths: list[str] = []
    for base in candidates:
        if not base.is_dir():
            continue
        for bin_dir in base.glob("*/bin"):
            if not bin_dir.is_dir():
                continue
            resolved = str(bin_dir.resolve())
            if resolved in seen:
                continue
            seen.add(resolved)
            extra_paths.append(resolved)
            if hasattr(os, "add_dll_directory"):
                try:
                    _DLL_DIR_HANDLES.append(os.add_dll_directory(resolved))
                except OSError:
                    pass
    if extra_paths:
        os.environ["PATH"] = os.pathsep.join(extra_paths) + os.pathsep + os.environ.get("PATH", "")


register_nvidia_dll_dirs()


@dataclass
class UtteranceItem:
    ts_mono: float
    time_str: str
    text: str
    sent: bool = False


@dataclass
class RouteDecision:
    action: str
    text: str
    reason: str
    source: str
    tag: str = "[일반]"
    summary: str = ""


def configure_console() -> None:
    """Windows 콘솔 및 pythonw(stdout/stderr=None) 환경을 안전하게 초기화한다."""
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8", errors="replace")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8", errors="replace")
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except OSError:
                pass


class StatusReporter:
    """콘솔 1줄 실시간 게이지 + 이벤트 로그 + logs/debug.log + 플로팅 배지 상태를 통합 관리한다."""

    def __init__(self, logs_dir: Path) -> None:
        self.logs_dir = logs_dir
        self.debug_log_path = logs_dir / "debug.log"
        self.has_console = sys.__stdout__ is not None
        self._lock = threading.Lock()
        self._gauge_len = 0
        self.last_text = "(없음)"
        self.badge_state = "listening"  # paused | muted | listening | speaking | thinking | sending
        self.badge_detail = ""
        self._flash_until = 0.0
        self._reply_text = ""
        self._reply_until = 0.0
        self.speak_replies = False

    def debug(self, msg: str) -> None:
        """비밀키 없이 진단용 debug.log에 타임스탬프와 함께 기록한다."""
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with self._lock:
            try:
                self.logs_dir.mkdir(parents=True, exist_ok=True)
                with self.debug_log_path.open("a", encoding="utf-8") as fh:
                    fh.write(f"[{ts}] {msg}\n")
            except OSError:
                pass

    def _clear_gauge_locked(self) -> None:
        if self.has_console and self._gauge_len > 0:
            sys.stdout.write("\r" + (" " * self._gauge_len) + "\r")
            sys.stdout.flush()
            self._gauge_len = 0

    def print_line(self, msg: str, *, err: bool = False, debug_note: str | None = None) -> None:
        """실시간 게이지 줄을 지우고 이벤트 문장을 깔끔하게 출력한다."""
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with self._lock:
            self._clear_gauge_locked()
            if self.has_console:
                stream = sys.stderr if err else sys.stdout
                print(msg, file=stream, flush=True)
            try:
                self.logs_dir.mkdir(parents=True, exist_ok=True)
                with self.debug_log_path.open("a", encoding="utf-8") as fh:
                    fh.write(f"[{ts}] {debug_note or msg}\n")
            except OSError:
                pass

    def set_badge(self, state: str, detail: str = "", *, flash_sec: float = 0.0) -> None:
        with self._lock:
            self.badge_state = state
            self.badge_detail = detail
            if flash_sec > 0:
                self._flash_until = time.monotonic() + flash_sec

    def get_badge_snapshot(self) -> tuple[str, str]:
        with self._lock:
            if self.badge_state == "sending" and time.monotonic() > self._flash_until:
                self.badge_state = "listening"
                self.badge_detail = ""
            return self.badge_state, self.badge_detail

    def set_reply_bubble(self, text: str, duration_sec: float = 7.0) -> None:
        with self._lock:
            self._reply_text = text.strip()
            self._reply_until = time.monotonic() + duration_sec

    def get_reply_bubble(self) -> str:
        with self._lock:
            if self._reply_text and time.monotonic() <= self._reply_until:
                return self._reply_text
            self._reply_text = ""
            return ""

    def clear_reply_bubble(self) -> None:
        with self._lock:
            self._reply_text = ""
            self._reply_until = 0.0

    def render_gauge(
        self,
        *,
        state_label: str,
        rms: float,
        muted_warn: bool,
        spk_enabled: bool = False,
        spk_peak: float = 0.0,
    ) -> None:
        """콘솔 하단 1줄 실시간 볼륨 막대와 상태를 갱신한다."""
        if not self.has_console:
            return
        level = min(10, max(0, int(round((rms / 0.05) * 10))))
        bar = "#" * level + "." * (10 - level)
        short_recent = self.last_text if len(self.last_text) <= 22 else (self.last_text[:19] + "...")
        warn = " [무음/음소거 확인]" if muted_warn else ""
        if not spk_enabled:
            spk_tag = "SPK OFF"
        elif spk_peak >= 0.015:
            spk_tag = f"SPK ▶{spk_peak:.2f}"
        else:
            spk_tag = f"SPK {spk_peak:.2f}"
        line = f"{state_label} | MIC [{bar}] {rms:.4f}{warn} | {spk_tag} | 최근: {short_recent}"
        with self._lock:
            pad = max(0, self._gauge_len - len(line))
            sys.stdout.write("\r" + line + (" " * pad))
            sys.stdout.flush()
            self._gauge_len = len(line)


class SpeakerMonitor:
    """Windows 기본 재생 장치의 IAudioMeterInformation 피크를 0% CPU 수준으로 백그라운드 감시한다."""

    def __init__(self, reporter: StatusReporter | None = None, poll_sec: float = 0.05) -> None:
        self.reporter = reporter
        self.poll_sec = poll_sec
        self.enabled = False
        self.device_name = ""
        self._lock = threading.Lock()
        self._latest_peak = 0.0
        self._interval_max_peak = 0.0
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    def _bind_meter(self):
        from comtypes import CLSCTX_ALL
        from pycaw.pycaw import AudioUtilities, IAudioMeterInformation

        dev = AudioUtilities.GetSpeakers()
        raw_dev = getattr(dev, "_dev", dev)
        iface = raw_dev.Activate(IAudioMeterInformation._iid_, CLSCTX_ALL, None)
        # QueryInterface로 COM 참조 카운트를 정상 증가시켜 GC 시 use-after-free 크래시 방지
        meter = iface.QueryInterface(IAudioMeterInformation)
        name = str(getattr(dev, "FriendlyName", "") or "Default Speakers")
        return meter, name

    def start(self) -> bool:
        ready = threading.Event()

        def _loop() -> None:
            from comtypes import CoInitialize, CoUninitialize

            CoInitialize()
            meter = None
            last_bind_ts = 0.0
            try:
                try:
                    meter, name = self._bind_meter()
                    last_bind_ts = time.monotonic()
                    self.device_name = name
                    self.enabled = True
                    if self.reporter:
                        self.reporter.debug(f"[SPK] 출력 감지 활성화: {name}")
                except Exception as exc:
                    self.enabled = False
                    if self.reporter:
                        self.reporter.debug(f"[SPK] 출력 감지 비활성 폴백({exc})")
                    ready.set()
                    return

                ready.set()
                while not self._stop_event.is_set():
                    now = time.monotonic()
                    if meter is None and (now - last_bind_ts >= 2.0):
                        try:
                            meter, name = self._bind_meter()
                            self.device_name = name
                            last_bind_ts = now
                        except Exception:
                            last_bind_ts = now
                    try:
                        val = float(meter.GetPeakValue()) if meter is not None else 0.0
                    except Exception:
                        meter = None
                        val = 0.0
                    with self._lock:
                        self._latest_peak = val
                        if val > self._interval_max_peak:
                            self._interval_max_peak = val
                    time.sleep(self.poll_sec)
            except Exception:
                if self.reporter:
                    self.reporter.debug(f"[SPK] 스레드 예외:\n{traceback.format_exc()}")
            finally:
                meter = None
                try:
                    CoUninitialize()
                except Exception:
                    pass

        self._stop_event.clear()
        self._thread = threading.Thread(target=_loop, name="SpeakerMonitor", daemon=True)
        self._thread.start()
        ready.wait(timeout=2.0)
        return self.enabled

    def consume_interval_peak(self) -> float:
        """직전 주기(100ms) 동안 관측된 최대 스피커 출력 피크를 반환하고 리셋한다."""
        with self._lock:
            peak = max(self._latest_peak, self._interval_max_peak)
            self._interval_max_peak = self._latest_peak
            return peak

    def current_peak(self) -> float:
        with self._lock:
            return self._latest_peak

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=1.5)


class FloatingStatusBadge:
    """투명 치타 속기사 플로팅 캐릭터 + 상태 애니메이션 + 7초 자동숨김 말풍선 + 우클릭 메뉴."""

    TRANSPARENT_KEY = "#010203"
    COLORS = {
        "paused": ("● 대기", "#9CA3AF"),
        "muted": ("● 무음확인", "#F59E0B"),
        "listening": ("● 듣는 중", "#34D399"),
        "speaking": ("● 말 감지", "#10B981"),
        "thinking": ("… 생각 중", "#FBBF24"),
        "sending": ("● 전송!", "#3B82F6"),
    }

    def __init__(
        self,
        reporter: StatusReporter,
        *,
        on_toggle_pause: threading.Event | None = None,
        on_quit: threading.Event | None = None,
    ) -> None:
        self.reporter = reporter
        self.on_toggle_pause = on_toggle_pause
        self.on_quit = on_quit
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._root = None

    def _open_logs(self) -> None:
        today_log = self.reporter.logs_dir / f"{datetime.now():%Y-%m-%d}.txt"
        target = today_log if today_log.is_file() else self.reporter.logs_dir
        try:
            self.reporter.logs_dir.mkdir(parents=True, exist_ok=True)
            os.startfile(str(target))
        except Exception as exc:
            self.reporter.debug(f"[UI] 로그 열기 실패: {exc}")

    def start(self) -> bool:
        ready_ev = threading.Event()
        started_ok = [False]
        mascots_dir = Path(__file__).resolve().parent / "mascots"
        sprite_path = mascots_dir / "cheetah_tk.png"
        paused_sprite_path = mascots_dir / "cheetah_tk_paused.png"

        def _ui_main() -> None:
            try:
                import math
                import tkinter as tk

                root = tk.Tk()
                self._root = root
                root.overrideredirect(True)
                root.attributes("-topmost", True)
                use_sprite = sprite_path.is_file()

                if use_sprite:
                    root.configure(bg=self.TRANSPARENT_KEY)
                    try:
                        root.attributes("-transparentcolor", self.TRANSPARENT_KEY)
                    except tk.TclError:
                        use_sprite = False

                canvas = None
                img_normal = None
                img_paused = None
                img_item = None
                dot_item = None
                think_pill = None
                think_txt = None
                lbl = None
                cw, ch = 140, 144

                if use_sprite:
                    img_normal = tk.PhotoImage(file=str(sprite_path))
                    img_paused = (
                        tk.PhotoImage(file=str(paused_sprite_path))
                        if paused_sprite_path.is_file()
                        else img_normal
                    )
                    canvas = tk.Canvas(
                        root,
                        width=cw,
                        height=ch,
                        bg=self.TRANSPARENT_KEY,
                        highlightthickness=0,
                        bd=0,
                    )
                    canvas.pack()
                    base_cx, base_cy = cw // 2, 78
                    img_item = canvas.create_image(base_cx, base_cy, image=img_normal)
                    dot_item = canvas.create_oval(
                        cw - 24, ch - 26, cw - 12, ch - 14,
                        fill="#34D399", outline="#111827", width=2,
                    )
                    think_pill = canvas.create_oval(
                        cw // 2 - 18, 4, cw // 2 + 18, 24,
                        fill="#1E293B", outline="#FBBF24", width=2, state="hidden",
                    )
                    think_txt = canvas.create_text(
                        cw // 2, 14, text="…", fill="#FBBF24",
                        font=("Malgun Gothic", 10, "bold"), state="hidden",
                    )
                    widget_for_bind = canvas
                    win_w, win_h = cw, ch
                else:
                    try:
                        root.attributes("-alpha", 0.88)
                    except tk.TclError:
                        pass
                    root.configure(bg="#111827")
                    lbl = tk.Label(
                        root, text="● 듣는 중", fg="#22C55E", bg="#111827",
                        font=("Malgun Gothic", 9, "bold"), padx=10, pady=4,
                    )
                    lbl.pack()
                    root.update_idletasks()
                    widget_for_bind = lbl
                    win_w = root.winfo_reqwidth() + 24
                    win_h = root.winfo_reqheight()

                sw = root.winfo_screenwidth()
                sh = root.winfo_screenheight()
                root.geometry(f"+{max(10, sw - win_w - 22)}+{max(10, sh - win_h - 54)}")

                # 둥근 말풍선 Toplevel (캐릭터 왼쪽/위에 6~8초 표시 후 자동 숨김)
                bubble = tk.Toplevel(root)
                bubble.overrideredirect(True)
                bubble.attributes("-topmost", True)
                bubble.configure(bg=self.TRANSPARENT_KEY)
                try:
                    bubble.attributes("-transparentcolor", self.TRANSPARENT_KEY)
                except tk.TclError:
                    bubble.configure(bg="#1E293B")
                b_canvas = tk.Canvas(
                    bubble, width=250, height=70,
                    bg=self.TRANSPARENT_KEY, highlightthickness=0, bd=0,
                )
                b_canvas.pack()
                bubble.withdraw()
                last_bubble_state = {"text": "", "visible": False}

                def _draw_rounded_bubble(msg_text: str) -> tuple[int, int]:
                    b_canvas.delete("all")
                    tmp_id = b_canvas.create_text(
                        0, 0, text=msg_text, width=210,
                        font=("Malgun Gothic", 9, "bold"), anchor="nw",
                    )
                    bbox = b_canvas.bbox(tmp_id) or (0, 0, 120, 20)
                    b_canvas.delete(tmp_id)
                    tw = max(70, bbox[2] - bbox[0])
                    th = max(20, bbox[3] - bbox[1])
                    bw = tw + 24
                    bh = th + 18
                    tail_w = 10
                    total_w = bw + tail_w + 2
                    total_h = bh + 4
                    b_canvas.config(width=total_w, height=total_h)
                    r = 12
                    x0, y0, x1, y1 = 2, 2, bw, bh
                    pts = [
                        x0 + r, y0, x1 - r, y0, x1, y0, x1, y0 + r,
                        x1, y1 - r, x1, y1, x1 - r, y1, x0 + r, y1,
                        x0, y1, x0, y1 - r, x0, y0 + r, x0, y0,
                    ]
                    b_canvas.create_polygon(
                        pts, smooth=True, fill="#1E293B", outline="#38BDF8", width=2,
                    )
                    # 치타 쪽 꼬리 삼각형
                    cy_tail = min(y1 - 10, max(y0 + 12, bh // 2))
                    b_canvas.create_polygon(
                        x1 - 1, cy_tail - 6, x1 + tail_w, cy_tail, x1 - 1, cy_tail + 6,
                        fill="#1E293B", outline="#38BDF8", width=2,
                    )
                    b_canvas.create_line(x1 - 1, cy_tail - 5, x1 - 1, cy_tail + 5, fill="#1E293B", width=3)
                    b_canvas.create_text(
                        x0 + 12, y0 + 9, text=msg_text, width=210,
                        fill="#F8FAFC", font=("Malgun Gothic", 9, "bold"), anchor="nw",
                    )
                    return total_w, total_h

                def _place_bubble(bw: int, bh: int) -> None:
                    rx = root.winfo_x()
                    ry = root.winfo_y()
                    bx = rx - bw - 4
                    if bx < 8:
                        bx = rx + win_w + 4
                    by = max(8, ry + 18)
                    bubble.geometry(f"+{bx}+{by}")

                drag = {"x": 0, "y": 0}

                def _start_move(ev) -> None:
                    drag["x"] = ev.x
                    drag["y"] = ev.y

                def _do_move(ev) -> None:
                    nx = root.winfo_x() + (ev.x - drag["x"])
                    ny = root.winfo_y() + (ev.y - drag["y"])
                    root.geometry(f"+{nx}+{ny}")
                    if last_bubble_state["visible"]:
                        _place_bubble(b_canvas.winfo_reqwidth(), b_canvas.winfo_reqheight())

                menu = tk.Menu(root, tearoff=0)

                def _toggle_pause() -> None:
                    if self.on_toggle_pause is not None:
                        self.on_toggle_pause.set()

                def _quit() -> None:
                    if self.on_quit is not None:
                        self.on_quit.set()

                menu.add_command(label="일시정지", command=_toggle_pause)
                menu.add_command(label="로그 열기", command=self._open_logs)
                menu.add_separator()
                menu.add_command(label="종료", command=_quit)

                def _show_menu(ev) -> None:
                    cur_state, _ = self.reporter.get_badge_snapshot()
                    menu.entryconfigure(
                        0, label="청취 재개" if cur_state == "paused" else "일시정지"
                    )
                    try:
                        menu.tk_popup(ev.x_root, ev.y_root)
                    finally:
                        menu.grab_release()

                widget_for_bind.bind("<Button-1>", _start_move)
                widget_for_bind.bind("<B1-Motion>", _do_move)
                widget_for_bind.bind("<Button-3>", _show_menu)

                def _refresh() -> None:
                    if self._stop_event.is_set():
                        try:
                            bubble.destroy()
                        except Exception:
                            pass
                        root.destroy()
                        return

                    now_t = time.monotonic()
                    state, detail = self.reporter.get_badge_snapshot()
                    _, color = self.COLORS.get(state, ("● 듣는 중", "#34D399"))

                    if use_sprite and canvas is not None:
                        dx, dy = 0.0, 0.0
                        cur_img = img_paused if state == "paused" else img_normal
                        if state == "paused":
                            dy = math.sin(now_t * 1.4) * 2.0
                        elif state == "listening":
                            dy = math.sin(now_t * 2.1) * 2.5
                        elif state == "muted":
                            dy = math.sin(now_t * 1.8) * 1.5
                        elif state == "speaking":
                            dy = -abs(math.sin(now_t * 7.5)) * 4.5
                        elif state == "thinking":
                            dx = math.sin(now_t * 8.0) * 5.0
                        elif state == "sending":
                            dy = -abs(math.sin(now_t * 10.0)) * 11.0

                        canvas.itemconfigure(img_item, image=cur_img)
                        canvas.coords(img_item, cw // 2 + dx, 78 + dy)
                        canvas.itemconfigure(dot_item, fill=color)
                        if state == "thinking":
                            canvas.itemconfigure(think_pill, state="normal")
                            canvas.itemconfigure(think_txt, state="normal")
                            canvas.coords(think_pill, cw // 2 - 18 + dx, 4, cw // 2 + 18 + dx, 24)
                            canvas.coords(think_txt, cw // 2 + dx, 14)
                        else:
                            canvas.itemconfigure(think_pill, state="hidden")
                            canvas.itemconfigure(think_txt, state="hidden")
                    elif lbl is not None:
                        base_txt, _ = self.COLORS.get(state, ("● 듣는 중", "#22C55E"))
                        txt = f"{base_txt} {detail}".strip() if detail else base_txt
                        lbl.config(text=txt, fg=color)

                    reply_msg = self.reporter.get_reply_bubble()
                    if reply_msg:
                        if reply_msg != last_bubble_state["text"] or not last_bubble_state["visible"]:
                            bw, bh = _draw_rounded_bubble(reply_msg)
                            _place_bubble(bw, bh)
                            bubble.deiconify()
                            last_bubble_state["text"] = reply_msg
                            last_bubble_state["visible"] = True
                    elif last_bubble_state["visible"]:
                        bubble.withdraw()
                        last_bubble_state["visible"] = False
                        last_bubble_state["text"] = ""

                    root.after(60, _refresh)

                started_ok[0] = True
                ready_ev.set()
                root.after(60, _refresh)
                root.mainloop()
            except Exception as exc:
                self.reporter.debug(f"[UI] 플로팅 배지 비활성화({exc})\n{traceback.format_exc()}")
                ready_ev.set()

        self._thread = threading.Thread(target=_ui_main, name="StatusBadgeUI", daemon=True)
        self._thread.start()
        ready_ev.wait(timeout=2.5)
        return started_ok[0]

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=1.5)


class _DwmMargins(ctypes.Structure):
    _fields_ = [
        ("cxLeftWidth", ctypes.c_int),
        ("cxRightWidth", ctypes.c_int),
        ("cyTopHeight", ctypes.c_int),
        ("cyBottomHeight", ctypes.c_int),
    ]


def _get_work_area() -> tuple[int, int, int, int]:
    """작업 표시줄을 제외한 주 모니터 작업 영역 (left, top, right, bottom)을 반환한다."""
    rect = wintypes.RECT()
    spi_getworkarea = 0x0030
    if ctypes.windll.user32.SystemParametersInfoW(spi_getworkarea, 0, ctypes.byref(rect), 0):
        return rect.left, rect.top, rect.right, rect.bottom
    sw = ctypes.windll.user32.GetSystemMetrics(0) or 1920
    sh = ctypes.windll.user32.GetSystemMetrics(1) or 1080
    return 0, 0, sw, sh


def _map_badge_to_svg(badge_state: str) -> tuple[str, bool]:
    """StatusReporter 상태를 5개 SVG 상태(idle/listen/think/sent/paused)와 무음 경고로 매핑한다."""
    if badge_state == "paused":
        return "paused", False
    if badge_state == "speaking":
        return "listen", False
    if badge_state == "thinking":
        return "think", False
    if badge_state == "sending":
        return "sent", False
    if badge_state == "muted":
        return "idle", True
    return "idle", False


class SvgMascotWidget:
    """pywebview + DWM per-pixel alpha 기반 3/4 바이닐 SVG 치타 위젯 (메인 스레드 실행)."""

    WIN_W = 540
    WIN_H = 276
    SIDE_SHIFT_PX = 300  # (14 + 294 + 6) - 14: 방향 전환 시 치타 화면 좌표 유지
    VALID_FONT_SIZES = (12, 14, 17, 20)

    def __init__(
        self,
        reporter: StatusReporter,
        *,
        on_toggle_pause: threading.Event | None = None,
        on_quit: threading.Event | None = None,
        settings_path: Path | None = None,
    ) -> None:
        self.reporter = reporter
        self.on_toggle_pause = on_toggle_pause
        self.on_quit = on_quit
        base_dir = Path(__file__).resolve().parent
        self.html_path = base_dir / "mascots" / "cheetah_widget.html"
        self.settings_path = settings_path or (base_dir / "widget_settings.json")
        self._window = None
        self._loaded_ev = threading.Event()
        self._closed_ev = threading.Event()
        self._side = "left"
        self._font_px = self._load_font_px()
        self._last_sent: tuple[str, str, bool, str, int] | None = None

    def _load_font_px(self) -> int:
        try:
            if self.settings_path.is_file():
                data = json.loads(self.settings_path.read_text(encoding="utf-8"))
                px = int(data.get("bubble_font_px", 14))
                if px in self.VALID_FONT_SIZES:
                    return px
        except Exception:
            pass
        return 14

    def set_font_px(self, px: int) -> int:
        try:
            val = int(px)
        except Exception:
            val = 14
        if val not in self.VALID_FONT_SIZES:
            val = 14
        self._font_px = val
        try:
            existing: dict[str, object] = {}
            if self.settings_path.is_file():
                try:
                    existing = json.loads(self.settings_path.read_text(encoding="utf-8")) or {}
                except Exception:
                    existing = {}
            existing["bubble_font_px"] = val
            self.settings_path.write_text(
                json.dumps(existing, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except Exception as exc:
            self.reporter.debug(f"[UI] 폰트 설정 저장 실패: {exc}")
        self.sync_once(force=True)
        return val

    @classmethod
    def is_available(cls) -> bool:
        html_file = Path(__file__).resolve().parent / "mascots" / "cheetah_widget.html"
        if not html_file.is_file():
            return False
        try:
            import webview  # noqa: F401
            return True
        except Exception:
            return False

    def _open_logs(self) -> None:
        today_log = self.reporter.logs_dir / f"{datetime.now():%Y-%m-%d}.txt"
        target = today_log if today_log.is_file() else self.reporter.logs_dir
        try:
            self.reporter.logs_dir.mkdir(parents=True, exist_ok=True)
            os.startfile(str(target))
        except Exception as exc:
            self.reporter.debug(f"[UI] 로그 열기 실패: {exc}")

    def _apply_dwm_transparency(self) -> None:
        win = self._window
        if win is None or getattr(win, "native", None) is None:
            return
        try:
            import clr
            clr.AddReference("System.Drawing")
            import System.Drawing as Drawing
            from System import Action

            def _configure_form() -> None:
                form = win.native
                form.ShowInTaskbar = False
                form.TopMost = True
                form.BackColor = Drawing.Color.Black
                hwnd = int(form.Handle.ToInt64())
                dwmapi = ctypes.WinDLL("dwmapi", use_last_error=True)
                dwmapi.DwmExtendFrameIntoClientArea.argtypes = [
                    wintypes.HWND,
                    ctypes.POINTER(_DwmMargins),
                ]
                dwmapi.DwmExtendFrameIntoClientArea.restype = ctypes.c_long
                margins = _DwmMargins(-1, -1, -1, -1)
                hr = dwmapi.DwmExtendFrameIntoClientArea(hwnd, ctypes.byref(margins))
                self.reporter.debug(f"[UI] SVG 위젯 DWM 알파 적용 (hr={hr})")

            win.native.Invoke(Action(_configure_form))
        except Exception as exc:
            self.reporter.debug(f"[UI] DWM 알파 설정 실패: {exc}")

    def _update_side_from_position(self) -> None:
        """화면 가장자리에 맞춰 말풍선 방향(오른쪽 끝=left, 왼쪽 끝=right)을 안쪽으로 전환한다."""
        win = self._window
        if win is None or not self._loaded_ev.is_set() or self._closed_ev.is_set():
            return
        # 마우스 왼쪽 버튼을 누른 채 드래그 중일 때는 창을 이동하지 않는다.
        if ctypes.windll.user32.GetAsyncKeyState(0x01) & 0x8000:
            return
        try:
            wx = int(win.x)
            wy = int(win.y)
        except Exception:
            return

        work_l, work_t, work_r, work_b = _get_work_area()
        mid_x = (work_l + work_r) / 2.0
        cheetah_left = wx + (314 if self._side == "left" else 14)
        cheetah_cx = cheetah_left + 106

        new_side = self._side
        new_x = wx
        if self._side == "left" and (cheetah_cx < mid_x - 40 or wx < work_l + 6):
            new_side = "right"
            new_x = max(work_l + 6, min(work_r - self.WIN_W - 6, wx + self.SIDE_SHIFT_PX))
        elif self._side == "right" and (cheetah_cx > mid_x + 40 or wx + self.WIN_W > work_r - 6):
            new_side = "left"
            new_x = max(work_l + 6, min(work_r - self.WIN_W - 6, wx - self.SIDE_SHIFT_PX))

        clamped_y = max(work_t + 6, min(work_b - self.WIN_H - 6, wy))
        if new_side != self._side:
            self._side = new_side
            try:
                win.move(new_x, clamped_y)
            except Exception:
                pass

    def sync_once(self, *, force: bool = False) -> None:
        if self._window is None or not self._loaded_ev.is_set() or self._closed_ev.is_set():
            return
        self._update_side_from_position()
        badge_state, _ = self.reporter.get_badge_snapshot()
        svg_state, is_muted = _map_badge_to_svg(badge_state)
        bubble_txt = self.reporter.get_reply_bubble()
        cur = (svg_state, bubble_txt, is_muted, self._side, self._font_px)
        if not force and cur == self._last_sent:
            return
        self._last_sent = cur
        js = (
            f"window.setWidgetState("
            f"{json.dumps(svg_state, ensure_ascii=False)}, "
            f"{json.dumps(bubble_txt, ensure_ascii=False)}, "
            f"{'true' if is_muted else 'false'}, "
            f"{json.dumps(self._side)}, "
            f"{int(self._font_px)});"
        )
        try:
            self._window.evaluate_js(js)
        except Exception:
            pass

    def close(self) -> None:
        if self._window is None or self._closed_ev.is_set():
            return
        self._closed_ev.set()
        try:
            self._window.destroy()
        except Exception:
            pass

    def run_blocking(self) -> None:
        """메인 스레드에서 pywebview 창을 생성·실행한다."""
        import webview

        widget_self = self

        class _JsApi:
            def toggle_pause(self) -> None:
                if widget_self.on_toggle_pause is not None:
                    widget_self.on_toggle_pause.set()

            def open_logs(self) -> None:
                widget_self._open_logs()

            def quit_app(self) -> None:
                if widget_self.on_quit is not None:
                    widget_self.on_quit.set()

            def dismiss_bubble(self) -> None:
                widget_self.reporter.clear_reply_bubble()

            def sync_side(self) -> None:
                widget_self.sync_once(force=True)

            def set_font_size(self, px: int) -> int:
                return widget_self.set_font_px(px)

        work_l, work_t, work_r, work_b = _get_work_area()
        pos_x = max(work_l + 6, work_r - self.WIN_W - 14)
        pos_y = max(work_t + 6, work_b - self.WIN_H - 12)
        html_src = self.html_path.read_text(encoding="utf-8")

        win = webview.create_window(
            "JarvisMic",
            html=html_src,
            x=pos_x,
            y=pos_y,
            width=self.WIN_W,
            height=self.WIN_H,
            resizable=False,
            frameless=True,
            easy_drag=False,
            on_top=True,
            transparent=True,
            js_api=_JsApi(),
        )
        self._window = win

        def _on_loaded() -> None:
            self._apply_dwm_transparency()
            self._loaded_ev.set()
            self.sync_once(force=True)

        def _on_closed() -> None:
            self._closed_ev.set()
            if self.on_quit is not None:
                self.on_quit.set()

        win.events.loaded += _on_loaded
        win.events.closed += _on_closed
        webview.start()


def load_env_secret(key_name: str, env_path: Path | None = None) -> str:
    """환경변수 또는 로컬 .env 파일에서 API 키를 읽는다. 절대 출력하지 않는다."""
    env_val = os.environ.get(key_name, "").strip()
    if env_val:
        return env_val

    path = env_path or (Path(__file__).resolve().parent / ".env")
    if not path.is_file():
        return ""

    for raw in path.read_text(encoding="utf-8-sig", errors="ignore").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        if k.strip() == key_name:
            return v.strip().strip('"').strip("'")
    return ""


def parse_hotkey(spec: str) -> tuple[int, int, str]:
    """'f8' 또는 'ctrl+alt+space' 같은 단축키 문자열을 Win32 (modifiers, vk, label)로 변환한다."""
    parts = [p.strip().lower() for p in spec.split("+") if p.strip()]
    if not parts:
        raise ValueError(f"잘못된 단축키 형식: {spec!r}")

    mods = MOD_NOREPEAT
    key_token: str | None = None
    for part in parts:
        if part in MODIFIER_MAP:
            mods |= MODIFIER_MAP[part]
        elif key_token is None:
            key_token = part
        else:
            raise ValueError(f"단축키에는 일반 키가 하나만 필요합니다: {spec!r}")

    if key_token is None:
        raise ValueError(f"단축키의 기본 키가 없습니다: {spec!r}")

    if key_token in SPECIAL_VK:
        vk = SPECIAL_VK[key_token]
    elif len(key_token) == 1 and key_token.isalnum():
        vk = ord(key_token.upper())
    else:
        raise ValueError(f"지원하지 않는 키 이름입니다: {key_token!r}")

    label = "+".join(p.upper() if len(p) <= 3 else p.capitalize() for p in parts)
    return mods, vk, label


def find_executable(names: list[str], fallbacks: list[Path]) -> str:
    """PATH 또는 알려진 경로에서 실행 파일을 찾는다."""
    for name in names:
        found = shutil.which(name)
        if found:
            return found
    for path in fallbacks:
        if path.is_file():
            return str(path)
    raise FileNotFoundError(f"실행 파일을 찾을 수 없습니다: {', '.join(names)}")


def find_ffmpeg() -> str:
    """ffmpeg 실행 파일 경로를 반환한다."""
    winget_glob = list(
        Path.home().glob(
            "AppData/Local/Microsoft/WinGet/Packages/Gyan.FFmpeg*/ffmpeg-*/bin/ffmpeg.exe"
        )
    )
    return find_executable(["ffmpeg.exe", "ffmpeg"], winget_glob)


def find_orca() -> str:
    """Windows에서 cmd 래퍼 대신 orca.exe를 우선 찾아 반환한다."""
    return find_executable(
        ["orca.exe", "orca"],
        [Path.home() / "AppData/Local/Programs/orca/resources/bin/orca.exe"],
    )


def list_dshow_audio_devices(ffmpeg_bin: str) -> list[tuple[str, str | None]]:
    """ffmpeg DirectShow 오디오 입력 장치 목록(표시명, Alternative name)을 반환한다."""
    proc = subprocess.run(
        [ffmpeg_bin, "-hide_banner", "-list_devices", "true", "-f", "dshow", "-i", "dummy"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=10,
        creationflags=NO_WINDOW_FLAG,
    )
    output = (proc.stderr or "") + "\n" + (proc.stdout or "")
    devices: list[tuple[str, str | None]] = []
    pending_audio: str | None = None

    device_re = re.compile(r'\]\s+"(.+?)"\s+\(([^)]+)\)\s*$')
    alt_re = re.compile(r'\]\s+Alternative name\s+"(.+?)"\s*$')

    for raw_line in output.splitlines():
        line = raw_line.strip()
        alt_match = alt_re.search(line)
        if alt_match and pending_audio is not None:
            devices[-1] = (pending_audio, alt_match.group(1))
            pending_audio = None
            continue

        pending_audio = None
        dev_match = device_re.search(line)
        if dev_match and dev_match.group(2).strip().lower() == "audio":
            name = dev_match.group(1)
            devices.append((name, None))
            pending_audio = name

    return devices


def resolve_mic_device(ffmpeg_bin: str, requested: str | None) -> tuple[str, str]:
    """사용할 DirectShow 오디오 장치의 (표시명, ffmpeg 입력명)을 반환한다."""
    devices = list_dshow_audio_devices(ffmpeg_bin)
    if requested:
        req_lower = requested.lower()
        for friendly, alt in devices:
            if req_lower in friendly.lower() or (alt and req_lower == alt.lower()):
                return friendly, (alt or friendly)
        return requested, requested

    for friendly, alt in devices:
        if DEFAULT_MIC_KEYWORD in friendly.lower():
            return friendly, (alt or friendly)

    available = ", ".join(name for name, _ in devices) or "(없음)"
    raise RuntimeError(
        f"'{DEFAULT_MIC_KEYWORD}' 마이크를 찾지 못했습니다. 감지된 오디오 장치: {available}"
    )


def beep(freq: int, duration_ms: int) -> None:
    """상태 알림 비프음을 1회 재생한다."""
    try:
        winsound.Beep(freq, duration_ms)
    except RuntimeError:
        try:
            winsound.MessageBeep(winsound.MB_OK)
        except RuntimeError:
            pass


def decode_audio_f32le(ffmpeg_bin: str, audio_path: Path) -> np.ndarray:
    """av 라이브러리를 거치지 않고 ffmpeg f32le 파이프로 16kHz 모노 float32 numpy 배열을 디코딩한다."""
    cmd = [
        ffmpeg_bin,
        "-hide_banner",
        "-loglevel",
        "error",
        "-i",
        str(audio_path),
        "-f",
        "f32le",
        "-acodec",
        "pcm_f32le",
        "-ar",
        str(SAMPLE_RATE),
        "-ac",
        "1",
        "pipe:1",
    ]
    proc = subprocess.run(cmd, capture_output=True, timeout=30, creationflags=NO_WINDOW_FLAG)
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"오디오 디코딩 실패: {err}")
    if not proc.stdout:
        return np.zeros(0, dtype=np.float32)
    return np.frombuffer(proc.stdout, dtype=np.float32).copy()


def clean_transcript(text: str) -> str:
    """무의미한 짧은 문장 및 Whisper 환각 문구를 걸러낸다."""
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
    """무음 구간을 외부 유료 STT API로 보내지 않기 위한 에너지 검사."""
    if audio.size < int(SAMPLE_RATE * 0.25):
        return False
    rms = float(np.sqrt(np.mean(audio * audio)))
    peak = float(np.max(np.abs(audio)))
    return rms >= 0.0025 and peak >= 0.010


def float32_to_wav_bytes(audio: np.ndarray) -> bytes:
    """float32 16kHz 모노 배열을 메모리 내 PCM16 WAV 바이트로 인코딩한다."""
    pcm16 = (np.clip(audio, -1.0, 1.0) * 32767.0).astype("<i2")
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(SAMPLE_RATE)
        wf.writeframes(pcm16.tobytes())
    return buf.getvalue()


def prepare_scribe_keyterms(
    terms: list[str] | None = None,
    *,
    enabled: bool | None = None,
    max_terms: int = MAX_SCRIBE_KEYTERMS,
    glossary_path: Path | None = None,
) -> list[str]:
    """ElevenLabs Scribe v2 keyterms 규격(중복·공백·금지문자 제거, 최대 1000개/50자/5단어)으로 정제한다."""
    if enabled is None:
        raw_flag = os.environ.get("ENABLE_SCRIBE_KEYTERMS", "1").strip().lower()
        is_enabled = raw_flag in ("1", "true", "yes", "on")
    else:
        is_enabled = enabled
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


def _build_scribe_multipart_body(
    wav_bytes: bytes,
    *,
    model_id: str,
    language: str,
    keyterms: list[str] | None = None,
    boundary: str | None = None,
) -> tuple[bytes, str]:
    bnd = boundary or f"----JarvisMicBoundary{uuid.uuid4().hex}"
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
    """ElevenLabs Scribe API로 VAD 음성 구간을 전사한다(keyterms + 4xx 무중단 폴백)."""
    if not api_key:
        raise RuntimeError("ELEVENLABS_API_KEY 없음")
    if not audio_has_energy(audio):
        return ""

    wav_bytes = float32_to_wav_bytes(audio)
    active_keyterms = prepare_scribe_keyterms() if keyterms is None else prepare_scribe_keyterms(keyterms, enabled=True)

    def _send(use_terms: list[str]) -> str:
        body, boundary = _build_scribe_multipart_body(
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
                raise RuntimeError(f"HTTP {exc2.code}") from None
            except urllib.error.URLError as exc2:
                raise RuntimeError(f"네트워크 오류({exc2.reason})") from None
        else:
            raise RuntimeError(f"HTTP {exc.code}") from None
    except urllib.error.URLError as exc:
        raise RuntimeError(f"네트워크 오류({exc.reason})") from None

    data = json.loads(raw)
    return clean_transcript(str(data.get("text") or ""))


def load_whisper_model(
    model_name: str,
    *,
    whisper_device: str,
    compute_type: str,
    language: str,
    initial_prompt: str,
    reporter: StatusReporter | None = None,
):
    """로컬 폴백용 Whisper 모델을 로드한다(auto: cuda int8_float16 우선 -> cpu int8 폴백)."""
    from faster_whisper import WhisperModel

    if whisper_device == "auto":
        attempts = [("cuda", "int8_float16"), ("cpu", "int8")]
    elif whisper_device == "cuda":
        attempts = [("cuda", "int8_float16" if compute_type == "auto" else compute_type)]
    else:
        attempts = [("cpu", "int8" if compute_type == "auto" else compute_type)]

    last_exc: Exception | None = None
    for dev, ctype in attempts:
        try:
            msg = f"[준비] 로컬 Whisper 폴백 모델 로딩 중 ({model_name}, {dev}, {ctype})..."
            if reporter:
                reporter.print_line(msg)
            else:
                print(msg, flush=True)
            model = WhisperModel(model_name, device=dev, compute_type=ctype)
            warmup = np.zeros(SAMPLE_RATE // 2, dtype=np.float32)
            segs, _ = model.transcribe(
                warmup,
                language=language,
                vad_filter=False,
                initial_prompt=initial_prompt or None,
            )
            list(segs)
            return model, dev, ctype
        except Exception as exc:
            last_exc = exc
            if dev == "cuda" and len(attempts) > 1:
                warn = f"[경고] CUDA 초기화/추론 실패({exc}), CPU(int8) 모드로 자동 폴백합니다."
                if reporter:
                    reporter.print_line(warn, err=True)
                else:
                    print(warn, file=sys.stderr, flush=True)
                continue
            raise
    raise RuntimeError(f"Whisper 모델 로드 실패: {last_exc}")


class LazyWhisperProvider:
    """기동 1초를 위해 Scribe 실패 시에만 로컬 Whisper 모델을 지연 로드한다."""

    def __init__(
        self,
        *,
        model_name: str,
        whisper_device: str,
        compute_type: str,
        language: str,
        initial_prompt: str,
        reporter: StatusReporter | None = None,
    ) -> None:
        self.model_name = model_name
        self.whisper_device = whisper_device
        self.compute_type = compute_type
        self.language = language
        self.initial_prompt = initial_prompt
        self.reporter = reporter
        self._lock = threading.Lock()
        self._model = None
        self.active_device: str | None = None
        self.active_compute_type: str | None = None

    def get(self):
        if self._model is not None:
            return self._model
        with self._lock:
            if self._model is None:
                model, dev, ctype = load_whisper_model(
                    self.model_name,
                    whisper_device=self.whisper_device,
                    compute_type=self.compute_type,
                    language=self.language,
                    initial_prompt=self.initial_prompt,
                    reporter=self.reporter,
                )
                self._model = model
                self.active_device = dev
                self.active_compute_type = ctype
            return self._model


def transcribe_audio_local(
    model,
    audio: np.ndarray,
    *,
    language: str = "ko",
    initial_prompt: str = DEFAULT_INITIAL_PROMPT,
) -> str:
    """float32 16kHz 오디오 배열을 로컬 faster-whisper로 받아쓴다."""
    if not audio_has_energy(audio):
        return ""

    segments, _ = model.transcribe(
        audio,
        language=language,
        vad_filter=True,
        beam_size=5,
        condition_on_previous_text=False,
        no_speech_threshold=0.6,
        initial_prompt=initial_prompt or None,
    )
    parts = [seg.text.strip() for seg in segments if seg.text and seg.text.strip()]
    return clean_transcript(" ".join(parts))


def transcribe_primary_with_fallback(
    audio: np.ndarray,
    *,
    elevenlabs_key: str,
    scribe_model: str,
    whisper_provider: LazyWhisperProvider,
    language: str,
    initial_prompt: str,
    reporter: StatusReporter | None = None,
) -> tuple[str, str, float]:
    """1차 ElevenLabs Scribe 시도 -> 실패/키없음 시 로컬 RTX 3070 Whisper 지연 로드 폴백."""
    if not audio_has_energy(audio):
        return "", "silence", 0.0

    t0 = time.perf_counter()
    if elevenlabs_key:
        try:
            text = transcribe_elevenlabs(
                audio,
                api_key=elevenlabs_key,
                model_id=scribe_model,
                language=language,
            )
            return text, "Scribe", time.perf_counter() - t0
        except Exception as exc:
            msg = f"[폴백] ElevenLabs Scribe 실패({exc}), 로컬 Whisper로 전사합니다."
            if reporter:
                reporter.print_line(msg, err=True)
            else:
                print(msg, file=sys.stderr, flush=True)

    t1 = time.perf_counter()
    model = whisper_provider.get()
    text = transcribe_audio_local(
        model,
        audio,
        language=language,
        initial_prompt=initial_prompt,
    )
    return text, "Whisper", time.perf_counter() - t1


def has_wake_word(text: str) -> bool:
    """발화에 산타/오르카 호출어가 포함되었는지 확인한다."""
    compact = re.sub(r"\s+", "", text)
    return any(word in compact for word in WAKE_WORDS)


def check_myai_health(myai_chat_url: str, timeout: float = 3.0) -> tuple[bool, str]:
    """로컬/Tailscale Ollama Ollama 서버의 my-ai:latest 가용 여부를 점검한다."""
    tags_url = myai_chat_url.rsplit("/api/", 1)[0] + "/api/tags"
    try:
        with urllib.request.urlopen(tags_url, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
        names = [m.get("name", "") for m in (data.get("models") or [])]
        return any("my-ai" in n for n in names), ", ".join(names) or "(none)"
    except Exception as exc:
        return False, str(exc)


def warmup_myai_async(myai_url: str, myai_model: str, reporter: StatusReporter | None = None) -> None:
    """로컬/Tailscale Ollama my-ai 모델이 콜드 상태일 때 백그라운드에서 미리 VRAM에 올린다."""
    def _worker() -> None:
        payload = {
            "model": myai_model,
            "stream": False,
            "think": False,
            "keep_alive": "30m",
            "options": {"num_predict": 1},
            "messages": [{"role": "user", "content": "ok"}],
        }
        req = urllib.request.Request(
            myai_url,
            data=json.dumps(payload).encode("utf-8"),
            method="POST",
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=35.0) as resp:
                resp.read()
            if reporter:
                reporter.debug("[my-ai] 백그라운드 워밍업 완료")
        except Exception as exc:
            if reporter:
                reporter.debug(f"[my-ai] 백그라운드 워밍업 생략({exc})")

    threading.Thread(target=_worker, name="MyAiWarmup", daemon=True).start()


def route_with_myai(
    raw_text: str,
    recent_lines: list[str],
    *,
    spk_active: bool = False,
    system_prompt: str | None = None,
    glossary_path: Path | None = None,
    examples_path: Path | None = None,
    myai_url: str = DEFAULT_MYAI_URL,
    myai_model: str = DEFAULT_MYAI_MODEL,
    timeout: float = DEFAULT_MYAI_TIMEOUT,
    reporter: StatusReporter | None = None,
) -> RouteDecision:
    """로컬/Tailscale Ollama my-ai로 용어사전+few-shot 기반 교정·태깅·요약·정정합치기 및 라우팅을 수행한다."""
    ctx_block = "\n".join(recent_lines[-3:]) if recent_lines else "(없음)"
    spk_line = (
        "spk_active=true (스피커 출력이 활발히 감지됨 — 산타/오르카 호출이나 오너 직접 발화가 아니라 영상 대사·배경음 유입 가능성이 높으면 LOG_ONLY)"
        if spk_active
        else "spk_active=false (스피커 조용함)"
    )
    sys_prompt = (
        system_prompt
        if system_prompt is not None
        else build_router_system_prompt(glossary_path=glossary_path, examples_path=examples_path)
    )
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
        "keep_alive": "30m",
        "options": {"temperature": 0.1, "num_predict": 320},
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
        corrected = apply_glossary_replacements(raw_corrected, glossary_path=glossary_path)
        summary = str(parsed.get("summary") or "").strip()
        if len(raw_text) < 95 and len(corrected) < 95:
            summary = ""
        elif summary:
            summary = apply_glossary_replacements(summary, glossary_path=glossary_path)
        reason = str(parsed.get("reason") or "").strip() or "my-ai 판단"
        return RouteDecision(
            action=action,
            text=corrected,
            reason=reason,
            source="my-ai",
            tag=tag,
            summary=summary,
        )
    except Exception as exc:
        msg = f"[패스스루] my-ai 판단 실패({exc}), 사전 치환 후 무손실 원문 전송으로 전환합니다."
        if reporter:
            reporter.print_line(msg, err=True)
        else:
            print(msg, file=sys.stderr, flush=True)
        fixed_raw = apply_glossary_replacements(raw_text, glossary_path=glossary_path)
        cleaned = clean_transcript(fixed_raw)
        if not cleaned or (spk_active and not has_wake_word(fixed_raw)):
            return RouteDecision(
                action="LOG_ONLY",
                text=fixed_raw,
                reason="에코/잡음 필터 폴백" if cleaned else "빈 결과/잡음 필터 폴백",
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


def format_santa_message(now_dt: datetime, decision: RouteDecision) -> str:
    """전송 메시지를 '[자비스 HH:MM][태그]' 형식(긴 말이면 핵심+원문)으로 포맷한다."""
    prefix = f"[자비스 {now_dt:%H:%M}]{decision.tag}"
    if decision.summary:
        return f"{prefix} 핵심: {decision.summary}\n원문: {decision.text}"
    return f"{prefix} {decision.text}"


def start_feedback_http_server(
    *,
    host: str,
    port: int,
    allow_ips: set[str],
    logs_dir: Path,
    reporter: StatusReporter,
    glossary_path: Path | None = None,
    examples_path: Path | None = None,
) -> ThreadingHTTPServer:
    """중앙 서버 -> 데스크톱 :8799/feedback (자가개선 피드백 + 배지 상태 표시) 서버를 시작한다."""

    class _FeedbackHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            pass

        def _client_ip(self) -> str:
            ip = str(self.client_address[0] or "")
            if ip.startswith("::ffff:"):
                ip = ip[7:]
            return ip

        def _send_json(self, status: int, obj: dict[str, object]) -> None:
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            ip = self._client_ip()
            if ip not in allow_ips:
                self._send_json(403, {"ok": False, "error": "forbidden_ip"})
                return
            if self.path.rstrip("/") == "/health":
                self._send_json(200, {"ok": True})
                return
            self._send_json(404, {"ok": False, "error": "not_found"})

        def do_POST(self) -> None:
            ip = self._client_ip()
            if ip not in allow_ips:
                reporter.debug(f"[FEEDBACK] 차단된 IP 요청 거부: {ip}")
                self._send_json(403, {"ok": False, "error": "forbidden_ip"})
                return

            path = self.path.rstrip("/")
            if path not in ("/feedback", "/reply"):
                self._send_json(404, {"ok": False, "error": "not_found"})
                return

            try:
                length = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(min(length, 65536)).decode("utf-8", errors="replace")
                data = json.loads(raw) if raw.strip() else {}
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
                reporter.set_reply_bubble(f"산타: {short_bubble}", duration_sec=7.0)
                append_daily_log(logs_dir, datetime.now(), f"[산타] {text}")
                reporter.last_text = f"산타: {text}"
                reporter.print_line(f"[산타 응답] {text} (from={ip})")
                self._send_json(200, {"ok": True, "type": "reply"})
                return

            try:
                updated, note = apply_feedback_item(
                    data, glossary_path=glossary_path, examples_path=examples_path
                )
            except ValueError as exc:
                self._send_json(400, {"ok": False, "error": str(exc)})
                return

            reporter.set_reply_bubble(f"학습: {note[:42]}", duration_sec=6.0)
            reporter.print_line(f"[3090 피드백] {note} (from={ip})")
            self._send_json(200, {"ok": True, "type": fb_type, "updated": updated, "note": note})

    class _Server(ThreadingHTTPServer):
        daemon_threads = True
        allow_reuse_address = True

    srv = _Server((host, port), _FeedbackHandler)
    t = threading.Thread(target=srv.serve_forever, name="FeedbackHttpServer", daemon=True)
    t.start()
    reporter.debug(f"[FEEDBACK] 수신 서버 시작: {host}:{port} (allow={sorted(allow_ips)})")
    return srv


class SantaSender:
    """외부 터미널 의존 없이 orca bot chats + orca agent send로 대상 Orca bot에 전송한다."""

    def __init__(
        self,
        orca_bin: str,
        server: str = TARGET_SERVER,
        bot_name: str = TARGET_BOT,
        dry_run: bool = False,
        *,
        logs_dir: Path | None = None,
        retry_delays: tuple[float, ...] = (0.5, 1.5, 3.0),
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self.orca_bin = orca_bin
        self.server = server
        self.bot_name = bot_name
        self.dry_run = dry_run
        self.logs_dir = logs_dir or (Path(__file__).resolve().parent / "logs")
        self.retry_delays = tuple(retry_delays)
        self.sleep_fn = sleep_fn
        self._chat_id: str | None = None
        self._lock = threading.Lock()

    def _record_failed_delivery(self, text: str, attempts: int, error: str) -> Path | None:
        """최종 전송 실패 메시지를 logs/failed_deliveries.jsonl에 보존한다."""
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
        """대상 봇의 활성 Home Chat ID(orca_session_id:...)를 조회한다."""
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

    def send(self, text: str) -> tuple[bool, str]:
        """orca agent send로 메시지를 전송한다 (실패 시 지수 백오프 최대 3회 재시도 + 실패분 로컬 보존)."""
        with self._lock:
            if self.dry_run:
                chat_id = self._chat_id or f"orca_session_id:{self.bot_name}"
                if self._chat_id is None:
                    try:
                        chat_id = self.resolve_chat_id()
                    except Exception:
                        pass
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
                return True, f"[DRY-RUN] {subprocess.list2cmdline(cmd)}"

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


def append_daily_log(logs_dir: Path, now_dt: datetime, text: str) -> Path:
    """일별 로컬 텍스트 로그(logs/YYYY-MM-DD.txt)에 '[HH:MM:SS] 문장'을 기록한다."""
    logs_dir.mkdir(parents=True, exist_ok=True)
    log_path = logs_dir / f"{now_dt:%Y-%m-%d}.txt"
    line = f"[{now_dt:%H:%M:%S}] {text}\n"
    with log_path.open("a", encoding="utf-8") as fh:
        fh.write(line)
    return log_path


def read_recent_log_lines(logs_dir: Path, now_dt: datetime, limit: int = 3) -> list[str]:
    """오늘 로컬 로그에서 최근 N줄을 읽는다."""
    log_path = logs_dir / f"{now_dt:%Y-%m-%d}.txt"
    if not log_path.is_file():
        return []
    lines = [ln.strip() for ln in log_path.read_text(encoding="utf-8", errors="ignore").splitlines() if ln.strip()]
    return lines[-limit:]


class ContinuousAudioStream:
    """ffmpeg dshow 파이프에서 100ms 단위 float32 프레임을 읽어 큐에 공급한다."""

    def __init__(
        self,
        ffmpeg_bin: str,
        mic_input: str,
        frame_queue: queue.Queue[np.ndarray],
        reporter: StatusReporter,
    ) -> None:
        self.ffmpeg_bin = ffmpeg_bin
        self.mic_input = mic_input
        self.frame_queue = frame_queue
        self.reporter = reporter
        self._stop_event = threading.Event()
        self._paused_event = threading.Event()
        self._proc_lock = threading.Lock()
        self._proc: subprocess.Popen[bytes] | None = None
        self._thread: threading.Thread | None = None

    @property
    def is_paused(self) -> bool:
        return self._paused_event.is_set()

    def start(self) -> None:
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run, name="AudioCapture", daemon=True)
        self._thread.start()

    def set_paused(self, paused: bool) -> None:
        if paused:
            self._paused_event.set()
            self._kill_proc()
        else:
            self._paused_event.clear()

    def stop(self) -> None:
        self._stop_event.set()
        self._kill_proc()
        if self._thread is not None:
            self._thread.join(timeout=2.0)

    def _spawn_ffmpeg(self) -> subprocess.Popen[bytes]:
        cmd = [
            self.ffmpeg_bin,
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "dshow",
            "-audio_buffer_size",
            "50",
            "-i",
            f"audio={self.mic_input}",
            "-ac",
            "1",
            "-ar",
            str(SAMPLE_RATE),
            "-f",
            "f32le",
            "-acodec",
            "pcm_f32le",
            "pipe:1",
        ]
        creationflags = (
            getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            | getattr(subprocess, "CREATE_NO_WINDOW", 0)
        )
        return subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            creationflags=creationflags,
        )

    def _kill_proc(self) -> None:
        with self._proc_lock:
            proc = self._proc
            self._proc = None
        if proc is None:
            return
        try:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=1.5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=1.0)
        except OSError:
            pass
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass

    def _read_exact(self, stream, nbytes: int) -> bytes | None:
        buf = bytearray()
        while len(buf) < nbytes:
            if self._stop_event.is_set() or self._paused_event.is_set():
                return None
            chunk = stream.read(nbytes - len(buf))
            if not chunk:
                return None
            buf.extend(chunk)
        return bytes(buf)

    def _run(self) -> None:
        while not self._stop_event.is_set():
            if self._paused_event.is_set():
                time.sleep(0.1)
                continue

            proc = self._spawn_ffmpeg()
            with self._proc_lock:
                self._proc = proc
            self.reporter.debug(f"[Audio] ffmpeg dshow 스트림 시작 (pid={proc.pid})")
            stdout = proc.stdout
            if stdout is None:
                self._kill_proc()
                time.sleep(1.0)
                continue

            try:
                while not self._stop_event.is_set() and not self._paused_event.is_set():
                    raw = self._read_exact(stdout, FRAME_BYTES)
                    if raw is None:
                        break
                    frame = np.frombuffer(raw, dtype=np.float32).copy()
                    try:
                        self.frame_queue.put_nowait(frame)
                    except queue.Full:
                        try:
                            self.frame_queue.get_nowait()
                        except queue.Empty:
                            pass
                        self.frame_queue.put_nowait(frame)
            finally:
                was_unexpected = (
                    not self._stop_event.is_set() and not self._paused_event.is_set()
                )
                err_msg = ""
                if was_unexpected and proc.stderr is not None:
                    try:
                        err_msg = proc.stderr.read().decode("utf-8", errors="replace").strip()
                    except OSError:
                        pass
                self._kill_proc()
                if was_unexpected:
                    self.reporter.print_line(
                        f"[경고] 마이크 스트림 재연결 중... {err_msg}".strip(),
                        err=True,
                    )
                    time.sleep(1.0)


def is_central_bridge_enabled(override: bool | None = None) -> bool:
    if override is not None:
        return override
    raw = os.environ.get("ENABLE_CENTRAL_BRIDGE", "1").strip().lower()
    return raw in ("1", "true", "yes", "on")


def post_voice_to_central_bridge(
    audio: np.ndarray,
    *,
    bridge_url: str = CENTRAL_BRIDGE_URL,
    spk_active: bool = False,
    client: str = "jarvis",
    dry_run: bool = False,
    timeout: float = DEFAULT_CENTRAL_VOICE_TIMEOUT,
    urlopen_fn: Callable[..., object] = urllib.request.urlopen,
) -> dict[str, object]:
    """16kHz mono WAV를 중앙 브릿지(/voice)로 업로드해 전사·라우팅·전송을 일원화한다."""
    base = bridge_url.strip().rstrip("/")
    if not base:
        raise RuntimeError("central bridge url empty")
    wav_bytes = float32_to_wav_bytes(audio)
    params = {
        "client": client,
        "spk_active": "1" if spk_active else "0",
    }
    if dry_run:
        params["dry_run"] = "1"
    url = f"{base}/voice?{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(
        url,
        data=wav_bytes,
        method="POST",
        headers={
            "Content-Type": "audio/wav",
            "Accept": "application/json",
            "X-Chita-Client": client,
            "X-Spk-Active": "1" if spk_active else "0",
        },
    )
    try:
        with urlopen_fn(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"HTTP {exc.code}") from None
    except urllib.error.URLError as exc:
        raise RuntimeError(f"네트워크 오류({exc.reason})") from None

    data = json.loads(raw)
    if not isinstance(data, dict) or not data.get("ok"):
        err = data.get("error") if isinstance(data, dict) else "invalid_response"
        raise RuntimeError(f"브릿지 응답 실패({err})")
    return data


class ContinuousVadWorker:
    """VAD 발화 분할 -> 1차 Scribe(폴백 Whisper) -> 2차 my-ai 교정/판단 -> 게이지/로그/전송."""

    def __init__(
        self,
        *,
        elevenlabs_key: str,
        scribe_model: str,
        whisper_provider: LazyWhisperProvider,
        speaker_monitor: SpeakerMonitor,
        myai_url: str,
        myai_model: str,
        sender: SantaSender,
        logs_dir: Path,
        frame_queue: queue.Queue[np.ndarray],
        reporter: StatusReporter,
        language: str,
        initial_prompt: str,
        vad_threshold: float,
        central_bridge_url: str = CENTRAL_BRIDGE_URL,
        central_bridge_enabled: bool | None = None,
        central_bridge_post_fn: Callable[..., dict[str, object]] = post_voice_to_central_bridge,
    ) -> None:
        self.elevenlabs_key = elevenlabs_key
        self.scribe_model = scribe_model
        self.whisper_provider = whisper_provider
        self.speaker_monitor = speaker_monitor
        self.myai_url = myai_url
        self.myai_model = myai_model
        self.sender = sender
        self.logs_dir = logs_dir
        self.frame_queue = frame_queue
        self.reporter = reporter
        self.language = language
        self.initial_prompt = initial_prompt
        self.base_threshold = vad_threshold
        self.central_bridge_url = central_bridge_url.strip().rstrip("/")
        self.central_bridge_enabled = is_central_bridge_enabled(central_bridge_enabled) and bool(
            self.central_bridge_url
        )
        self.central_bridge_post_fn = central_bridge_post_fn

        self._stop_event = threading.Event()
        self._flush_send_event = threading.Event()
        self._paused = False
        self._thread: threading.Thread | None = None

        self.pre_roll: deque[tuple[np.ndarray, float, float]] = deque(maxlen=PRE_ROLL_FRAMES)
        self.speech_frames: list[np.ndarray] = []
        self.speech_mic_rms: list[float] = []
        self.speech_spk_peaks: list[float] = []
        self.speech_trigger_idx = 0
        self.in_speech = False
        self.above_streak = 0
        self.silence_frames = 0
        self.noise_rms = 0.0020

        self._zero_streak = 0
        self._muted_logged = False
        self._last_gauge_ts = 0.0
        self.recent_buffer: deque[UtteranceItem] = deque(maxlen=50)

    def start(self) -> None:
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run, name="VadProcessor", daemon=True)
        self._thread.start()

    def set_paused(self, paused: bool) -> None:
        self._paused = paused
        if paused:
            self._reset_vad_segment()
            self.reporter.set_badge("paused")
        else:
            self.reporter.set_badge("listening")

    def trigger_manual_send(self) -> None:
        """F8 키 입력 시 현재 발화를 즉시 끊어 처리하고 누적 버퍼를 전송한다."""
        self._flush_send_event.set()

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=3.0)

    def _reset_vad_segment(self) -> None:
        self.speech_frames.clear()
        self.speech_mic_rms.clear()
        self.speech_spk_peaks.clear()
        self.speech_trigger_idx = 0
        self.in_speech = False
        self.above_streak = 0
        self.silence_frames = 0

    def _finalize_segment(self, min_speech_sec: float, *, skip_myai: bool = False) -> None:
        if not self.speech_frames:
            self._reset_vad_segment()
            return

        active_frames = max(0, len(self.speech_frames) - self.speech_trigger_idx - self.silence_frames)
        active_sec = active_frames * (FRAME_MS / 1000.0)
        if active_sec < min_speech_sec:
            self.reporter.debug(f"[VAD] 짧은 신호 무시 ({active_sec:.2f}초 < {min_speech_sec:.2f}초)")
            self._reset_vad_segment()
            self.reporter.set_badge("listening")
            return

        keep_tail = min(self.silence_frames, TRAILING_SILENCE_FRAMES)
        end_idx = max(1, len(self.speech_frames) - self.silence_frames + keep_tail)
        active_end = max(self.speech_trigger_idx + 1, len(self.speech_frames) - self.silence_frames)

        audio = np.concatenate(self.speech_frames[:end_idx])
        mic_vals = self.speech_mic_rms[self.speech_trigger_idx:active_end] or [0.0]
        spk_vals = self.speech_spk_peaks[self.speech_trigger_idx:active_end] or [0.0]
        avg_mic = float(np.mean(mic_vals))
        max_mic = float(np.max(mic_vals))
        avg_spk = float(np.mean(spk_vals))
        max_spk = float(np.max(spk_vals))
        self._reset_vad_segment()

        spk_active = self.speaker_monitor.enabled and (max_spk >= 0.015 or avg_spk >= 0.005)
        direct_speech = (avg_mic >= max(0.025, avg_spk * 0.35)) or (
            max_mic >= 0.06 and avg_mic >= 0.020
        )
        self.reporter.debug(
            f"[SPK-SEG] dur={active_sec:.1f}s mic(avg={avg_mic:.4f},max={max_mic:.4f}) "
            f"spk(avg={avg_spk:.3f},max={max_spk:.3f}) spk_active={spk_active} direct={direct_speech}"
        )

        # 뚜렷한 스피커 에코만 유입된 경우 Scribe API 호출을 아껴 차단한다.
        if (
            not skip_myai
            and spk_active
            and not direct_speech
            and avg_spk >= 0.08
            and avg_mic < 0.015
            and max_mic < 0.035
        ):
            self.reporter.print_line(
                f"[에코 차단] 스피커 출력 유입(SPK={avg_spk:.2f}, MIC={avg_mic:.4f}) -> Scribe 생략"
            )
            self.reporter.set_badge("listening")
            return

        now_dt = datetime.now()
        now_mono = time.monotonic()
        time_str = f"{now_dt:%H:%M:%S}"

        if not skip_myai and self.central_bridge_enabled:
            pass_spk_tag = bool(spk_active and not direct_speech)
            self.reporter.set_badge("thinking")
            try:
                res = self.central_bridge_post_fn(
                    audio,
                    bridge_url=self.central_bridge_url,
                    spk_active=pass_spk_tag,
                    client="jarvis",
                    dry_run=self.sender.dry_run,
                )
                action = str(res.get("action") or "LOG_ONLY").strip().upper()
                tag = str(res.get("tag") or "[일반]")
                text = str(res.get("text") or "").strip()
                reason = str(res.get("reason") or "")
                delivered = bool(res.get("delivered"))
                stt_sec = float(res.get("stt_sec") or 0.0)
                denoise_ms = float(res.get("denoise_ms") or 0.0)
                turn_prob = res.get("turn_prob")

                if not text:
                    self.reporter.debug(
                        f"[중앙브릿지] 빈/차단 결과 ({reason}, stt={stt_sec:.2f}s, denoise={denoise_ms:.0f}ms)"
                    )
                    self.reporter.set_badge("listening")
                    return

                append_daily_log(self.logs_dir, now_dt, text)
                self.reporter.last_text = text
                self.recent_buffer.append(
                    UtteranceItem(
                        ts_mono=now_mono,
                        time_str=time_str,
                        text=text,
                        sent=(action == "SEND_SANTA" and delivered),
                    )
                )
                turn_info = f" turn={turn_prob}" if turn_prob is not None else ""
                self.reporter.print_line(
                    f"[중앙브릿지] {action} {tag} stt={stt_sec:.2f}s denoise={denoise_ms:.0f}ms{turn_info} -> {text} ({reason})"
                )
                if action == "SEND_SANTA" and (delivered or self.sender.dry_run):
                    self.reporter.set_badge("sending", "산타", flash_sec=2.0)
                else:
                    self.reporter.set_badge("listening")
                return
            except Exception as exc:
                self.reporter.debug(f"[중앙브릿지 폴백] {exc} -> 로컬 파이프라인으로 전환")

        try:
            raw_text, stt_src, stt_sec = transcribe_primary_with_fallback(
                audio,
                elevenlabs_key=self.elevenlabs_key,
                scribe_model=self.scribe_model,
                whisper_provider=self.whisper_provider,
                language=self.language,
                initial_prompt=self.initial_prompt,
                reporter=self.reporter,
            )
        except Exception as exc:
            self.reporter.print_line(f"[전사 건너뜀] {exc}", err=True)
            self.reporter.set_badge("listening")
            return

        if not raw_text:
            self.reporter.debug(f"[STT] 빈 결과 ({stt_src}, {stt_sec:.2f}초)")
            self.reporter.set_badge("listening")
            return

        self.reporter.print_line(f"[{stt_src} {stt_sec:.1f}s] {raw_text}")

        now_dt = datetime.now()
        now_mono = time.monotonic()
        time_str = f"{now_dt:%H:%M:%S}"

        if skip_myai:
            decision = RouteDecision(
                action="LOG_ONLY",
                text=apply_glossary_replacements(raw_text),
                reason="F8 즉시 전송",
                source="manual-f8",
            )
        else:
            recent_lines = [f"[{it.time_str}] {it.text}" for it in list(self.recent_buffer)[-3:]]
            if not recent_lines:
                recent_lines = read_recent_log_lines(self.logs_dir, now_dt, limit=3)
            # 호출어가 있거나 마이크가 스피커 에코보다 확연히 크면 통과, 애매하면 spk_active=True 전달
            pass_spk_tag = bool(spk_active and not direct_speech and not has_wake_word(raw_text))
            self.reporter.set_badge("thinking")
            decision = route_with_myai(
                raw_text,
                recent_lines,
                spk_active=pass_spk_tag,
                myai_url=self.myai_url,
                myai_model=self.myai_model,
                reporter=self.reporter,
            )
            if pass_spk_tag and decision.source in ("rule-fallback", "passthrough-fallback"):
                decision.action = "LOG_ONLY"
                decision.reason = "스피커 재생 중 호출어 없음(폴백)"
            spk_note = " [SPK]" if pass_spk_tag else ""
            self.reporter.print_line(
                f"[3090 판단{spk_note}] {decision.action} {decision.tag} -> {decision.text} ({decision.reason})"
            )

        append_daily_log(self.logs_dir, now_dt, decision.text)
        self.reporter.last_text = decision.text

        item = UtteranceItem(ts_mono=now_mono, time_str=time_str, text=decision.text, sent=False)
        self.recent_buffer.append(item)

        if not skip_myai and decision.action == "SEND_SANTA":
            payload = format_santa_message(now_dt, decision)
            if self._dispatch_send(payload, "my-ai"):
                item.sent = True
        else:
            self.reporter.set_badge("listening")

    def _dispatch_send(self, payload: str, label: str) -> bool:
        self.reporter.set_badge("sending", "산타", flash_sec=2.0)
        try:
            ok, detail = self.sender.send(payload)
        except Exception as exc:
            self.reporter.print_line(f"[전송 실패:{label}] {exc}", err=True)
            self.reporter.set_reply_bubble("전송 실패: 로컬 로그에 백업됨", duration_sec=8.0)
            return False

        if self.sender.dry_run:
            self.reporter.print_line(detail)
            return True
        if ok:
            self.reporter.print_line(f"[전송 완료:{label}] -> {TARGET_SERVER} bot:{TARGET_BOT}")
            return True
        self.reporter.print_line(f"[전송 실패:{label}] {detail}", err=True)
        self.reporter.set_reply_bubble("전송 실패(백업됨): 잠시 후 확인 필요", duration_sec=8.0)
        return False

    def _send_with_context(self, trigger_item: UtteranceItem) -> None:
        cutoff = trigger_item.ts_mono - CONTEXT_WINDOW_SEC
        context_items = [
            it
            for it in self.recent_buffer
            if it is not trigger_item and not it.sent and it.ts_mono >= cutoff
        ][-2:]
        selected = [*context_items, trigger_item]
        if len(selected) == 1:
            payload = f"[자비스 음성 {trigger_item.time_str}] {trigger_item.text}"
        else:
            lines = [f"[{it.time_str}] {it.text}" for it in selected]
            payload = "[자비스 음성]\n" + "\n".join(lines)

        if self._dispatch_send(payload, "my-ai"):
            for it in selected:
                it.sent = True

    def _flush_manual_buffer(self) -> None:
        if self.in_speech and self.speech_frames:
            self._finalize_segment(min_speech_sec=MIN_MANUAL_SPEECH_SEC, skip_myai=True)

        cutoff = time.monotonic() - MANUAL_BUFFER_SEC
        unsent = [it for it in self.recent_buffer if not it.sent and it.ts_mono >= cutoff]
        if not unsent:
            self.reporter.print_line("[F8] 새로 전송할 누적 발화가 없습니다.")
            return

        selected = unsent[-10:]
        now_dt = datetime.now()
        if len(selected) == 1:
            payload = f"[자비스 {now_dt:%H:%M}][F8] {selected[0].text}"
        else:
            lines = [f"[{it.time_str}] {it.text}" for it in selected]
            payload = f"[자비스 {now_dt:%H:%M}][F8]\n" + "\n".join(lines)

        if self._dispatch_send(payload, "F8"):
            for it in selected:
                it.sent = True
            beep(660, 100)

    def _process_frame(self, frame: np.ndarray) -> None:
        rms = float(np.sqrt(np.mean(frame * frame)))
        spk_peak = (
            self.speaker_monitor.consume_interval_peak() if self.speaker_monitor.enabled else 0.0
        )

        # 하드웨어 음소거/무음 감지 (0.00005 미만 5초 이상 지속 시 1회 경고 + 게이지 표시)
        if rms < 0.00005:
            self._zero_streak += 1
            if self._zero_streak == 50 and not self._muted_logged:
                self._muted_logged = True
                self.reporter.print_line(
                    "[경고] 마이크 입력 신호가 0에 가깝습니다(하드웨어 음소거/볼륨 확인 필요).",
                    err=True,
                )
        else:
            if self._muted_logged:
                self._muted_logged = False
                self.reporter.print_line("[복구] 마이크 입력 신호가 감지되었습니다.")
            self._zero_streak = 0

        muted_warn = self._zero_streak >= 30
        start_thresh = max(self.base_threshold, self.noise_rms * 3.0)
        cont_thresh = max(self.base_threshold * 0.65, self.noise_rms * 2.0)

        if not self.in_speech:
            self.pre_roll.append((frame, rms, spk_peak))
            if rms >= start_thresh:
                self.above_streak += 1
                if self.above_streak >= 2 or rms >= start_thresh * 1.4:
                    self.in_speech = True
                    # 직전 1.0초 pre-roll을 모두 앞에 붙이고, 실제 발화 시작 인덱스를 기록한다.
                    self.speech_frames = [it[0] for it in self.pre_roll]
                    self.speech_mic_rms = [it[1] for it in self.pre_roll]
                    self.speech_spk_peaks = [it[2] for it in self.pre_roll]
                    self.speech_trigger_idx = max(0, len(self.speech_frames) - self.above_streak)
                    self.pre_roll.clear()
                    self.silence_frames = 0
                    self.above_streak = 0
                    self.reporter.set_badge("speaking")
                    self.reporter.print_line("[말 감지] 녹음 중...")
            else:
                self.above_streak = 0
                self.noise_rms = min(0.025, max(0.0008, 0.95 * self.noise_rms + 0.05 * rms))
                if not self._paused:
                    cur_state, _ = self.reporter.get_badge_snapshot()
                    if cur_state != "sending":
                        self.reporter.set_badge("muted" if muted_warn else "listening")
        else:
            self.speech_frames.append(frame)
            self.speech_mic_rms.append(rms)
            self.speech_spk_peaks.append(spk_peak)
            if rms >= cont_thresh:
                self.silence_frames = 0
            else:
                self.silence_frames += 1

            if (
                self.silence_frames >= SILENCE_CUT_FRAMES
                or len(self.speech_frames) >= MAX_UTTERANCE_FRAMES
            ):
                self._finalize_segment(min_speech_sec=MIN_SPEECH_SEC)

        now_mono = time.monotonic()
        if now_mono - self._last_gauge_ts >= 0.2:
            self._last_gauge_ts = now_mono
            if self._paused:
                label = "일시정지"
            elif self.in_speech:
                label = "말하는 중"
            else:
                label = "듣는 중"
            self.reporter.render_gauge(
                state_label=label,
                rms=rms,
                muted_warn=muted_warn,
                spk_enabled=self.speaker_monitor.enabled,
                spk_peak=spk_peak,
            )

    def _run(self) -> None:
        try:
            while not self._stop_event.is_set():
                if self._flush_send_event.is_set():
                    self._flush_send_event.clear()
                    while True:
                        try:
                            self._process_frame(self.frame_queue.get_nowait())
                        except queue.Empty:
                            break
                    self._flush_manual_buffer()

                try:
                    frame = self.frame_queue.get(timeout=0.1)
                except queue.Empty:
                    if self._paused and time.monotonic() - self._last_gauge_ts >= 0.5:
                        self._last_gauge_ts = time.monotonic()
                        self.reporter.render_gauge(
                            state_label="일시정지",
                            rms=0.0,
                            muted_warn=False,
                            spk_enabled=self.speaker_monitor.enabled,
                            spk_peak=self.speaker_monitor.current_peak() if self.speaker_monitor.enabled else 0.0,
                        )
                    continue
                self._process_frame(frame)
        except Exception:
            self.reporter.print_line(
                f"[치명적 오류:VAD] {traceback.format_exc()}",
                err=True,
            )


def run_continuous_loop(
    *,
    ffmpeg_bin: str,
    elevenlabs_key: str,
    scribe_model: str,
    whisper_provider: LazyWhisperProvider,
    myai_url: str,
    myai_model: str,
    sender: SantaSender,
    mic_friendly: str,
    mic_input: str,
    logs_dir: Path,
    reporter: StatusReporter,
    hotkey_spec: str,
    pause_hotkey_spec: str,
    language: str,
    initial_prompt: str,
    vad_threshold: float,
    enable_ui: bool,
    reply_port: int,
    reply_allow_ips: set[str],
    enable_reply_server: bool,
    central_bridge_url: str = CENTRAL_BRIDGE_URL,
    central_bridge_enabled: bool | None = None,
) -> int:
    """빠른 1초 기동 후 연속 청취(VAD) + 게이지/배지 + Scribe/my-ai 파이프를 실행한다."""
    send_mods, send_vk, send_label = parse_hotkey(hotkey_spec)
    pause_mods, pause_vk, pause_label = parse_hotkey(pause_hotkey_spec)

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.RegisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.UINT, wintypes.UINT]
    user32.RegisterHotKey.restype = wintypes.BOOL
    user32.UnregisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.UnregisterHotKey.restype = wintypes.BOOL
    user32.PeekMessageW.argtypes = [
        ctypes.POINTER(wintypes.MSG),
        wintypes.HWND,
        wintypes.UINT,
        wintypes.UINT,
        wintypes.UINT,
    ]
    user32.PeekMessageW.restype = wintypes.BOOL

    frame_queue: queue.Queue[np.ndarray] = queue.Queue(maxsize=200)
    speaker_monitor = SpeakerMonitor(reporter)
    spk_on = speaker_monitor.start()
    stream = ContinuousAudioStream(ffmpeg_bin, mic_input, frame_queue, reporter)
    worker = ContinuousVadWorker(
        elevenlabs_key=elevenlabs_key,
        scribe_model=scribe_model,
        whisper_provider=whisper_provider,
        speaker_monitor=speaker_monitor,
        myai_url=myai_url,
        myai_model=myai_model,
        sender=sender,
        logs_dir=logs_dir,
        frame_queue=frame_queue,
        reporter=reporter,
        language=language,
        initial_prompt=initial_prompt,
        vad_threshold=vad_threshold,
        central_bridge_url=central_bridge_url,
        central_bridge_enabled=central_bridge_enabled,
    )

    stop_requested = False
    ui_toggle_pause_event = threading.Event()
    ui_quit_event = threading.Event()

    def _handle_signal(_signum: int, _frame: object) -> None:
        nonlocal stop_requested
        stop_requested = True
        ui_quit_event.set()

    signal.signal(signal.SIGINT, _handle_signal)
    if hasattr(signal, "SIGBREAK"):
        signal.signal(signal.SIGBREAK, _handle_signal)

    feedback_server = None
    if enable_reply_server:
        try:
            feedback_server = start_feedback_http_server(
                host="0.0.0.0",
                port=reply_port,
                allow_ips=reply_allow_ips,
                logs_dir=logs_dir,
                reporter=reporter,
            )
        except Exception as exc:
            reporter.print_line(f"[경고] 피드백 수신 서버 시작 실패({exc})", err=True)

    use_svg = enable_ui and SvgMascotWidget.is_available()
    svg_widget: SvgMascotWidget | None = (
        SvgMascotWidget(
            reporter,
            on_toggle_pause=ui_toggle_pause_event,
            on_quit=ui_quit_event,
        )
        if use_svg
        else None
    )
    badge: FloatingStatusBadge | None = None
    badge_on = False

    if enable_ui and not use_svg:
        badge = FloatingStatusBadge(
            reporter,
            on_toggle_pause=ui_toggle_pause_event,
            on_quit=ui_quit_event,
        )
        badge_on = badge.start()

    def _toggle_pause() -> None:
        next_paused = not stream.is_paused
        stream.set_paused(next_paused)
        worker.set_paused(next_paused)
        if next_paused:
            beep(440, 140)
            reporter.print_line(f"[일시정지] 마이크 청취 꺼짐 ({pause_label} 누르면 재개)")
        else:
            beep(880, 120)
            reporter.print_line("[청취 재개] 연속 청취(VAD) 다시 시작")

    hotkey_ready_ev = threading.Event()
    hotkey_err: list[Exception | None] = [None]
    pause_registered_box = [False]

    def _hotkey_and_sync_loop() -> None:
        pause_reg = False
        send_reg = False
        try:
            if not user32.RegisterHotKey(None, HOTKEY_SEND_ID, send_mods, send_vk):
                err_code = ctypes.get_last_error()
                hotkey_err[0] = RuntimeError(
                    f"전송 단축키({send_label}) 등록 실패 (WinError {err_code}). "
                    f"--hotkey ctrl+alt+space 로 변경해 보세요."
                )
                hotkey_ready_ev.set()
                return
            send_reg = True
            pause_reg = bool(user32.RegisterHotKey(None, HOTKEY_PAUSE_ID, pause_mods, pause_vk))
            pause_registered_box[0] = pause_reg
            hotkey_ready_ev.set()

            msg = wintypes.MSG()
            last_sync = 0.0
            while not stop_requested and not ui_quit_event.is_set():
                if ui_toggle_pause_event.is_set():
                    ui_toggle_pause_event.clear()
                    _toggle_pause()
                while user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, PM_REMOVE):
                    if msg.message != WM_HOTKEY:
                        continue
                    if msg.wParam == HOTKEY_SEND_ID:
                        beep(880, 90)
                        worker.trigger_manual_send()
                    elif msg.wParam == HOTKEY_PAUSE_ID:
                        _toggle_pause()
                now_t = time.monotonic()
                if svg_widget is not None and now_t - last_sync >= 0.06:
                    last_sync = now_t
                    svg_widget.sync_once()
                time.sleep(0.03)
        except KeyboardInterrupt:
            ui_quit_event.set()
        finally:
            if send_reg:
                user32.UnregisterHotKey(None, HOTKEY_SEND_ID)
            if pause_reg:
                user32.UnregisterHotKey(None, HOTKEY_PAUSE_ID)
            if svg_widget is not None:
                svg_widget.close()

    try:
        ctrl_thread: threading.Thread | None = None
        if use_svg:
            ctrl_thread = threading.Thread(
                target=_hotkey_and_sync_loop, name="HotkeySyncLoop", daemon=False
            )
            ctrl_thread.start()
            hotkey_ready_ev.wait(timeout=3.0)
            if hotkey_err[0] is not None:
                ui_quit_event.set()
                ctrl_thread.join(timeout=2.0)
                raise hotkey_err[0]

        stream.start()
        worker.start()
        warmup_myai_async(myai_url, myai_model, reporter)
        beep(880, 100)

        mode_tag = " [DRY-RUN]" if sender.dry_run else ""
        stt_tag = (
            f"ElevenLabs {scribe_model} (실패 시 로컬 Whisper 지연 로드)"
            if elevenlabs_key
            else f"로컬 Whisper ({whisper_provider.model_name}, 지연 로드)"
        )
        spk_tag = f"ON ({speaker_monitor.device_name})" if spk_on else "OFF (비활성 폴백)"
        fb_tag = f"ON (:{reply_port})" if feedback_server is not None else "OFF"
        pause_info = f" | 일시정지/재개: {pause_label}" if pause_registered_box[0] else ""
        if use_svg:
            badge_info = "ON (SVG)"
        else:
            badge_info = "ON" if badge_on else "OFF"

        cb_tag = f"ON ({worker.central_bridge_url})" if worker.central_bridge_enabled else "OFF (로컬 단독)"
        reporter.debug(
            f"[기동] mic={mic_friendly} spk={spk_tag} key={'SET' if elevenlabs_key else 'MISSING'} "
            f"myai={myai_model} badge={badge_info} feedback={fb_tag} central_bridge={'ON' if worker.central_bridge_enabled else 'OFF'}"
        )
        print("=" * 68, flush=True)
        print(f"자비스 입구 v2 (연속 청취 VAD ON · 배지 {badge_info} · 피드백 {fb_tag} · 중앙 {cb_tag}){mode_tag}", flush=True)
        print(f"- 마이크: {mic_friendly}", flush=True)
        print(f"- 스피커 감지: {spk_tag}", flush=True)
        print(f"- 1차 전사: {stt_tag}", flush=True)
        print(f"- 2차 교정·판단: {myai_model} (glossary + few-shot) -> SEND_SANTA만 전송", flush=True)
        print(f"- 기록/진단: {logs_dir}\\YYYY-MM-DD.txt | debug.log", flush=True)
        print(f"- 수동 전송: {send_label} (판단 생략 즉시 전송){pause_info} | 종료: Ctrl+C/배지 우클릭", flush=True)
        print("=" * 68, flush=True)

        if use_svg and svg_widget is not None:
            try:
                svg_widget.run_blocking()
            except Exception as exc:
                reporter.debug(f"[UI] SVG 위젯 실패({exc}) -> tkinter 배지 폴백\n{traceback.format_exc()}")
                svg_widget = None
                if enable_ui:
                    badge = FloatingStatusBadge(
                        reporter,
                        on_toggle_pause=ui_toggle_pause_event,
                        on_quit=ui_quit_event,
                    )
                    badge.start()
                if ctrl_thread is not None:
                    while ctrl_thread.is_alive():
                        ctrl_thread.join(timeout=0.3)
            else:
                ui_quit_event.set()
                if ctrl_thread is not None:
                    ctrl_thread.join(timeout=3.0)
        else:
            _hotkey_and_sync_loop()
            if hotkey_err[0] is not None:
                raise hotkey_err[0]
    except KeyboardInterrupt:
        pass
    finally:
        ui_quit_event.set()
        if svg_widget is not None:
            svg_widget.close()
        if feedback_server is not None:
            try:
                feedback_server.shutdown()
                feedback_server.server_close()
            except Exception:
                pass
        worker.stop()
        stream.stop()
        speaker_monitor.stop()
        if badge is not None:
            badge.stop()
        reporter.print_line("\n[종료] 자비스 마이크를 완전히 종료했습니다.")
    return 0


def build_parser() -> argparse.ArgumentParser:
    default_logs = Path(__file__).resolve().parent / "logs"
    parser = argparse.ArgumentParser(
        description="Sennheiser Profile 연속 청취(VAD) + 실시간 게이지/배지 + Scribe + my-ai"
    )
    parser.add_argument(
        "--hotkey",
        default=os.environ.get("JARVIS_HOTKEY", "f8"),
        help="누적 버퍼 즉시 전송 단축키 (기본: f8)",
    )
    parser.add_argument(
        "--pause-hotkey",
        default=os.environ.get("JARVIS_PAUSE_HOTKEY", "f9"),
        help="일시정지/재개 토글 단축키 (기본: f9)",
    )
    parser.add_argument(
        "--device",
        default=os.environ.get("JARVIS_MIC_DEVICE"),
        help="DirectShow 마이크 장치명 직접 지정 (기본: Sennheiser Profile 자동 탐색)",
    )
    parser.add_argument(
        "--logs-dir",
        type=Path,
        default=default_logs,
        help=f"로컬 전사 로그 디렉터리 (기본: {default_logs})",
    )
    parser.add_argument(
        "--scribe-model",
        default=os.environ.get("JARVIS_SCRIBE_MODEL", DEFAULT_SCRIBE_MODEL),
        help=f"ElevenLabs Scribe model_id (기본: {DEFAULT_SCRIBE_MODEL})",
    )
    parser.add_argument(
        "--no-elevenlabs",
        action="store_true",
        help="ElevenLabs API를 건너뛰고 로컬 Whisper만 사용",
    )
    parser.add_argument(
        "--no-ui",
        action="store_true",
        help="작은 플로팅 상태 배지 창 비활성화 (콘솔 게이지만 표시)",
    )
    parser.add_argument(
        "--model",
        default=os.environ.get("JARVIS_WHISPER_MODEL", DEFAULT_MODEL),
        help=f"로컬 폴백 faster-whisper 모델 이름/repo (기본: {DEFAULT_MODEL})",
    )
    parser.add_argument(
        "--whisper-device",
        choices=("auto", "cuda", "cpu"),
        default=os.environ.get("JARVIS_WHISPER_DEVICE", "auto"),
        help="로컬 폴백 추론 장치 (기본: auto = cuda 우선, 실패 시 cpu 폴백)",
    )
    parser.add_argument(
        "--compute-type",
        default="auto",
        help="로컬 폴백 compute_type (기본: auto = cuda int8_float16 / cpu int8)",
    )
    parser.add_argument(
        "--language",
        default="ko",
        help="전사 언어 코드 (기본: ko)",
    )
    parser.add_argument(
        "--initial-prompt",
        default=os.environ.get("JARVIS_INITIAL_PROMPT", DEFAULT_INITIAL_PROMPT),
        help=f"로컬 Whisper 초기 프롬프트 (기본: {DEFAULT_INITIAL_PROMPT})",
    )
    parser.add_argument(
        "--myai-url",
        default=os.environ.get("JARVIS_MYAI_URL", DEFAULT_MYAI_URL),
        help=f"my-ai Ollama chat API URL (기본: {DEFAULT_MYAI_URL})",
    )
    parser.add_argument(
        "--myai-model",
        default=os.environ.get("JARVIS_MYAI_MODEL", DEFAULT_MYAI_MODEL),
        help=f"my-ai 모델명 (기본: {DEFAULT_MYAI_MODEL})",
    )
    parser.add_argument(
        "--vad-threshold",
        type=float,
        default=0.0055,
        help="최소 RMS 음성 감지 임계값 (기본: 0.0055)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="실제 Orca 전송 없이 콘솔에 명령과 전사 결과만 출력",
    )
    parser.add_argument(
        "--list-devices",
        action="store_true",
        help="DirectShow 오디오 장치 목록만 출력하고 종료",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="ffmpeg/마이크/ElevenLabs/my-ai/로컬모델/orca 상태를 점검하고 종료",
    )
    parser.add_argument(
        "--test-wav",
        type=Path,
        help="지정한 오디오 파일로 Scribe/폴백 전사 + my-ai 판단 + 로그 분기를 검증하고 종료",
    )
    parser.add_argument(
        "--reply-port",
        type=int,
        default=int(os.environ.get("JARVIS_REPLY_PORT", DEFAULT_REPLY_PORT)),
        help=f"산타 피드백/리턴 HTTP 수신 포트 (기본: {DEFAULT_REPLY_PORT})",
    )
    parser.add_argument(
        "--reply-allow-ips",
        default=os.environ.get("JARVIS_REPLY_ALLOW_IPS", ",".join(DEFAULT_REPLY_ALLOW_IPS)),
        help="피드백/리턴 HTTP 허용 IP 쉼표 목록",
    )
    parser.add_argument(
        "--no-reply-server",
        action="store_true",
        help="로컬 HTTP 피드백 수신 서버 비활성화",
    )
    parser.add_argument(
        "--test-route",
        help="지정한 문장으로 my-ai 교정/판단 게이트만 테스트하고 종료",
    )
    parser.add_argument(
        "--context",
        action="append",
        default=[],
        help="--test-route 시 사용할 직전 맥락 문장(여러 번 지정 가능)",
    )
    parser.add_argument(
        "--spk-active",
        action="store_true",
        help="--test-route 시 스피커 재생 중(spk_active=true) 조건을 가정해 테스트",
    )
    parser.add_argument(
        "--test-send",
        help="지정한 문장을 대상 Orca bot로 1회 테스트 전송하고 종료",
    )
    parser.add_argument(
        "--central-bridge-url",
        default=os.environ.get("JARVIS_CENTRAL_BRIDGE_URL", CENTRAL_BRIDGE_URL),
        help=f"중앙 브릿지 URL (기본: {CENTRAL_BRIDGE_URL})",
    )
    parser.add_argument(
        "--no-central-bridge",
        action="store_true",
        help="중앙 브릿지 우회하고 로컬 단독 파이프라인만 사용",
    )
    return parser


def main() -> int:
    configure_console()
    args = build_parser().parse_args()
    reporter = StatusReporter(args.logs_dir)

    ffmpeg_bin = find_ffmpeg()
    if args.list_devices:
        for friendly, alt in list_dshow_audio_devices(ffmpeg_bin):
            print(f"- {friendly}" + (f" (alt: {alt})" if alt else ""))
        return 0

    if args.test_route is not None:
        recent = list(args.context) if args.context else read_recent_log_lines(
            args.logs_dir, datetime.now(), limit=3
        )
        dec = route_with_myai(
            args.test_route,
            recent,
            spk_active=args.spk_active,
            myai_url=args.myai_url,
            myai_model=args.myai_model,
            reporter=reporter,
        )
        print(
            json.dumps(
                {
                    "action": dec.action,
                    "tag": dec.tag,
                    "text": dec.text,
                    "summary": dec.summary,
                    "reason": dec.reason,
                    "source": dec.source,
                },
                ensure_ascii=False,
            ),
            flush=True,
        )
        return 0

    orca_bin = find_orca()
    sender = SantaSender(orca_bin, dry_run=args.dry_run, logs_dir=args.logs_dir)

    if args.test_send is not None:
        ok, detail = sender.send(args.test_send)
        print(detail, flush=True)
        return 0 if ok else 1

    elevenlabs_key = "" if args.no_elevenlabs else load_env_secret("ELEVENLABS_API_KEY")
    mic_friendly, mic_input = resolve_mic_device(ffmpeg_bin, args.device)
    whisper_provider = LazyWhisperProvider(
        model_name=args.model,
        whisper_device=args.whisper_device,
        compute_type=args.compute_type,
        language=args.language,
        initial_prompt=args.initial_prompt,
        reporter=reporter,
    )

    if args.check:
        whisper_provider.get()
        _, _, send_label = parse_hotkey(args.hotkey)
        chat_id = sender.resolve_chat_id()
        myai_ok, myai_info = check_myai_health(args.myai_url)
        spk_mon = SpeakerMonitor(reporter)
        spk_ok = spk_mon.start()
        spk_peak = spk_mon.current_peak() if spk_ok else 0.0
        spk_dev = spk_mon.device_name or "none"
        spk_mon.stop()
        print(f"[점검 OK] ffmpeg={ffmpeg_bin}")
        print(f"[점검 OK] mic={mic_friendly} (input={mic_input})")
        print(
            f"[점검 {'OK' if spk_ok else 'WARN'}] speaker="
            f"{'AudioMeterInformation (' + spk_dev + f', peak={spk_peak:.4f})' if spk_ok else 'disabled'}"
        )
        print(f"[점검 OK] elevenlabs_key={'SET' if elevenlabs_key else 'MISSING'} (model={args.scribe_model})")
        print(f"[점검 OK] myai={'READY' if myai_ok else 'UNAVAILABLE'} ({myai_info})")
        print(
            f"[점검 OK] fallback_model={args.model} "
            f"({whisper_provider.active_device}/{whisper_provider.active_compute_type})"
        )
        print(f"[점검 OK] orca={orca_bin}")
        print(f"[점검 OK] target={TARGET_SERVER} bot:{TARGET_BOT} ({chat_id})")
        print(f"[점검 OK] hotkey={send_label}")
        print(f"[점검 OK] logs={args.logs_dir}")
        return 0

    if args.test_wav is not None:
        if not args.test_wav.is_file():
            raise FileNotFoundError(f"테스트 오디오 파일이 없습니다: {args.test_wav}")
        audio = decode_audio_f32le(ffmpeg_bin, args.test_wav)
        duration = audio.size / float(SAMPLE_RATE)
        raw_text, stt_src, stt_sec = transcribe_primary_with_fallback(
            audio,
            elevenlabs_key=elevenlabs_key,
            scribe_model=args.scribe_model,
            whisper_provider=whisper_provider,
            language=args.language,
            initial_prompt=args.initial_prompt,
            reporter=reporter,
        )
        if not raw_text:
            print(f"[건너뜀] 인식된 음성이 없습니다. ({duration:.1f}초, {stt_src}, {stt_sec:.3f}초)", flush=True)
            return 0

        now_dt = datetime.now()
        recent = read_recent_log_lines(args.logs_dir, now_dt, limit=3)
        t1 = time.perf_counter()
        dec = route_with_myai(
            raw_text,
            recent,
            myai_url=args.myai_url,
            myai_model=args.myai_model,
            reporter=reporter,
        )
        route_sec = time.perf_counter() - t1
        log_path = append_daily_log(args.logs_dir, now_dt, dec.text)
        print(f"[{stt_src} {stt_sec:.1f}s] {raw_text}", flush=True)
        print(
            f"[3090 판단] {dec.action} {dec.tag} -> {dec.text} ({dec.reason}, {route_sec:.2f}s)",
            flush=True,
        )
        print(f"[로그 기록] {log_path}", flush=True)
        if dec.action == "SEND_SANTA":
            ok, detail = sender.send(format_santa_message(now_dt, dec))
            print(detail, flush=True)
            return 0 if ok else 1
        print("[전송 생략] LOG_ONLY (로컬 기록만 수행)", flush=True)
        return 0

    allow_ips = {ip.strip() for ip in str(args.reply_allow_ips).split(",") if ip.strip()}
    return run_continuous_loop(
        ffmpeg_bin=ffmpeg_bin,
        elevenlabs_key=elevenlabs_key,
        scribe_model=args.scribe_model,
        whisper_provider=whisper_provider,
        myai_url=args.myai_url,
        myai_model=args.myai_model,
        sender=sender,
        mic_friendly=mic_friendly,
        mic_input=mic_input,
        logs_dir=args.logs_dir,
        reporter=reporter,
        hotkey_spec=args.hotkey,
        pause_hotkey_spec=args.pause_hotkey,
        language=args.language,
        initial_prompt=args.initial_prompt,
        vad_threshold=args.vad_threshold,
        enable_ui=not args.no_ui,
        reply_port=args.reply_port,
        reply_allow_ips=allow_ips,
        enable_reply_server=not args.no_reply_server,
        central_bridge_url=args.central_bridge_url,
        central_bridge_enabled=False if args.no_central_bridge else None,
    )


if __name__ == "__main__":
    _default_logs = Path(__file__).resolve().parent / "logs"
    _fault_fh = None
    try:
        _default_logs.mkdir(parents=True, exist_ok=True)
        _fault_fh = (_default_logs / "debug.log").open("a", encoding="utf-8")
        faulthandler.enable(file=_fault_fh, all_threads=True)
    except Exception:
        _fault_fh = None

    try:
        raise SystemExit(main())
    except SystemExit:
        raise
    except BaseException as exc:
        tb = traceback.format_exc()
        print(f"[오류] {exc}\n{tb}", file=sys.stderr, flush=True)
        try:
            StatusReporter(_default_logs).debug(f"[치명적 오류:main]\n{tb}")
        except Exception:
            pass
        raise SystemExit(1)
    finally:
        if _fault_fh is not None:
            try:
                faulthandler.disable()
                _fault_fh.close()
            except Exception:
                pass
