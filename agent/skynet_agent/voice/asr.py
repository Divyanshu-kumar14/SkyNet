"""Local CPU int8 speech recognition for push-to-talk voice input.

The model location is resolved from the pinned ``config/voice.lock`` entry and
its files are hash-verified before ``faster_whisper.WhisperModel`` is loaded.
Nothing is downloaded at runtime; the explicit fetch path is
``scripts/fetch-voice-model``. The model runs on CPU with int8 compute and
never allocates GPU VRAM. ``transcribe()`` consumes the faster-whisper segment
generator under a deadline and treats every transcript as untrusted input:
malformed or unsafe text returns an error ``Transcript`` instead of raising or
executing anything. Raw PCM stays in memory and is not written to disk.
"""

from __future__ import annotations

import importlib
import math
import os
import re
import stat
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

import yaml

from skynet_agent.models.base import default_models_dir, sha256_file

from .capture import (
    SAMPLE_RATE_HZ,
    SAMPLE_WIDTH_BYTES,
    VoiceError,
)

VOICE_LOCK_PATH = Path(__file__).resolve().parents[3] / "config" / "voice.lock"
MAX_TRANSCRIPT_CHARS = 4000
DEFAULT_TIMEOUT_S = 15.0
DEFAULT_MAX_AUDIO_SECONDS = 60.0
DEFAULT_LANGUAGE = "en"
_REVISION_RE = re.compile(r"^[0-9a-f]{40}\Z")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}\Z")
_FILENAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]*\Z")
_UNSAFE_CHARS = frozenset(
    {
        "\u200b",
        "\u200c",
        "\u200d",
        "\u202a",
        "\u202b",
        "\u202c",
        "\u202d",
        "\u202e",
        "\u2066",
        "\u2067",
        "\u2068",
        "\u2069",
        "\ufeff",
    }
)


class AsrError(VoiceError):
    """Classified voice model or transcription configuration error."""

    default_code = "voice_asr_error"

    def __init__(self, message: str, *, code: str | None = None) -> None:
        super().__init__(message)
        self.code = code or self.default_code


class VoiceModelError(AsrError):
    """Raised when the pinned voice model lock or artifacts are invalid."""

    default_code = "voice_model_invalid"


class TranscriptValidationError(ValueError):
    """Raised when untrusted transcript text is malformed or unsafe."""


@dataclass(frozen=True)
class VoiceFile:
    """One pinned model artifact."""

    name: str
    sha256: str
    size: int


@dataclass(frozen=True)
class VoiceModelSpec:
    """Pinned ASR model description loaded from ``config/voice.lock``."""

    model_id: str
    repo: str
    revision: str
    license: str
    runtime: str
    files: dict[str, VoiceFile]


@dataclass(frozen=True)
class Transcript:
    """Validated transcription result; ``error`` is set when unusable."""

    text: str = ""
    language: str | None = None
    avg_logprob: float | None = None
    latency_ms: float = 0.0
    model_id: str | None = None
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.error is None and bool(self.text.strip())


@runtime_checkable
class TranscriberProtocol(Protocol):
    """Minimal transcriber interface used by voice controllers."""

    def transcribe(
        self, pcm_16khz_mono: bytes, *, timeout_s: float | None = None
    ) -> Transcript: ...


type ModelFactory = Callable[..., Any]


def resolve_voice_lock_path() -> Path:
    """Resolve the pinned voice lock from env, checkout, or installed data."""

    override = os.environ.get("SKYNET_VOICE_LOCK", "").strip()
    if override:
        candidate = Path(override).expanduser()
        if candidate.is_file():
            return candidate
        raise VoiceModelError(f"voice lock not found at SKYNET_VOICE_LOCK={candidate}")
    candidates = [VOICE_LOCK_PATH, Path("/usr/share/skynet/config/voice.lock")]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    raise VoiceModelError("config/voice.lock not found; set SKYNET_VOICE_LOCK")


def default_voice_models_dir() -> Path:
    """Return the local directory populated by ``scripts/fetch-voice-model``."""

    override = os.environ.get("SKYNET_VOICE_MODELS_DIR", "").strip()
    if override:
        return Path(override).expanduser()
    return default_models_dir() / "voice"


def load_voice_model_spec(
    lock_path: Path | None = None,
    *,
    model_id: str | None = None,
) -> VoiceModelSpec:
    """Load and strictly validate the pinned voice model lock data."""

    path = lock_path if lock_path is not None else resolve_voice_lock_path()
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise VoiceModelError(f"cannot read voice lock {path}: {exc}") from exc
    try:
        document: Any = yaml.safe_load(raw)
    except yaml.YAMLError as exc:
        raise VoiceModelError(f"cannot parse voice lock {path}: {exc}") from exc
    if not isinstance(document, dict) or document.get("version") != 1:
        raise VoiceModelError("voice lock must be version: 1")
    models = document.get("models")
    if not isinstance(models, dict) or not models:
        raise VoiceModelError("voice lock must define a non-empty models mapping")
    default_id = document.get("default_model")
    if not isinstance(default_id, str) or default_id not in models:
        raise VoiceModelError("voice lock default_model is missing or not pinned")
    selected_id = model_id if model_id is not None else default_id
    if selected_id not in models:
        raise VoiceModelError(f"voice model {selected_id!r} is not pinned in {path}")
    entry = models[selected_id]
    if not isinstance(entry, dict):
        raise VoiceModelError("voice model entry must be a mapping")
    repo = entry.get("repo")
    revision = entry.get("revision")
    license_name = entry.get("license")
    runtime = entry.get("runtime", "cpu-int8")
    files_raw = entry.get("files")
    if not isinstance(repo, str) or "/" not in repo:
        raise VoiceModelError("voice model repo is invalid")
    if not isinstance(revision, str) or _REVISION_RE.fullmatch(revision) is None:
        raise VoiceModelError("voice model revision must be an immutable commit SHA")
    if not isinstance(license_name, str) or not license_name.strip():
        raise VoiceModelError("voice model license must be recorded")
    if not isinstance(runtime, str) or not runtime.strip():
        raise VoiceModelError("voice model runtime must be recorded")
    if not isinstance(files_raw, dict) or not files_raw:
        raise VoiceModelError("voice model files mapping is required")
    files: dict[str, VoiceFile] = {}
    for name, meta in files_raw.items():
        if not isinstance(name, str) or _FILENAME_RE.fullmatch(name) is None or name in {".", ".."}:
            raise VoiceModelError(f"invalid voice artifact name: {name!r}")
        if not isinstance(meta, dict):
            raise VoiceModelError(f"invalid metadata for {name}")
        sha = meta.get("sha256")
        size = meta.get("size")
        if not isinstance(sha, str) or _SHA256_RE.fullmatch(sha) is None:
            raise VoiceModelError(f"invalid sha256 for {name}")
        if type(size) is not int or size <= 0:
            raise VoiceModelError(f"invalid size for {name}")
        files[name] = VoiceFile(name=name, sha256=sha, size=size)
    return VoiceModelSpec(
        model_id=selected_id,
        repo=repo,
        revision=revision,
        license=license_name.strip(),
        runtime=runtime.strip(),
        files=files,
    )


def resolve_voice_model_dir(
    spec: VoiceModelSpec,
    models_dir: Path | None = None,
) -> Path:
    """Resolve the on-disk model path from the pinned model name.

    ``scripts/fetch-voice-model`` downloads into ``<models>/voice/``; a model
    named subdirectory ``<models>/voice/<model_id>/`` is also accepted so the
    pinned model name can be used directly on disk.
    """

    base = Path(models_dir) if models_dir is not None else default_voice_models_dir()
    direct_marker = base / "model.bin"
    named = base / spec.model_id
    if direct_marker.exists() or direct_marker.is_symlink():
        return base
    if named.exists() or named.is_symlink():
        return named
    return base


def verify_voice_model_dir(spec: VoiceModelSpec, model_dir: Path) -> dict[str, Path]:
    """Verify the model directory and every pinned artifact hash/size."""

    try:
        info = model_dir.lstat()
    except FileNotFoundError as exc:
        raise VoiceModelError(
            f"missing voice models directory: {model_dir}",
            code="voice_artifact_missing",
        ) from exc
    except OSError as exc:
        raise VoiceModelError(
            f"cannot inspect voice models directory {model_dir}: {exc}",
            code="voice_artifact_unreadable",
        ) from exc
    if stat.S_ISLNK(info.st_mode):
        raise VoiceModelError(
            f"refusing symlink voice models directory: {model_dir}",
            code="voice_artifact_symlink",
        )
    if not stat.S_ISDIR(info.st_mode):
        raise VoiceModelError(
            f"voice models path is not a directory: {model_dir}",
            code="voice_artifact_invalid",
        )
    if info.st_uid != os.getuid():
        raise VoiceModelError(
            f"voice models directory owned by another uid: {model_dir}",
            code="voice_artifact_invalid",
        )
    resolved: dict[str, Path] = {}
    for name, meta in spec.files.items():
        path = model_dir / name
        try:
            file_info = path.lstat()
        except FileNotFoundError as exc:
            raise VoiceModelError(
                f"missing voice artifact {name}: {path}",
                code="voice_artifact_missing",
            ) from exc
        except OSError as exc:
            raise VoiceModelError(
                f"cannot inspect voice artifact {name}: {exc}",
                code="voice_artifact_unreadable",
            ) from exc
        if stat.S_ISLNK(file_info.st_mode):
            raise VoiceModelError(
                f"refusing symlink voice artifact: {name}",
                code="voice_artifact_symlink",
            )
        if not stat.S_ISREG(file_info.st_mode):
            raise VoiceModelError(
                f"voice artifact is not a regular file: {name}",
                code="voice_artifact_invalid",
            )
        if file_info.st_size != meta.size:
            raise VoiceModelError(
                f"voice artifact size mismatch for {name}: "
                f"expected {meta.size}, got {file_info.st_size}",
                code="voice_artifact_size_mismatch",
            )
        try:
            actual = sha256_file(path)
        except OSError as exc:
            raise VoiceModelError(
                f"cannot read voice artifact {name}: {exc}",
                code="voice_artifact_unreadable",
            ) from exc
        if actual != meta.sha256:
            raise VoiceModelError(
                f"voice artifact sha256 mismatch for {name}: expected {meta.sha256}, got {actual}",
                code="voice_artifact_hash_mismatch",
            )
        resolved[name] = path
    return resolved


def validate_transcript_text(text: Any) -> str:
    """Normalize and validate untrusted transcript text before any action."""

    if not isinstance(text, str):
        raise TranscriptValidationError("transcript text must be a string")
    try:
        text.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise TranscriptValidationError("transcript contains invalid unicode") from exc
    normalized = text.replace("\t", " ").replace("\r", " ").replace("\n", " ")
    for char in normalized:
        code = ord(char)
        if code < 0x20 or 0x7F <= code <= 0x9F or char in _UNSAFE_CHARS:
            raise TranscriptValidationError(
                f"transcript contains unsafe control character U+{code:04X}"
            )
    cleaned = " ".join(normalized.split())
    if not cleaned:
        raise TranscriptValidationError("transcript is empty")
    if len(cleaned) > MAX_TRANSCRIPT_CHARS:
        raise TranscriptValidationError("transcript exceeds maximum length")
    return cleaned


def validate_transcript_for_execution(transcript: Any) -> tuple[Transcript | None, str | None]:
    """Return a sanitized executable transcript or a stable rejection reason."""

    if not isinstance(transcript, Transcript):
        return None, "malformed_transcript_result"
    if transcript.error is not None:
        return None, transcript.error
    try:
        cleaned = validate_transcript_text(transcript.text)
    except TranscriptValidationError as exc:
        return None, f"malformed_transcript: {exc}"
    if cleaned != transcript.text:
        return (
            Transcript(
                text=cleaned,
                language=transcript.language,
                avg_logprob=transcript.avg_logprob,
                latency_ms=transcript.latency_ms,
                model_id=transcript.model_id,
                error=None,
            ),
            None,
        )
    return transcript, None


def _default_model_factory(
    model_dir: str,
    *,
    device: str = "cpu",
    compute_type: str = "int8",
) -> Any:
    # Imported lazily so the voice package can be imported without loading the
    # CTranslate2 stack and tests can inject a fake model factory.
    from faster_whisper import (  # type: ignore[import-untyped]  # noqa: PLC0415
        WhisperModel,
    )

    return WhisperModel(
        model_dir, device=device, compute_type=compute_type, cpu_threads=4, local_files_only=True
    )


def _close_segments(segments: Any) -> None:
    close = getattr(segments, "close", None)
    if callable(close):
        try:
            close()
        except Exception:
            pass


class Transcriber:
    """Local CPU int8 faster-whisper transcriber with pinned model loading."""

    def __init__(
        self,
        *,
        lock_path: Path | None = None,
        models_dir: Path | None = None,
        model_id: str | None = None,
        model_factory: ModelFactory | None = None,
        verify_models: bool | None = None,
        clock: Callable[[], float] = time.monotonic,
        language: str = DEFAULT_LANGUAGE,
        default_timeout_s: float = DEFAULT_TIMEOUT_S,
        max_audio_seconds: float = DEFAULT_MAX_AUDIO_SECONDS,
        single_pass: bool = False,
        speech_filter: bool = False,
        beam_size: int = 1,
    ) -> None:
        if not (isinstance(default_timeout_s, (int, float)) and default_timeout_s > 0):
            raise ValueError("default_timeout_s must be positive")
        if not (isinstance(max_audio_seconds, (int, float)) and max_audio_seconds > 0):
            raise ValueError("max_audio_seconds must be positive")
        if not isinstance(language, str) or not language.strip():
            raise ValueError("language must be a non-empty string")
        self._lock_path = lock_path
        self._models_dir = Path(models_dir) if models_dir is not None else None
        self._spec = load_voice_model_spec(lock_path, model_id=model_id)
        self._model_factory: ModelFactory = (
            model_factory if model_factory is not None else _default_model_factory
        )
        self._verify_models = verify_models if verify_models is not None else model_factory is None
        self._clock = clock
        self._language = language.strip()
        self._default_timeout_s = float(default_timeout_s)
        self._max_audio_seconds = float(max_audio_seconds)
        self._max_audio_bytes = int(SAMPLE_RATE_HZ * SAMPLE_WIDTH_BYTES * self._max_audio_seconds)
        self._single_pass = single_pass
        self._speech_filter = speech_filter
        self._beam_size = beam_size
        self._model: Any | None = None
        self._model_lock = threading.Lock()

    @property
    def spec(self) -> VoiceModelSpec:
        return self._spec

    @property
    def model_dir(self) -> Path:
        return resolve_voice_model_dir(self._spec, self._models_dir)

    def _load_model(self) -> Any:
        existing = self._model
        if existing is not None:
            return existing
        with self._model_lock:
            if self._model is not None:
                return self._model
            model_dir = resolve_voice_model_dir(self._spec, self._models_dir)
            if self._verify_models:
                verify_voice_model_dir(self._spec, model_dir)
            model = self._model_factory(
                str(model_dir),
                device="cpu",
                compute_type="int8",
            )
            if model is None:
                raise AsrError("model factory returned no model", code="voice_model_unavailable")
            self._model = model
            return model

    def prepare(self) -> None:
        """Load the verified local model before opening continuous capture."""
        self._load_model()

    def transcribe(
        self,
        pcm_16khz_mono: bytes,
        *,
        timeout_s: float | None = None,
    ) -> Transcript:
        started = self._clock()
        timeout = self._default_timeout_s if timeout_s is None else timeout_s
        if (
            isinstance(timeout, bool)
            or not isinstance(timeout, (int, float))
            or not math.isfinite(float(timeout))
            or float(timeout) <= 0
        ):
            return Transcript(error="invalid_timeout", latency_ms=0.0)
        deadline = started + float(timeout)
        if not isinstance(pcm_16khz_mono, (bytes, bytearray, memoryview)):
            return Transcript(error="invalid_audio_input", latency_ms=0.0)
        pcm = bytes(pcm_16khz_mono)
        if not pcm:
            return Transcript(error="empty_audio", latency_ms=0.0)
        if len(pcm) % SAMPLE_WIDTH_BYTES != 0:
            return Transcript(error="misaligned_pcm", latency_ms=0.0)
        if len(pcm) > self._max_audio_bytes:
            return Transcript(error="audio_too_long", latency_ms=0.0)
        try:
            model = self._load_model()
        except Exception as exc:
            latency_ms = max(0.0, (self._clock() - started) * 1000.0)
            return Transcript(
                error=f"model_unavailable: {exc}",
                latency_ms=latency_ms,
                model_id=self._spec.model_id,
            )
        if self._clock() > deadline:
            return Transcript(
                error="transcription_deadline_exceeded",
                latency_ms=max(0.0, (self._clock() - started) * 1000.0),
                model_id=self._spec.model_id,
            )
        try:
            numpy: Any = importlib.import_module("numpy")
            audio = numpy.frombuffer(pcm, dtype="<i2").astype("float32") / 32768.0
        except Exception as exc:
            return Transcript(
                error=f"audio_decode_failed: {exc}",
                latency_ms=max(0.0, (self._clock() - started) * 1000.0),
                model_id=self._spec.model_id,
            )
        try:
            result = model.transcribe(
                audio,
                language=self._language,
                beam_size=self._beam_size,
                vad_filter=self._speech_filter,
                **({"temperature": 0.0} if self._single_pass else {}),
            )
        except Exception as exc:
            return Transcript(
                error=f"transcription_failed: {exc}",
                latency_ms=max(0.0, (self._clock() - started) * 1000.0),
                model_id=self._spec.model_id,
            )
        if not isinstance(result, tuple) or len(result) != 2:
            return Transcript(
                error="malformed_transcription_result",
                latency_ms=max(0.0, (self._clock() - started) * 1000.0),
                model_id=self._spec.model_id,
            )
        segments, info = result
        if (
            segments is None
            or not isinstance(segments, Iterable)
            or isinstance(segments, (list, tuple, str, bytes, bytearray))
        ):
            return Transcript(
                error="malformed_transcription_result",
                latency_ms=max(0.0, (self._clock() - started) * 1000.0),
                model_id=self._spec.model_id,
            )
        pieces: list[str] = []
        logprobs: list[float] = []
        total_chars = 0
        try:
            for segment in segments:
                if self._clock() > deadline:
                    _close_segments(segments)
                    return Transcript(
                        error="transcription_deadline_exceeded",
                        latency_ms=max(0.0, (self._clock() - started) * 1000.0),
                        model_id=self._spec.model_id,
                    )
                text = getattr(segment, "text", None)
                if not isinstance(text, str):
                    _close_segments(segments)
                    return Transcript(
                        error="malformed_transcript_segment",
                        latency_ms=max(0.0, (self._clock() - started) * 1000.0),
                        model_id=self._spec.model_id,
                    )
                if text:
                    total_chars += len(text)
                    if total_chars > MAX_TRANSCRIPT_CHARS * 4:
                        _close_segments(segments)
                        return Transcript(
                            error="malformed_transcript: transcript exceeds maximum length",
                            latency_ms=max(0.0, (self._clock() - started) * 1000.0),
                            model_id=self._spec.model_id,
                        )
                    pieces.append(text)
                avg = getattr(segment, "avg_logprob", None)
                if (
                    isinstance(avg, (int, float))
                    and not isinstance(avg, bool)
                    and math.isfinite(float(avg))
                    and -10.0 <= float(avg) <= 1.0
                ):
                    logprobs.append(float(avg))
        except Exception as exc:
            _close_segments(segments)
            return Transcript(
                error=f"transcription_failed: {exc}",
                latency_ms=max(0.0, (self._clock() - started) * 1000.0),
                model_id=self._spec.model_id,
            )
        if self._clock() > deadline:
            return Transcript(
                error="transcription_deadline_exceeded",
                latency_ms=max(0.0, (self._clock() - started) * 1000.0),
                model_id=self._spec.model_id,
            )
        _close_segments(segments)
        joined = " ".join(piece.strip() for piece in pieces if piece.strip())
        try:
            cleaned = validate_transcript_text(joined)
        except TranscriptValidationError as exc:
            return Transcript(
                error=f"malformed_transcript: {exc}",
                latency_ms=max(0.0, (self._clock() - started) * 1000.0),
                model_id=self._spec.model_id,
            )
        language_value = getattr(info, "language", None)
        language = language_value if isinstance(language_value, str) else None
        avg_logprob = sum(logprobs) / len(logprobs) if logprobs else None
        # Match Whisper's default log-probability threshold for usable speech.
        if self._speech_filter and (avg_logprob is None or avg_logprob < -1.0):
            return Transcript(
                error="low_confidence_transcript",
                latency_ms=max(0.0, (self._clock() - started) * 1000.0),
                model_id=self._spec.model_id,
            )
        return Transcript(
            text=cleaned,
            language=language,
            avg_logprob=avg_logprob,
            latency_ms=max(0.0, (self._clock() - started) * 1000.0),
            model_id=self._spec.model_id,
            error=None,
        )
