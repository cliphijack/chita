"""pipecat-ai/smart-turn-v3 ONNX 기반 서버 사이드 말 끝맺음(턴 완료) 감지기."""

from __future__ import annotations

from dataclasses import dataclass
import os
import threading
import time

import numpy as np

SAMPLE_RATE = 16000
MAX_CONTEXT_SECONDS = 8
MAX_CONTEXT_SAMPLES = SAMPLE_RATE * MAX_CONTEXT_SECONDS
DEFAULT_REPO_ID = "pipecat-ai/smart-turn-v3"
DEFAULT_MODEL_FILE = "smart-turn-v3.2-cpu.onnx"
DEFAULT_THRESHOLD = 0.5


def env_flag(name: str, default: bool = True) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return default
    return raw in ("1", "true", "yes", "on")


@dataclass(frozen=True)
class TurnPrediction:
    available: bool
    turn_complete: bool | None
    turn_prob: float | None
    latency_ms: float
    backend: str
    error: str = ""


class SmartTurnDetector:
    """Whisper Tiny 기반 smart-turn-v3.2 CPU ONNX 추론 래퍼 (비차단·무예외 폴백)."""

    def __init__(
        self,
        *,
        enabled: bool | None = None,
        repo_id: str | None = None,
        model_file: str | None = None,
        threshold: float | None = None,
    ) -> None:
        self.enabled = env_flag("ENABLE_SMART_TURN", True) if enabled is None else enabled
        self.repo_id = repo_id or os.environ.get("SMART_TURN_REPO", DEFAULT_REPO_ID).strip() or DEFAULT_REPO_ID
        self.model_file = (
            model_file or os.environ.get("SMART_TURN_FILE", DEFAULT_MODEL_FILE).strip() or DEFAULT_MODEL_FILE
        )
        if threshold is not None:
            self.threshold = float(threshold)
        else:
            try:
                self.threshold = float(os.environ.get("SMART_TURN_THRESHOLD", str(DEFAULT_THRESHOLD)))
            except ValueError:
                self.threshold = DEFAULT_THRESHOLD

        self._lock = threading.Lock()
        self._session = None
        self._feature_extractor = None
        self._input_name = "input_features"
        self._load_error = ""
        self._warming = False

    @property
    def backend_status(self) -> str:
        if not self.enabled:
            return "disabled"
        if self._session is not None and self._feature_extractor is not None:
            return "smart-turn-v3.2-cpu"
        if self._load_error:
            return f"unavailable ({self._load_error})"
        if self._warming:
            return "smart-turn-v3.2-cpu (warming)"
        return "smart-turn-v3.2-cpu (lazy)"

    def warmup_async(self) -> None:
        if not self.enabled:
            return
        if self._session is not None or self._warming:
            return
        self._warming = True
        t = threading.Thread(target=self._warmup_worker, name="smart-turn-warmup", daemon=True)
        t.start()

    def _warmup_worker(self) -> None:
        try:
            self._ensure_loaded()
            if self._session is not None:
                self.predict(np.zeros(SAMPLE_RATE, dtype=np.float32))
        finally:
            self._warming = False

    def _ensure_loaded(self) -> bool:
        if not self.enabled:
            return False
        if self._session is not None and self._feature_extractor is not None:
            return True

        with self._lock:
            if self._session is not None and self._feature_extractor is not None:
                return True
            if self._load_error:
                return False
            try:
                from huggingface_hub import hf_hub_download
                import onnxruntime as ort
                from transformers import WhisperFeatureExtractor

                try:
                    model_path = hf_hub_download(
                        repo_id=self.repo_id,
                        filename=self.model_file,
                        local_files_only=True,
                    )
                except Exception:
                    model_path = hf_hub_download(
                        repo_id=self.repo_id,
                        filename=self.model_file,
                    )

                so = ort.SessionOptions()
                so.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
                so.inter_op_num_threads = 1
                so.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL

                session = ort.InferenceSession(
                    model_path,
                    providers=["CPUExecutionProvider"],
                    sess_options=so,
                )
                feature_extractor = WhisperFeatureExtractor(chunk_length=MAX_CONTEXT_SECONDS)
                self._input_name = session.get_inputs()[0].name
                self._feature_extractor = feature_extractor
                self._session = session
                return True
            except Exception as exc:
                self._load_error = str(exc)[:120]
                return False

    @staticmethod
    def _prepare_audio(audio: np.ndarray) -> np.ndarray:
        arr = np.asarray(audio, dtype=np.float32).reshape(-1)
        if arr.size == 0:
            return np.zeros(MAX_CONTEXT_SAMPLES, dtype=np.float32)
        max_abs = float(np.max(np.abs(arr)))
        if max_abs > 1.0:
            arr = arr / max_abs
        if arr.size > MAX_CONTEXT_SAMPLES:
            return arr[-MAX_CONTEXT_SAMPLES:]
        if arr.size < MAX_CONTEXT_SAMPLES:
            return np.pad(arr, (MAX_CONTEXT_SAMPLES - arr.size, 0), mode="constant")
        return arr

    def predict(self, audio: np.ndarray) -> TurnPrediction:
        if not self.enabled:
            return TurnPrediction(
                available=False,
                turn_complete=None,
                turn_prob=None,
                latency_ms=0.0,
                backend="disabled",
            )
        if not self._ensure_loaded():
            return TurnPrediction(
                available=False,
                turn_complete=None,
                turn_prob=None,
                latency_ms=0.0,
                backend=self.backend_status,
                error=self._load_error,
            )

        t0 = time.perf_counter()
        try:
            prepared = self._prepare_audio(audio)
            inputs = self._feature_extractor(
                prepared,
                sampling_rate=SAMPLE_RATE,
                return_tensors="np",
                padding="max_length",
                max_length=MAX_CONTEXT_SAMPLES,
                truncation=True,
                do_normalize=True,
            )
            feats = inputs.input_features.astype(np.float32)
            if feats.ndim == 2:
                feats = np.expand_dims(feats, axis=0)
            outputs = self._session.run(None, {self._input_name: feats})
            prob = float(outputs[0][0].item())
            prob = max(0.0, min(1.0, prob))
            latency_ms = (time.perf_counter() - t0) * 1000.0
            return TurnPrediction(
                available=True,
                turn_complete=bool(prob >= self.threshold),
                turn_prob=round(prob, 4),
                latency_ms=round(latency_ms, 2),
                backend="smart-turn-v3.2-cpu",
            )
        except Exception as exc:
            latency_ms = (time.perf_counter() - t0) * 1000.0
            return TurnPrediction(
                available=False,
                turn_complete=None,
                turn_prob=None,
                latency_ms=round(latency_ms, 2),
                backend="error",
                error=str(exc)[:120],
            )
