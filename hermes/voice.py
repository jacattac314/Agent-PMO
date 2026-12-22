"""Local-first voice input pipeline (POST /chat/voice -> local STT -> dispatch_turn(), audio discarded)."""

from __future__ import annotations

import abc
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from hermes.redaction import redact_text

ALLOWED_AUDIO_TYPES = frozenset(
    {
        "audio/webm",
        "audio/wav",
        "audio/x-wav",
        "audio/ogg",
        "audio/mp4",
        "audio/mpeg",
        "application/octet-stream",
    }
)
MAX_AUDIO_BYTES = 15 * 1024 * 1024  # 15 MB push-to-talk clip cap


@dataclass(frozen=True)
class TranscriptionResult:
    engine: str
    transcript: str
    duration_ms: float
    ok: bool = True
    error: str = ""


class LocalSTTBackend(abc.ABC):
    name: str

    @abc.abstractmethod
    def available(self) -> bool:
        raise NotImplementedError

    @abc.abstractmethod
    def transcribe_file(self, audio_path: Path) -> TranscriptionResult:
        raise NotImplementedError


class MLXWhisperBackend(LocalSTTBackend):
    """Apple Silicon local mlx-whisper CLI backend (zero cloud calls)."""

    name = "mlx-whisper"

    def __init__(self, *, binary: str = "mlx_whisper", model: str = "mlx-community/whisper-small-mlx") -> None:
        self.binary = binary
        self.model = model

    def available(self) -> bool:
        return bool(shutil.which(self.binary))

    def transcribe_file(self, audio_path: Path) -> TranscriptionResult:
        t0 = time.perf_counter()
        if not self.available():
            return TranscriptionResult(self.name, "", 0.0, ok=False, error=f"'{self.binary}' not installed")
        proc = subprocess.run(
            [self.binary, str(audio_path), "--model", self.model, "--output-format", "txt"],
            capture_output=True,
            text=True,
            timeout=120,
            shell=False,
        )
        ms = round((time.perf_counter() - t0) * 1000.0, 2)
        if proc.returncode != 0:
            return TranscriptionResult(self.name, "", ms, ok=False, error=redact_text(proc.stderr.strip()))
        return TranscriptionResult(self.name, proc.stdout.strip(), ms, ok=bool(proc.stdout.strip()))


class WhisperCppBackend(LocalSTTBackend):
    """Cross-platform local whisper.cpp CLI backend (zero cloud calls)."""

    name = "whisper.cpp"

    def __init__(self, *, binary: str = "whisper-cli", model_path: str = "") -> None:
        self.binary = binary
        self.model_path = model_path

    def available(self) -> bool:
        return bool(shutil.which(self.binary)) and bool(self.model_path and Path(self.model_path).is_file())

    def transcribe_file(self, audio_path: Path) -> TranscriptionResult:
        t0 = time.perf_counter()
        if not self.available():
            return TranscriptionResult(self.name, "", 0.0, ok=False, error="whisper-cli or model file unavailable")
        proc = subprocess.run(
            [self.binary, "-m", self.model_path, "-f", str(audio_path), "--no-timestamps"],
            capture_output=True,
            text=True,
            timeout=120,
            shell=False,
        )
        ms = round((time.perf_counter() - t0) * 1000.0, 2)
        if proc.returncode != 0:
            return TranscriptionResult(self.name, "", ms, ok=False, error=redact_text(proc.stderr.strip()))
        return TranscriptionResult(self.name, proc.stdout.strip(), ms, ok=bool(proc.stdout.strip()))


class FakeVoiceBackend(LocalSTTBackend):
    """Deterministic local STT backend for automated tests and benchmarks."""

    def __init__(
        self,
        *,
        name: str = "mlx-whisper-fake",
        transcript_fn: Callable[[bytes], str] | None = None,
        simulated_latency_ms: float = 0.0,
    ) -> None:
        self.name = name
        self.transcript_fn = transcript_fn
        self.simulated_latency_ms = simulated_latency_ms
        self.last_temp_path: Path | None = None

    def available(self) -> bool:
        return True

    def transcribe_file(self, audio_path: Path) -> TranscriptionResult:
        self.last_temp_path = audio_path
        t0 = time.perf_counter()
        data = audio_path.read_bytes()
        if self.simulated_latency_ms > 0:
            time.sleep(self.simulated_latency_ms / 1000.0)
        text = self.transcript_fn(data) if self.transcript_fn else data.decode("utf-8", errors="ignore").strip()
        ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return TranscriptionResult(self.name, text, ms, ok=bool(text), error="" if text else "empty transcript")


def word_error_rate(reference: str, hypothesis: str) -> float:
    """Compute standard Levenshtein Word Error Rate (WER) for STT engine benchmarking."""
    ref_words = reference.lower().split()
    hyp_words = hypothesis.lower().split()
    if not ref_words:
        return 0.0 if not hyp_words else 1.0
    dp = [[0] * (len(hyp_words) + 1) for _ in range(len(ref_words) + 1)]
    for i in range(len(ref_words) + 1):
        dp[i][0] = i
    for j in range(len(hyp_words) + 1):
        dp[0][j] = j
    for i in range(1, len(ref_words) + 1):
        for j in range(1, len(hyp_words) + 1):
            cost = 0 if ref_words[i - 1] == hyp_words[j - 1] else 1
            dp[i][j] = min(dp[i - 1][j] + 1, dp[i][j - 1] + 1, dp[i - 1][j - 1] + cost)
    return round(dp[len(ref_words)][len(hyp_words)] / len(ref_words), 4)


class VoicePipeline:
    """Processes audio locally, discards raw audio immediately, and routes transcript through normal dispatch."""

    def __init__(self, backend: LocalSTTBackend) -> None:
        self.backend = backend

    def transcribe_and_discard(
        self,
        audio_bytes: bytes,
        *,
        content_type: str = "audio/webm",
        suffix: str = ".webm",
    ) -> dict[str, Any]:
        ctype = (content_type or "audio/webm").split(";")[0].strip().lower()
        if ctype not in ALLOWED_AUDIO_TYPES:
            raise ValueError(f"Unsupported audio content_type '{ctype}'")
        if not audio_bytes:
            raise ValueError("Audio payload is empty")
        if len(audio_bytes) > MAX_AUDIO_BYTES:
            raise ValueError(f"Audio payload exceeds {MAX_AUDIO_BYTES} byte limit")

        safe_suffix = suffix if suffix.startswith(".") and len(suffix) <= 8 else ".bin"
        tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(prefix="hermes_voice_", suffix=safe_suffix, delete=False) as tf:
                tf.write(audio_bytes)
                tmp_path = Path(tf.name)
            res = self.backend.transcribe_file(tmp_path)
        finally:
            # Privacy constraint (docs/voice-cli.md): audio is processed and immediately discarded.
            if tmp_path is not None and tmp_path.exists():
                tmp_path.unlink(missing_ok=True)

        return {
            "ok": res.ok,
            "engine": res.engine,
            "transcript": redact_text(res.transcript),
            "duration_ms": res.duration_ms,
            "error": res.error,
            "audio_discarded": tmp_path is None or not tmp_path.exists(),
        }

    @staticmethod
    def benchmark(
        audio_bytes: bytes,
        backends: list[LocalSTTBackend],
        *,
        expected_transcript: str,
    ) -> list[dict[str, Any]]:
        """Benchmark local STT candidates (e.g. mlx-whisper vs whisper.cpp) on latency and WER."""
        rows: list[dict[str, Any]] = []
        for backend in backends:
            pipe = VoicePipeline(backend)
            res = pipe.transcribe_and_discard(audio_bytes)
            wer = word_error_rate(expected_transcript, res["transcript"]) if res["ok"] else 1.0
            rows.append(
                {
                    "engine": backend.name,
                    "ok": res["ok"],
                    "duration_ms": res["duration_ms"],
                    "wer": wer,
                    "transcript": res["transcript"],
                    "error": res["error"],
                }
            )
        rows.sort(key=lambda r: (not r["ok"], r["wer"], r["duration_ms"]))
        return rows
