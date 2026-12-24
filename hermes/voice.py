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


class MLXAudioParakeetBackend(LocalSTTBackend):
    """Apple Silicon `mlx-audio` / `parakeet-mlx` backend (~2-6x faster than Whisper with lower English WER).

    Supports:
    - Warm local `mlx-audio` HTTP server (`http://127.0.0.1:8000/v1/audio/transcriptions`) to avoid per-request cold-start weight loads.
    - Direct `parakeet-mlx` CLI fallback when the local server is not running.
    Strictly local loopback only (zero cloud calls).
    """

    name = "parakeet-mlx"

    def __init__(
        self,
        *,
        server_url: str = "http://127.0.0.1:8000",
        binary: str = "parakeet-mlx",
        model: str = "mlx-community/parakeet-tdt-0.6b-v3",
        http_post_fn: Callable[[str, Path, str, int], tuple[int, str]] | None = None,
    ) -> None:
        self.server_url = server_url.rstrip("/")
        self.binary = binary
        self.model = model
        self._http_post_fn = http_post_fn

    def _server_reachable(self) -> bool:
        import urllib.request

        try:
            with urllib.request.urlopen(f"{self.server_url}/health", timeout=1) as resp:
                return 200 <= int(resp.status) < 300
        except Exception:
            return False

    def available(self) -> bool:
        return bool(self._http_post_fn) or self._server_reachable() or bool(shutil.which(self.binary))

    def _transcribe_via_server(self, audio_path: Path) -> TranscriptionResult | None:
        import json
        import urllib.request
        import uuid

        t0 = time.perf_counter()
        url = f"{self.server_url}/v1/audio/transcriptions"
        try:
            if self._http_post_fn is not None:
                status, body = self._http_post_fn(url, audio_path, self.model, 60)
            else:
                boundary = f"----HermesVoice{uuid.uuid4().hex}"
                audio_bytes = audio_path.read_bytes()
                parts = [
                    f"--{boundary}\r\nContent-Disposition: form-data; name=\"model\"\r\n\r\n{self.model}\r\n".encode("utf-8"),
                    (
                        f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"{audio_path.name}\"\r\n"
                        "Content-Type: application/octet-stream\r\n\r\n"
                    ).encode("utf-8")
                    + audio_bytes
                    + b"\r\n",
                    f"--{boundary}--\r\n".encode("utf-8"),
                ]
                req = urllib.request.Request(
                    url,
                    data=b"".join(parts),
                    headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=60) as resp:
                    status = int(resp.status)
                    body = resp.read().decode("utf-8", errors="replace")
            ms = round((time.perf_counter() - t0) * 1000.0, 2)
            if 200 <= status < 300:
                parsed = json.loads(body) if body.strip().startswith("{") else {"text": body}
                text = str(parsed.get("text", "")).strip()
                return TranscriptionResult(f"{self.name}-server", text, ms, ok=bool(text), error="" if text else "empty transcript")
        except Exception:
            return None
        return None

    def transcribe_file(self, audio_path: Path) -> TranscriptionResult:
        if self._http_post_fn is not None or self._server_reachable():
            srv_res = self._transcribe_via_server(audio_path)
            if srv_res is not None:
                return srv_res
        t0 = time.perf_counter()
        if not shutil.which(self.binary):
            return TranscriptionResult(self.name, "", 0.0, ok=False, error=f"'{self.binary}' and local mlx-audio server unavailable")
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


def normalize_audio_to_wav16k(src_path: Path) -> Path | None:
    """Normalize iOS Safari MP4/AAC or WebM/Opus audio to 16kHz mono WAV via `ffmpeg` if installed."""
    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin or src_path.suffix.lower() == ".wav":
        return None
    out_path = src_path.with_suffix(".norm16k.wav")
    try:
        proc = subprocess.run(
            [ffmpeg_bin, "-y", "-i", str(src_path), "-ar", "16000", "-ac", "1", str(out_path)],
            capture_output=True,
            timeout=30,
            shell=False,
        )
        if proc.returncode == 0 and out_path.is_file() and out_path.stat().st_size > 0:
            return out_path
    except Exception:
        pass
    out_path.unlink(missing_ok=True)
    return None


def select_default_voice_backend() -> LocalSTTBackend:
    """Select the best available local Apple Silicon / cross-platform STT backend."""
    parakeet = MLXAudioParakeetBackend()
    if parakeet.available():
        return parakeet
    mlx_legacy = MLXWhisperBackend()
    if mlx_legacy.available():
        return mlx_legacy
    return parakeet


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
        normalize_audio: bool | None = None,
    ) -> dict[str, Any]:
        ctype = (content_type or "audio/webm").split(";")[0].strip().lower()
        if ctype not in ALLOWED_AUDIO_TYPES:
            raise ValueError(f"Unsupported audio content_type '{ctype}'")
        if not audio_bytes:
            raise ValueError("Audio payload is empty")
        if len(audio_bytes) > MAX_AUDIO_BYTES:
            raise ValueError(f"Audio payload exceeds {MAX_AUDIO_BYTES} byte limit")

        safe_suffix = suffix if suffix.startswith(".") and len(suffix) <= 8 else ".bin"
        should_normalize = (not isinstance(self.backend, FakeVoiceBackend)) if normalize_audio is None else bool(normalize_audio)
        tmp_path: Path | None = None
        norm_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(prefix="hermes_voice_", suffix=safe_suffix, delete=False) as tf:
                tf.write(audio_bytes)
                tmp_path = Path(tf.name)
            input_path = tmp_path
            if should_normalize:
                norm_path = normalize_audio_to_wav16k(tmp_path)
                if norm_path is not None:
                    input_path = norm_path
            res = self.backend.transcribe_file(input_path)
        finally:
            # Privacy constraint (docs/voice-cli.md): audio is processed and immediately discarded.
            if norm_path is not None and norm_path.exists():
                norm_path.unlink(missing_ok=True)
            if tmp_path is not None and tmp_path.exists():
                tmp_path.unlink(missing_ok=True)

        discarded = (tmp_path is None or not tmp_path.exists()) and (norm_path is None or not norm_path.exists())
        return {
            "ok": res.ok,
            "engine": res.engine,
            "transcript": redact_text(res.transcript),
            "duration_ms": res.duration_ms,
            "error": res.error,
            "audio_discarded": discarded,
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
