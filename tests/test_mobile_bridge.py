from __future__ import annotations

from datetime import datetime
from email.parser import BytesParser
from email.policy import default as email_policy
from http.server import ThreadingHTTPServer
import importlib.util
import io
import json
import os
from pathlib import Path
import queue
import shutil
import sys
import threading
import time
import unittest
from unittest import mock
import urllib.error
import urllib.parse
import urllib.request

import numpy as np

CHITA_DIR = Path(__file__).resolve().parents[1]
if str(CHITA_DIR) not in sys.path:
    sys.path.insert(0, str(CHITA_DIR))

import mobile_bridge as mb
from smart_turn import SmartTurnDetector


def _make_speech_like(dur_sec: float = 1.0, sr: int = 16000) -> np.ndarray:
    t = np.linspace(0.0, dur_sec, int(sr * dur_sec), endpoint=False, dtype=np.float32)
    env = np.maximum(0.0, np.sin(2.0 * np.pi * 2.5 * t))
    return (
        (0.12 * np.sin(2.0 * np.pi * 180.0 * t) + 0.06 * np.sin(2.0 * np.pi * 540.0 * t)) * env
    ).astype(np.float32)


class _DummyResp:
    def __init__(self, payload: dict[str, object]) -> None:
        self._raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")

    def read(self) -> bytes:
        return self._raw

    def __enter__(self) -> _DummyResp:
        return self

    def __exit__(self, *_args: object) -> None:
        return None


class MobileBridgeUnitTests(unittest.TestCase):
    def test_prepare_scribe_keyterms_dedup_clean_and_cap(self) -> None:
        raw = ["", "  치타봇  ", "치타봇", "QR  출퇴근", "bad[tag]", "a" * 51, "1 2 3 4 5 6", "산타"]
        out = mb.prepare_scribe_keyterms(raw, enabled=True, max_terms=1000)
        self.assertEqual(out, ["치타봇", "QR 출퇴근", "badtag", "산타"])

        capped = mb.prepare_scribe_keyterms(["a", "b", "c"], enabled=True, max_terms=2)
        self.assertEqual(capped, ["a", "b"])
        self.assertEqual(mb.prepare_scribe_keyterms(["a", "b"], enabled=False), [])

    def test_build_scribe_multipart_and_4xx_fallback(self) -> None:
        wav_bytes = mb.float32_to_wav_bytes(_make_speech_like(0.5))
        body, boundary = mb.build_scribe_multipart_body(
            wav_bytes,
            model_id="scribe_v2",
            language="ko",
            keyterms=["치타봇", "오르카"],
        )
        hdr = f"Content-Type: multipart/form-data; boundary={boundary}\r\nMIME-Version: 1.0\r\n\r\n".encode("utf-8")
        msg = BytesParser(policy=email_policy).parsebytes(hdr + body)
        keyterms_seen = [
            part.get_payload(decode=True).decode("utf-8")
            for part in msg.iter_parts()
            if part.get_param("name", header="content-disposition") == "keyterms"
        ]
        self.assertEqual(keyterms_seen, ["치타봇", "오르카"])

        calls: list[list[str]] = []

        def fake_urlopen(req: urllib.request.Request, timeout: float = 12.0):
            ctype = req.get_header("Content-type")
            hdr_b = f"Content-Type: {ctype}\r\nMIME-Version: 1.0\r\n\r\n".encode("utf-8")
            parsed = BytesParser(policy=email_policy).parsebytes(hdr_b + req.data)
            terms = [
                p.get_payload(decode=True).decode("utf-8")
                for p in parsed.iter_parts()
                if p.get_param("name", header="content-disposition") == "keyterms"
            ]
            calls.append(terms)
            if len(calls) == 1:
                raise urllib.error.HTTPError(req.full_url, 422, "Unprocessable Entity", hdrs=None, fp=io.BytesIO(b"{}"))
            return _DummyResp({"text": "치타봇 주문 확인"})

        text = mb.transcribe_elevenlabs(
            _make_speech_like(0.5),
            api_key="dummy-test-key",
            keyterms=["치타봇", "오르카"],
            urlopen_fn=fake_urlopen,
        )
        self.assertEqual(text, "치타봇 주문 확인")
        self.assertEqual(calls, [["치타봇", "오르카"], []])

    def test_denoise_ffmpeg_reduces_noise_and_handles_fallback(self) -> None:
        ffmpeg_bin = mb.find_ffmpeg()
        self.assertIsNotNone(ffmpeg_bin, "ffmpeg should be installed on test host")

        rng = np.random.default_rng(123)
        noise = (0.02 * rng.standard_normal(16000 * 2)).astype(np.float32)
        in_rms = float(np.sqrt(np.mean(noise ** 2)))
        denoised, ms, applied = mb.denoise_audio_ffmpeg(noise, ffmpeg_bin=ffmpeg_bin)
        out_rms = float(np.sqrt(np.mean(denoised ** 2)))

        self.assertTrue(applied)
        self.assertLess(ms, 500.0)
        self.assertLess(out_rms, in_rms * 0.5)

        clean = _make_speech_like(1.0)
        clean_out, clean_ms, clean_applied = mb.denoise_audio_ffmpeg(clean, ffmpeg_bin=ffmpeg_bin)
        self.assertTrue(clean_applied)
        self.assertLess(clean_ms, 500.0)
        self.assertGreater(float(np.sqrt(np.mean(clean_out ** 2))), float(np.sqrt(np.mean(clean ** 2))) * 0.7)

        fb_out, _, fb_applied = mb.denoise_audio_ffmpeg(clean, ffmpeg_bin=None)
        self.assertFalse(fb_applied)
        np.testing.assert_array_equal(fb_out, clean)

    def test_smart_turn_detector_inference_and_disabled(self) -> None:
        off = SmartTurnDetector(enabled=False)
        res_off = off.predict(_make_speech_like(1.0))
        self.assertFalse(res_off.available)
        self.assertIsNone(res_off.turn_complete)
        self.assertEqual(off.backend_status, "disabled")

        det = SmartTurnDetector(enabled=True)
        res_sil = det.predict(np.zeros(16000, dtype=np.float32))
        self.assertTrue(res_sil.available)
        self.assertIsInstance(res_sil.turn_complete, bool)
        self.assertIsNotNone(res_sil.turn_prob)
        self.assertTrue(0.0 <= float(res_sil.turn_prob) <= 1.0)
        self.assertLess(res_sil.latency_ms, 500.0)

    def test_http_endpoints_and_voice_dry_run_regression(self) -> None:
        tmp_logs = CHITA_DIR / "logs" / "_test_tmp_logs"
        sender = mb.SantaSender(orca_bin="orca", logs_dir=tmp_logs)
        app = mb.BridgeApp(
            elevenlabs_key="dummy-key",
            myai_url="http://127.0.0.1:1/api/chat",  # unreachable -> exercises passthrough fallback
            myai_model="my-ai:latest",
            sender=sender,
            logs_dir=tmp_logs,
            denoise_enabled=True,
            smart_turn=SmartTurnDetector(enabled=True),
            profile_path=tmp_logs / "voice_profile.json",
        )
        srv = ThreadingHTTPServer(("127.0.0.1", 0), mb.make_handler(app))
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            def get_json(path: str):
                with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=5) as r:
                    return r.status, json.loads(r.read().decode("utf-8"))

            def post_json(path: str, obj: dict[str, object]):
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}{path}",
                    data=json.dumps(obj).encode("utf-8"),
                    method="POST",
                    headers={"Content-Type": "application/json"},
                )
                with urllib.request.urlopen(req, timeout=5) as r:
                    return r.status, json.loads(r.read().decode("utf-8"))

            st, health = get_json("/health")
            self.assertEqual(st, 200)
            self.assertTrue(health["ok"])
            self.assertGreater(health["keyterms_count"], 0)
            self.assertEqual(health["denoise_backend"], "ffmpeg")
            self.assertIn("smart-turn", health["smart_turn_backend"])
            self.assertIn("voice_profiles", health)

            st_v, ver = get_json("/version.json")
            self.assertEqual(st_v, 200)
            self.assertIn("versionCode", ver)

            st_m, mem = get_json("/memory")
            self.assertEqual(st_m, 200)
            self.assertGreater(mem["counts"]["terms"], 0)

            with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5) as r:
                self.assertEqual(r.status, 200)
                self.assertIn("Chita", r.read().decode("utf-8"))

            # command allowlist + cmd_ack + events
            st_c, cmd_res = post_json("/feedback", {"type": "command", "cmd": "pause", "args": {}})
            self.assertEqual(st_c, 200)
            self.assertEqual(cmd_res["cmd"], "pause")

            with self.assertRaises(urllib.error.HTTPError) as ctx:
                post_json("/feedback", {"type": "command", "cmd": "rm_rf_invalid", "args": {}})
            self.assertEqual(ctx.exception.code, 400)

            st_a, ack_res = post_json("/feedback", {"type": "cmd_ack", "cmd": "pause", "ok": True, "message": "ok"})
            self.assertEqual(st_a, 200)
            self.assertEqual(ack_res["type"], "cmd_ack")

            st_e, ev_res = get_json("/events?since=0&wait=0")
            self.assertEqual(st_e, 200)
            self.assertTrue(any(e.get("type") == "command" and e.get("cmd") == "pause" for e in ev_res["events"]))

            # /voice dry_run with 1s speech-like WAV + test_text (with denoise + smart-turn active)
            wav_bytes = mb.float32_to_wav_bytes(_make_speech_like(1.0))
            q_text = urllib.parse.quote("산타야 취타 상태 확인해줘")
            with mock.patch.object(mb, "load_glossary", return_value=(["치타", "AI 비서"], {"취타": "치타"})):
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/voice?dry_run=1&test_text={q_text}",
                    data=wav_bytes,
                    method="POST",
                    headers={"Content-Type": "audio/wav"},
                )
                with urllib.request.urlopen(req, timeout=10) as r:
                    self.assertEqual(r.status, 200)
                    vres = json.loads(r.read().decode("utf-8"))
                self.assertEqual(vres["action"], "SEND_SANTA")
                self.assertIn("치타", vres["text"])
                self.assertTrue(vres["denoise_applied"])
                self.assertIsInstance(vres["turn_complete"], bool)
                self.assertIsInstance(vres["turn_prob"], float)

            # /voice with denoise=0 bypass + spk_active=1
            req_bypass = urllib.request.Request(
                f"http://127.0.0.1:{port}/voice?dry_run=1&denoise=0&spk_active=1&test_text={q_text}",
                data=wav_bytes,
                method="POST",
                headers={"Content-Type": "audio/wav"},
            )
            with urllib.request.urlopen(req_bypass, timeout=10) as r:
                bres = json.loads(r.read().decode("utf-8"))
            self.assertFalse(bres["denoise_applied"])
            self.assertIsInstance(bres["turn_complete"], bool)

            # /voice with client=jarvis -> [자비스 HH:MM] prefix + [RAW]/[ROUTED] log
            req_jarvis = urllib.request.Request(
                f"http://127.0.0.1:{port}/voice?dry_run=1&client=jarvis&test_text={q_text}",
                data=wav_bytes,
                method="POST",
                headers={"Content-Type": "audio/wav"},
            )
            with urllib.request.urlopen(req_jarvis, timeout=10) as r:
                jres = json.loads(r.read().decode("utf-8"))
            self.assertEqual(jres["client"], "jarvis")
            self.assertTrue(str(jres["prefix"]).startswith("[자비스 "))
            self.assertEqual(jres["action"], "SEND_SANTA")

            # Verify format_santa_message prefixes
            dec = mb.RouteDecision(action="SEND_SANTA", text="테스트", reason="ok", source="my-ai", tag="[일반]")
            dt = datetime(2026, 12, 31, 3, 5, 0)
            self.assertEqual(mb.format_santa_message(dt, dec), "[치타 03:05][일반] 테스트")
            self.assertEqual(mb.format_santa_message(dt, dec, client="jarvis"), "[자비스 03:05][일반] 테스트")

            # Verify [RAW] / [ROUTED] and [자비스] appear in daily log
            log_files = list(tmp_logs.glob("*.txt"))
            self.assertTrue(log_files)
            log_txt = log_files[0].read_text(encoding="utf-8")
            self.assertIn("[자비스]", log_txt)
            self.assertIn("[RAW]", log_txt)
            self.assertIn("[ROUTED]", log_txt)
        finally:
            srv.shutdown()
            srv.server_close()
            if tmp_logs.exists():
                for p in tmp_logs.iterdir():
                    p.unlink(missing_ok=True)
                tmp_logs.rmdir()

    def test_smart_turn_incomplete_merge_and_timer_flush_and_keep_alive(self) -> None:
        # 1) keep_alive=-1 보존 검증
        src = (CHITA_DIR / "mobile_bridge.py").read_text(encoding="utf-8")
        self.assertIn('"keep_alive": -1', src)

        # 2) 미완성 발화 병합 & 타임아웃 flush 검증
        tmp_logs = CHITA_DIR / "logs" / "_test_merge_logs"
        tmp_logs.mkdir(parents=True, exist_ok=True)
        sender = mock.MagicMock()
        sender.send.return_value = (True, "sent")
        app = mb.BridgeApp(
            elevenlabs_key="dummy",
            myai_url="http://127.0.0.1:1/api/chat",
            myai_model="my-ai:latest",
            sender=sender,
            logs_dir=tmp_logs,
            denoise_enabled=False,
            smart_turn=SmartTurnDetector(enabled=False),
            smart_turn_merge_enabled=True,
            merge_hold_sec=0.25,
            profile_path=tmp_logs / "voice_profile.json",
        )
        try:
            with mock.patch.object(
                mb,
                "route_with_myai",
                side_effect=lambda txt, *_a, **_kw: mb.RouteDecision(
                    action="SEND_SANTA",
                    text=txt,
                    reason="test",
                    source="my-ai",
                    tag="[업무]",
                ),
            ):
                # 첫 조각: turn_complete=False, turn_prob=0.25 (<0.45), <80자 -> 보류
                held1, c1 = app.turn_merger.submit(
                    client="chita",
                    client_label="치타",
                    raw_text="산타야 어제 말한",
                    spk_active=False,
                    stt_sec=0.3,
                    denoise_ms=0.0,
                    denoise_applied=False,
                    turn_complete=False,
                    turn_prob=0.25,
                    turn_ms=10.0,
                    dry_run=False,
                )
                self.assertTrue(held1)
                self.assertEqual(c1.chunks, 1)
                sender.send.assert_not_called()

                # 둘째 조각 도착: 합쳐서 즉시 1회 전송
                held2, c2 = app.turn_merger.submit(
                    client="chita",
                    client_label="치타",
                    raw_text="치타봇 일정 확인해줘",
                    spk_active=False,
                    stt_sec=0.4,
                    denoise_ms=0.0,
                    denoise_applied=False,
                    turn_complete=False,
                    turn_prob=0.20,
                    turn_ms=10.0,
                    dry_run=False,
                )
                self.assertFalse(held2)
                self.assertEqual(c2.chunks, 2)
                self.assertEqual(c2.raw_text, "산타야 어제 말한 치타봇 일정 확인해줘")
                out2 = app.finalize_voice_chunk(c2, dry_run=False)
                self.assertEqual(out2["action"], "SEND_SANTA")
                self.assertEqual(out2["merged_chunks"], 2)
                sender.send.assert_called_once()
                self.assertIn("산타야 어제 말한 치타봇 일정 확인해줘", sender.send.call_args[0][0])

                # 3) 다음 조각이 안 오면 타이머 flush로 유실 없이 전송
                sender.send.reset_mock()
                held3, _ = app.turn_merger.submit(
                    client="jarvis",
                    client_label="자비스",
                    raw_text="이거 확인 좀",
                    spk_active=False,
                    stt_sec=0.2,
                    denoise_ms=0.0,
                    denoise_applied=False,
                    turn_complete=False,
                    turn_prob=0.30,
                    turn_ms=10.0,
                    dry_run=False,
                )
                self.assertTrue(held3)
                deadline = time.monotonic() + 3.0
                while sender.send.call_count == 0 and time.monotonic() < deadline:
                    time.sleep(0.05)
                sender.send.assert_called_once()
                self.assertIn("이거 확인 좀", sender.send.call_args[0][0])
                self.assertTrue(sender.send.call_args[0][0].startswith("[자비스 "))
                # 타이머 스레드가 append_daily_log까지 완료할 수 있도록 잠깐 대기 후 정리
                time.sleep(0.08)
        finally:
            app.turn_merger.flush_all()
            shutil.rmtree(tmp_logs, ignore_errors=True)

    def test_korean_incomplete_ending_heuristic_real_cutoffs_and_complete_sentences(self) -> None:
        # 2026-12-31 실주행 끊김 5건 모두 미완성 감지
        real_cutoffs = [
            "지금 내가 일하고 있는",
            "사실 내 구글 프로필에 있는 정보를 그냥 가져오면 사용자들이",
            "지금 깃허브에 쿠팡 아니다. 쿠팡이",
            "지금 근데 핸드폰 오르카 탭에서는",
            "그러면 이 영상에서 치타를 쓰는 방법이 결국 자비스를 쓰는 방법인가? 아니",
        ]
        for s in real_cutoffs:
            self.assertTrue(mb.has_incomplete_korean_ending(s), f"Expected incomplete: {s!r}")

        # 완성 문장/질문은 절대 오탐 보류되지 않음
        complete_cases = [
            "오늘 뭐야?",
            "카톡 보내줘",
            "잘 들어가셨네요",
            "내일 회의 있어",
            "확인했어",
            "괜찮습니다",
            "지금 진행해!",
            "맞아",
            "맞냐",
        ]
        for s in complete_cases:
            self.assertFalse(mb.has_incomplete_korean_ending(s), f"Expected complete: {s!r}")

    def test_borderline_turn_prob_with_korean_hint_holds_and_logs_turn_meta(self) -> None:
        self.assertEqual(mb.DEFAULT_SMART_TURN_MERGE_HOLD_SEC, 7.0)
        self.assertEqual(mb.parse_hold_sec_env(""), 7.0)
        self.assertEqual(mb.parse_hold_sec_env("7.5"), 7.5)

        tmp_logs = CHITA_DIR / "logs" / "_test_hint_logs"
        tmp_logs.mkdir(parents=True, exist_ok=True)
        sender = mock.MagicMock()
        sender.send.return_value = (True, "sent")
        app = mb.BridgeApp(
            elevenlabs_key="dummy",
            myai_url="http://127.0.0.1:1/api/chat",
            myai_model="my-ai:latest",
            sender=sender,
            logs_dir=tmp_logs,
            denoise_enabled=False,
            smart_turn=SmartTurnDetector(enabled=False),
            smart_turn_merge_enabled=True,
            merge_hold_sec=0.35,
            profile_path=tmp_logs / "voice_profile.json",
        )
        try:
            with mock.patch.object(
                mb,
                "route_with_myai",
                side_effect=lambda txt, *_a, **_kw: mb.RouteDecision(
                    action="SEND_SANTA",
                    text=txt,
                    reason="test",
                    source="my-ai",
                    tag="[일반]",
                ),
            ):
                # 1) 경계값 turn_prob=0.62 (< 0.72) + 미완성 어미('탭에서는') -> 보류!
                held1, c1 = app.turn_merger.submit(
                    client="chita",
                    client_label="치타",
                    raw_text="지금 근데 핸드폰 오르카 탭에서는",
                    spk_active=False,
                    stt_sec=0.4,
                    denoise_ms=0.0,
                    denoise_applied=False,
                    turn_complete=True,
                    turn_prob=0.62,
                    turn_ms=12.0,
                    dry_run=False,
                )
                self.assertTrue(held1)
                self.assertTrue(c1.incomplete_hint)
                self.assertTrue(c1.turn_hold)
                sender.send.assert_not_called()

                # 다음 조각 도착 -> 병합 후 전송 & 로그 필드 확인
                held2, c2 = app.turn_merger.submit(
                    client="chita",
                    client_label="치타",
                    raw_text="그거를 못하는 건가?",
                    spk_active=False,
                    stt_sec=0.3,
                    denoise_ms=0.0,
                    denoise_applied=False,
                    turn_complete=True,
                    turn_prob=0.88,
                    turn_ms=11.0,
                    dry_run=False,
                )
                self.assertFalse(held2)
                out2 = app.finalize_voice_chunk(c2, dry_run=False)
                self.assertEqual(out2["merged_chunks"], 2)
                self.assertEqual(out2["text"], "지금 근데 핸드폰 오르카 탭에서는 그거를 못하는 건가?")
                sender.send.assert_called_once()

                # 2) 완성 문장은 turn_prob=0.62여도 즉시 0초 전송
                sender.send.reset_mock()
                held3, c3 = app.turn_merger.submit(
                    client="chita",
                    client_label="치타",
                    raw_text="카톡 보내줘",
                    spk_active=False,
                    stt_sec=0.2,
                    denoise_ms=0.0,
                    denoise_applied=False,
                    turn_complete=True,
                    turn_prob=0.62,
                    turn_ms=10.0,
                    dry_run=False,
                )
                self.assertFalse(held3)
                self.assertFalse(c3.incomplete_hint)
                app.finalize_voice_chunk(c3, dry_run=False)
                sender.send.assert_called_once()

                # 로그에 turn_prob, incomplete_hint, continuation_detected, gap_sec, auto_hold_sec, auto_silence_sec, turn_hold, merged_chunks 기록 확인
                log_files = list(tmp_logs.glob("*.txt"))
                self.assertTrue(log_files)
                log_txt = log_files[0].read_text(encoding="utf-8")
                for marker in (
                    "turn_prob=",
                    "incomplete_hint=",
                    "continuation_detected=",
                    "gap_sec=",
                    "auto_hold_sec=",
                    "auto_silence_sec=",
                    "turn_hold=",
                    "hold_sec=",
                ):
                    self.assertIn(marker, log_txt)
                self.assertIn("merged_chunks=2", log_txt)

                # 3) 새 호출어 명령 도착 시 이전 보류 조각을 분리 flush해 유실 0건 보장
                sender.send.reset_mock()
                held4, _ = app.turn_merger.submit(
                    client="chita",
                    client_label="치타",
                    raw_text="쿠팡이",
                    spk_active=False,
                    stt_sec=0.2,
                    denoise_ms=0.0,
                    denoise_applied=False,
                    turn_complete=False,
                    turn_prob=0.35,
                    turn_ms=10.0,
                    dry_run=False,
                )
                self.assertTrue(held4)
                held5, c5 = app.turn_merger.submit(
                    client="chita",
                    client_label="치타",
                    raw_text="산타야 오늘 일정 알려줘",
                    spk_active=False,
                    stt_sec=0.3,
                    denoise_ms=0.0,
                    denoise_applied=False,
                    turn_complete=True,
                    turn_prob=0.85,
                    turn_ms=10.0,
                    dry_run=False,
                )
                self.assertFalse(held5)
                self.assertEqual(c5.chunks, 1)
                self.assertEqual(c5.raw_text, "산타야 오늘 일정 알려줘")
                app.finalize_voice_chunk(c5, dry_run=False)
                self.assertEqual(sender.send.call_count, 2)
        finally:
            app.turn_merger.flush_all()
            for p in tmp_logs.iterdir():
                p.unlink(missing_ok=True)
            tmp_logs.rmdir()

    def test_voice_auto_calibrator_self_analysis_persistence_and_silence_cmd(self) -> None:
        # 1) continuation 판별 (2026-12-31 실측 사례 + 비연속 완성 문장 구분)
        self.assertTrue(mb.looks_like_continuation("지금 내가 일하고 있는", "있는 거 있잖아 이거 고쳐줘"))
        self.assertTrue(mb.looks_like_continuation("지금 깃허브에 쿠팡 아니다. 쿠팡이", "이래"))
        self.assertTrue(mb.looks_like_continuation("그러면 이 영상에서 치타를 쓰는 방법이", "아니 그거 말고"))
        self.assertFalse(mb.looks_like_continuation("오늘 일정 알려줘", "내일 회의 잡아줘"))
        self.assertFalse(mb.looks_like_continuation("쿠팡이", "산타야 오늘 일정 알려줘"))

        import tempfile

        with tempfile.TemporaryDirectory() as td:
            prof_path = Path(td) / "voice_profile.json"
            logs_dir = Path(td) / "logs"
            t0 = 1_700_000_000.0
            cal = mb.VoiceAutoCalibrator(profile_path=prof_path, now_fn=lambda: t0 + 300.0)

            # 초기 콜드 스타트 값 확인 (가짜 시드 없음)
            self.assertEqual(cal.get_auto_hold_sec("chita"), 7.0)
            self.assertEqual(cal.get_auto_silence_sec("chita"), 2.4)
            # 첫 조각: "지금 내가 일하고 있는" (t=0)
            r0 = cal.observe_turn(
                client="chita",
                text="지금 내가 일하고 있는",
                incomplete_hint=True,
                turn_prob=0.60,
                now_ts=t0,
            )
            self.assertIsNone(r0["emit_silence_sec"])

            # 두 번째 조각: "있는 거 있잖아" (+11s) -> 1번째 끊김 감지, auto_hold_sec 상승 (11*1.15=12.65), silence_sec 아직 1건이라 미발행
            r1 = cal.observe_turn(
                client="chita",
                text="있는 거 있잖아",
                incomplete_hint=False,
                turn_prob=0.82,
                now_ts=t0 + 11.0,
            )
            self.assertTrue(r1["continuation_detected"])
            self.assertTrue(r1["cutoff_detected"])
            self.assertEqual(r1["gap_sec"], 11.0)
            self.assertGreater(r1["auto_hold_sec"], 7.0)
            self.assertLessEqual(r1["auto_hold_sec"], 14.0)
            self.assertIsNone(r1["emit_silence_sec"])

            # 2026-12-31 세 번째 + 네 번째: "지금 깃허브에 쿠팡 아니다. 쿠팡이" -> +26s "이래" (2번째 끊김) -> silence_sec 명령 자동 발행!
            cal.observe_turn(
                client="chita",
                text="지금 깃허브에 쿠팡 아니다. 쿠팡이",
                incomplete_hint=True,
                turn_prob=0.38,
                now_ts=t0 + 100.0,
            )
            r3 = cal.observe_turn(
                client="chita",
                text="이래",
                incomplete_hint=False,
                turn_prob=0.75,
                now_ts=t0 + 126.0,
            )
            self.assertTrue(r3["continuation_detected"])
            self.assertTrue(r3["cutoff_detected"])
            self.assertIsNotNone(r3["emit_silence_sec"])
            first_emitted_sil = float(r3["emit_silence_sec"])
            self.assertGreaterEqual(first_emitted_sil, 2.6)
            self.assertLessEqual(first_emitted_sil, 3.5)

            # dry_run=True는 절대 프로필/silence_sec를 변경하거나 명령을 발행하지 않음
            snap_before_dry = cal.snapshot()["chita"]
            r_dry = cal.observe_turn(
                client="chita",
                text="근데 이것도 테스트야",
                incomplete_hint=False,
                turn_prob=0.30,
                now_ts=t0 + 300.0,
                dry_run=True,
            )
            self.assertIsNone(r_dry["emit_silence_sec"])
            self.assertEqual(cal.snapshot()["chita"], snap_before_dry)

            # jarvis 프로필은 chita와 완전히 독립 유지
            self.assertEqual(cal.get_auto_hold_sec("jarvis"), 7.0)
            self.assertEqual(cal.get_auto_silence_sec("jarvis"), 2.4)

            # 쿨다운(120초) 이내 연속 끊김 시 추가 silence_sec 명령 억제 확인
            cal.observe_turn(
                client="chita",
                text="내가 일하는",
                incomplete_hint=True,
                turn_prob=0.35,
                now_ts=t0 + 150.0,
            )
            r4 = cal.observe_turn(
                client="chita",
                text="거 말고",
                incomplete_hint=False,
                turn_prob=0.80,
                now_ts=t0 + 160.0,
            )
            self.assertIsNone(r4["emit_silence_sec"])

            # 디스크 영속화(재기동 복원) 검증
            reloaded = mb.VoiceAutoCalibrator(profile_path=prof_path, now_fn=lambda: t0 + 300.0)
            self.assertEqual(reloaded.get_auto_hold_sec("chita"), cal.get_auto_hold_sec("chita"))
            self.assertEqual(reloaded.get_auto_silence_sec("chita"), first_emitted_sil)
            self.assertEqual(reloaded.snapshot()["chita"]["cutoff_samples"], 3)

            # 15회 연속 깔끔한 완성 발화 -> auto_hold_sec -0.5s 및 auto_silence_sec -0.2s 완화 + 120s 이후 명령 재발행
            base_hold = reloaded.get_auto_hold_sec("chita")
            emitted_decay = None
            for i in range(15):
                res_c = reloaded.observe_turn(
                    client="chita",
                    text=f"오늘 일정 {i}번 확인해줘",
                    incomplete_hint=False,
                    turn_prob=0.92,
                    now_ts=t0 + 400.0 + i * 60.0,
                )
                if res_c["emit_silence_sec"] is not None:
                    emitted_decay = res_c["emit_silence_sec"]
            self.assertEqual(reloaded.get_auto_hold_sec("chita"), round(max(3.5, base_hold - 0.5), 2))
            self.assertEqual(reloaded.get_auto_silence_sec("chita"), round(max(1.5, first_emitted_sil - 0.2), 2))
            self.assertEqual(emitted_decay, reloaded.get_auto_silence_sec("chita"))

            # 롤링 윈도우 상한(MAX_CUTOFF_GAPS_WINDOW = 100) 검증
            self.assertEqual(mb.MAX_CUTOFF_GAPS_WINDOW, 100)
            wt = 2_000_000_000.0
            win_cal = mb.VoiceAutoCalibrator(profile_path=Path(td) / "window_100.json", now_fn=lambda: wt)
            for idx in range(105):
                win_cal.observe_turn(
                    client="chita",
                    text="내가 지금 일하고 있는",
                    incomplete_hint=True,
                    turn_prob=0.40,
                    now_ts=wt,
                )
                wt += 5.0 + (idx % 5)
                win_cal.observe_turn(
                    client="chita",
                    text="있는 거 있잖아",
                    incomplete_hint=False,
                    turn_prob=0.90,
                    now_ts=wt,
                )
                wt += 50.0
            win_snap = win_cal.snapshot()["chita"]
            self.assertEqual(win_snap["cutoff_samples"], 100)
            self.assertEqual(len(win_snap["cutoff_gaps_sec"]), 100)

            # BridgeApp 통합: 실제 EventHub에 command(cmd="silence_sec") 큐잉 및 /health voice_profiles 노출 확인
            sender = mock.MagicMock()
            sender.send.return_value = (True, "sent")
            app = mb.BridgeApp(
                elevenlabs_key="dummy",
                myai_url="http://127.0.0.1:1/api/chat",
                myai_model="my-ai:latest",
                sender=sender,
                logs_dir=logs_dir,
                denoise_enabled=False,
                smart_turn=SmartTurnDetector(enabled=False),
                profile_path=Path(td) / "bridge_profile.json",
            )
            try:
                with mock.patch.object(
                    mb,
                    "route_with_myai",
                    side_effect=lambda txt, *_a, **_kw: mb.RouteDecision(
                        action="SEND_SANTA",
                        text=txt,
                        reason="test",
                        source="my-ai",
                        tag="[일반]",
                    ),
                ):
                    ts_base = time.time() - 50.0
                    c_a = mb.PendingTurnChunk("chita", "치타", "지금 내가 일하고 있는", 1, False, 0.2, 0.0, False, True, 0.75, 5.0, True, False, 7.0, ts_base)
                    c_b = mb.PendingTurnChunk("chita", "치타", "있는 거 있잖아", 1, False, 0.2, 0.0, False, True, 0.85, 5.0, False, False, 7.0, ts_base + 11.0)
                    c_c = mb.PendingTurnChunk("chita", "치타", "쿠팡이", 1, False, 0.2, 0.0, False, False, 0.40, 5.0, True, False, 7.0, ts_base + 25.0)
                    c_d = mb.PendingTurnChunk("chita", "치타", "이래", 1, False, 0.2, 0.0, False, True, 0.80, 5.0, False, False, 7.0, ts_base + 37.0)
                    for ck in (c_a, c_b, c_c, c_d):
                        app.finalize_voice_chunk(ck, dry_run=False)
                    _, _, evs = app.events.wait_since(0, wait_sec=0)
                    sil_cmds = [e for e in evs if e.get("type") == "command" and e.get("cmd") == "silence_sec"]
                    self.assertTrue(sil_cmds, f"Expected auto silence_sec command in events, got {evs}")
                    self.assertGreaterEqual(float(sil_cmds[0]["args"]["sec"]), 2.6)
                    self.assertGreater(app.current_hold_sec("chita"), 7.0)
            finally:
                app.turn_merger.flush_all()

    def test_daily_weekly_weighted_blend_and_legacy_migration(self) -> None:
        import tempfile

        # 기준일: 2026-12-31 12:00:00 로컬 시각
        day_noon = datetime(2026, 12, 31, 12, 0, 0).timestamp()
        day_3_ago = day_noon - 3 * 86400
        day_10_ago = day_noon - 10 * 86400

        with tempfile.TemporaryDirectory() as td:
            # 1) 레거시 float-only cutoff_gaps_sec + clean_complete_count 무손실 마이그레이션
            legacy_path = Path(td) / "legacy_profile.json"
            legacy_payload = {
                "version": 1,
                "clients": {
                    "chita": {
                        "last_sent_ts": day_noon - 60.0,
                        "last_sent_text": "테스트 발화",
                        "last_incomplete_hint": False,
                        "last_turn_prob": 0.91,
                        "cutoff_gaps_sec": [8.0, 10.0],
                        "clean_complete_count": 7,
                        "auto_hold_sec": 11.5,
                        "auto_silence_sec": 2.8,
                        "last_emitted_silence_sec": 2.8,
                    }
                },
            }
            legacy_path.write_text(json.dumps(legacy_payload), encoding="utf-8")
            mig = mb.VoiceAutoCalibrator(profile_path=legacy_path, now_fn=lambda: day_noon)
            snap_mig = mig.snapshot()["chita"]
            self.assertEqual(snap_mig["clean_complete_count"], 7)
            self.assertEqual(snap_mig["daily_samples"], 2)
            self.assertEqual(snap_mig["weekly_samples"], 2)
            self.assertEqual(snap_mig["daily_weight"], 1.0)
            self.assertEqual(snap_mig["blended_p75_sec"], snap_mig["daily_p75_sec"])
            for field_name in (
                "daily_samples",
                "daily_p75_sec",
                "weekly_samples",
                "weekly_p75_sec",
                "blended_p75_sec",
                "daily_weight",
                "auto_hold_sec",
                "auto_silence_sec",
                "clean_complete_count",
                "cutoff_samples",
                "last_emitted_silence_sec",
            ):
                self.assertIn(field_name, snap_mig)

            # 2) 10일 전 샘플 프루닝 + 3일 전 주간(0건 일간 -> 100% weekly) + 1~2건 일간(0.35/0.65) + 3+건 일간(0.65/0.35)
            blend_path = Path(td) / "blend_profile.json"
            blend_payload = {
                "version": 2,
                "clients": {
                    "chita": {
                        "cutoff_events": [
                            {"ts": day_10_ago, "gap_sec": 30.0},      # 7일 초과 -> 프루닝 대상
                            {"ts": day_3_ago, "gap_sec": 4.0},        # 주간 유지
                            {"ts": day_3_ago + 100.0, "gap_sec": 4.0},
                            {"ts": day_3_ago + 200.0, "gap_sec": 4.0},
                        ],
                        "clean_complete_count": 2,
                        "auto_hold_sec": 4.6,
                        "auto_silence_sec": 2.4,
                    }
                },
            }
            blend_path.write_text(json.dumps(blend_payload), encoding="utf-8")
            cal = mb.VoiceAutoCalibrator(profile_path=blend_path, now_fn=lambda: day_noon)

            # Case A: 일간 0건 + 주간 3건(모두 4.0s, 10일전 30.0s는 프루닝됨) -> 100% weekly
            s0 = cal.snapshot()["chita"]
            self.assertEqual(s0["daily_samples"], 0)
            self.assertIsNone(s0["daily_p75_sec"])
            self.assertEqual(s0["weekly_samples"], 3)
            self.assertEqual(s0["weekly_p75_sec"], 4.0)
            self.assertEqual(s0["blended_p75_sec"], 4.0)
            self.assertEqual(s0["daily_weight"], 0.0)

            # Case B: 오늘(일간) 1건 (12.0s 끊김) 추가 -> daily=1, weekly=4 -> weight=0.35
            cal.observe_turn(client="chita", text="내가 일하고 있는", incomplete_hint=True, turn_prob=0.40, now_ts=day_noon + 10.0)
            r1 = cal.observe_turn(client="chita", text="있는 거", incomplete_hint=False, turn_prob=0.88, now_ts=day_noon + 22.0)
            self.assertEqual(r1["daily_samples"], 1)
            self.assertEqual(r1["weekly_samples"], 4)
            self.assertEqual(r1["daily_weight"], 0.35)
            expected_b1 = round(0.35 * r1["daily_p75_sec"] + 0.65 * r1["weekly_p75_sec"], 2)
            self.assertEqual(r1["blended_p75_sec"], expected_b1)
            self.assertEqual(r1["auto_hold_sec"], round(max(3.5, min(14.0, expected_b1 * 1.15)), 2))

            # dry_run=True 는 일간/주간 통계를 전혀 바꾸지 않음
            raw_before_dry = blend_path.read_text(encoding="utf-8")
            cal.observe_turn(client="chita", text="그거 말고", incomplete_hint=False, turn_prob=0.20, now_ts=day_noon + 40.0, dry_run=True)
            self.assertEqual(blend_path.read_text(encoding="utf-8"), raw_before_dry)

            # Case C: 오늘 2건 더 추가해 총 daily=3 (12.0s x 3) -> weight=0.65 로 가중치 전환
            cal.observe_turn(client="chita", text="쿠팡이", incomplete_hint=True, turn_prob=0.35, now_ts=day_noon + 100.0)
            cal.observe_turn(client="chita", text="이래", incomplete_hint=False, turn_prob=0.85, now_ts=day_noon + 112.0)
            cal.observe_turn(client="chita", text="오르카 탭에서는", incomplete_hint=True, turn_prob=0.35, now_ts=day_noon + 200.0)
            r3 = cal.observe_turn(client="chita", text="그거를 해줘", incomplete_hint=False, turn_prob=0.85, now_ts=day_noon + 212.0)
            self.assertEqual(r3["daily_samples"], 3)
            self.assertEqual(r3["weekly_samples"], 6)
            self.assertEqual(r3["daily_weight"], 0.65)
            expected_b3 = round(0.65 * r3["daily_p75_sec"] + 0.35 * r3["weekly_p75_sec"], 2)
            self.assertEqual(r3["blended_p75_sec"], expected_b3)
            self.assertEqual(r3["auto_hold_sec"], round(max(3.5, min(14.0, expected_b3 * 1.15)), 2))


class JarvisMicCentralBridgeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        raw_env = os.environ.get("JARVIS_MIC_PATH", "").strip()
        candidates = [
            Path(raw_env) if raw_env else None,
            CHITA_DIR / "desktop" / "jarvis_mic.py",
            CHITA_DIR.parent / "jarvis_mic" / "jarvis_mic.py",
        ]
        jarvis_path = next((p for p in candidates if p is not None and p.is_file()), None)
        if jarvis_path is None:
            raise unittest.SkipTest("desktop/jarvis_mic.py not present")
        spec = importlib.util.spec_from_file_location("jarvis_mic_test_mod", jarvis_path)
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        sys.modules["jarvis_mic_test_mod"] = mod
        spec.loader.exec_module(mod)
        cls.jm = mod

    def _make_worker(self, tmp_logs: Path, *, post_fn):
        jm = self.jm
        reporter = jm.StatusReporter(tmp_logs)
        spk_mon = mock.MagicMock()
        spk_mon.enabled = True
        whisper_prov = mock.MagicMock()
        sender = mock.MagicMock()
        sender.dry_run = False
        sender.send.return_value = (True, "sent")
        worker = jm.ContinuousVadWorker(
            elevenlabs_key="dummy-key",
            scribe_model="scribe_v2",
            whisper_provider=whisper_prov,
            speaker_monitor=spk_mon,
            myai_url="http://127.0.0.1:1/api/chat",
            myai_model="my-ai:latest",
            sender=sender,
            logs_dir=tmp_logs,
            frame_queue=queue.Queue(),
            reporter=reporter,
            language="ko",
            initial_prompt="",
            vad_threshold=0.0055,
            central_bridge_url="http://100.64.0.1:8798",
            central_bridge_enabled=True,
            central_bridge_post_fn=post_fn,
        )
        chunk = _make_speech_like(1.0)
        for i in range(10):
            frame = chunk[i * 1600 : (i + 1) * 1600]
            worker.speech_frames.append(frame)
            worker.speech_mic_rms.append(0.05)
            worker.speech_spk_peaks.append(0.0)
        worker.speech_trigger_idx = 0
        worker.silence_frames = 0
        return worker, sender, reporter

    def test_post_voice_to_central_bridge_request_format(self) -> None:
        jm = self.jm
        captured = {}

        def fake_urlopen(req: urllib.request.Request, timeout: float = 20.0):
            captured["url"] = req.full_url
            captured["ctype"] = req.get_header("Content-type")
            captured["client"] = req.get_header("X-chita-client")
            captured["spk"] = req.get_header("X-spk-active")
            captured["bytes"] = req.data
            return _DummyResp({"ok": True, "action": "SEND_SANTA", "text": "안녕", "delivered": True})

        out = jm.post_voice_to_central_bridge(
            _make_speech_like(0.5),
            bridge_url="http://100.64.0.1:8798",
            spk_active=True,
            client="jarvis",
            dry_run=True,
            urlopen_fn=fake_urlopen,
        )
        self.assertTrue(out["ok"])
        self.assertIn("client=jarvis", captured["url"])
        self.assertIn("spk_active=1", captured["url"])
        self.assertIn("dry_run=1", captured["url"])
        self.assertEqual(captured["ctype"], "audio/wav")
        self.assertEqual(captured["client"], "jarvis")
        self.assertEqual(captured["spk"], "1")
        self.assertTrue(captured["bytes"].startswith(b"RIFF"))

    def test_central_bridge_success_prevents_double_send(self) -> None:
        tmp_logs = CHITA_DIR / "logs" / "_test_jm_ok"
        tmp_logs.mkdir(parents=True, exist_ok=True)
        try:
            def ok_post(*_args, **_kwargs):
                return {
                    "ok": True,
                    "action": "SEND_SANTA",
                    "tag": "[업무]",
                    "text": "치타봇 확인",
                    "reason": "ok",
                    "delivered": True,
                    "stt_sec": 0.42,
                    "denoise_ms": 40.0,
                    "turn_prob": 0.91,
                }

            worker, sender, _ = self._make_worker(tmp_logs, post_fn=ok_post)
            worker._finalize_segment(min_speech_sec=0.3)
            sender.send.assert_not_called()
            self.assertEqual(len(worker.recent_buffer), 1)
            self.assertTrue(worker.recent_buffer[0].sent)
            self.assertEqual(worker.recent_buffer[0].text, "치타봇 확인")
        finally:
            for p in tmp_logs.iterdir():
                p.unlink(missing_ok=True)
            tmp_logs.rmdir()

    def test_central_bridge_failure_falls_back_to_local_pipeline(self) -> None:
        jm = self.jm
        tmp_logs = CHITA_DIR / "logs" / "_test_jm_fb"
        tmp_logs.mkdir(parents=True, exist_ok=True)
        try:
            def failing_post(*_args, **_kwargs):
                raise RuntimeError("HTTP 502")

            worker, sender, _ = self._make_worker(tmp_logs, post_fn=failing_post)
            with (
                mock.patch.object(jm, "transcribe_primary_with_fallback", return_value=("산타야 테스트", "Scribe", 0.5)),
                mock.patch.object(
                    jm,
                    "route_with_myai",
                    return_value=jm.RouteDecision(action="SEND_SANTA", text="산타야 테스트", reason="ok", source="my-ai", tag="[일반]"),
                ),
            ):
                worker._finalize_segment(min_speech_sec=0.3)

            sender.send.assert_called_once()
            sent_msg = sender.send.call_args[0][0]
            self.assertTrue(sent_msg.startswith("[자비스 "))
            debug_txt = (tmp_logs / "debug.log").read_text(encoding="utf-8")
            self.assertIn("[중앙브릿지 폴백]", debug_txt)
        finally:
            for p in tmp_logs.iterdir():
                p.unlink(missing_ok=True)
            tmp_logs.rmdir()


if __name__ == "__main__":
    unittest.main(verbosity=2)
