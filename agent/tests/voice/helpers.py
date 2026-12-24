"""Synthetic helpers/fakes for Task 14 voice tests.

No real microphones, recordings, or network services are used. Fakes exercise
the production capture, ASR validation, generation cancellation, and state
machine code paths.
"""

from __future__ import annotations

import threading
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from skynet_agent.voice.asr import Transcript
from skynet_agent.voice.capture import (
    SAMPLE_RATE_HZ,
    SAMPLE_WIDTH_BYTES,
)


class FakeClock:
    """Manually advanced monotonic clock for deterministic timing tests."""

    def __init__(self, value: float = 0.0) -> None:
        self.value = value

    def __call__(self) -> float:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += seconds


class FakeAudioSource:
    """In-memory AudioSource with optional blocking after queued chunks."""

    def __init__(
        self,
        chunks: list[bytes],
        *,
        block_after: bool = True,
        close_advance_s: float = 0.0,
        clock: FakeClock | None = None,
    ) -> None:
        self._chunks: deque[bytes] = deque(chunks)
        self._block_after = block_after
        self._close_advance_s = close_advance_s
        self._clock = clock
        self._lock = threading.Lock()
        self._closed = threading.Event()
        self._all_read = threading.Event()
        self.open_calls = 0
        self.read_calls = 0
        self.close_calls = 0
        self.open_error: Exception | None = None
        if not chunks:
            self._all_read.set()

    @property
    def all_read(self) -> threading.Event:
        return self._all_read

    def open(self) -> None:
        with self._lock:
            self.open_calls += 1
        if self.open_error is not None:
            raise self.open_error

    def read(self, max_bytes: int) -> bytes:
        with self._lock:
            self.read_calls += 1
            if self._closed.is_set():
                return b""
            if self._chunks:
                chunk = self._chunks.popleft()
                if not self._chunks:
                    self._all_read.set()
                return chunk[:max_bytes]
        if self._block_after:
            self._closed.wait(timeout=2.0)
        return b""

    def close(self) -> None:
        with self._lock:
            self.close_calls += 1
            self._closed.set()
        if self._clock is not None and self._close_advance_s:
            self._clock.advance(self._close_advance_s)


@dataclass
class FakeSegment:
    text: Any = "open compose"
    avg_logprob: float | None = -0.2


@dataclass
class FakeInfo:
    language: str = "en"


_UNSET = object()


class FakeWhisperModel:
    """Fake faster-whisper model returning a real generator of segments."""

    def __init__(
        self,
        segments: list[FakeSegment] | None = None,
        *,
        info: Any = None,
        clock: FakeClock | None = None,
        advance_per_segment_s: float = 0.0,
        result_override: Any = _UNSET,
        generator_closed: list[bool] | None = None,
    ) -> None:
        self.segments = segments if segments is not None else [FakeSegment()]
        self.info = info if info is not None else FakeInfo()
        self.clock = clock
        self.advance_per_segment_s = advance_per_segment_s
        self.result_override = result_override
        self.generator_closed = generator_closed
        self.calls: list[dict[str, Any]] = []

    def transcribe(self, audio: Any, **kwargs: Any) -> Any:
        self.calls.append(
            {
                "audio": audio,
                "shape": getattr(audio, "shape", None),
                "dtype": str(getattr(audio, "dtype", None)),
                "kwargs": kwargs,
            }
        )
        if self.result_override is not _UNSET:
            return self.result_override

        def generate() -> Any:
            try:
                for segment in self.segments:
                    if self.clock is not None and self.advance_per_segment_s:
                        self.clock.advance(self.advance_per_segment_s)
                    yield segment
            finally:
                if self.generator_closed is not None:
                    self.generator_closed.append(True)

        return generate(), self.info


class FakeWhisperFactory:
    """Records WhisperModel constructor arguments for CPU/int8 assertions."""

    def __init__(
        self,
        *,
        model: FakeWhisperModel | None = None,
        error: Exception | None = None,
    ) -> None:
        self.model = model if model is not None else FakeWhisperModel()
        self.error = error
        self.calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        self.calls.append((args, kwargs))
        if self.error is not None:
            raise self.error
        return self.model


class FakeTranscriber:
    """Configurable synchronous fake transcriber with blocking hooks."""

    def __init__(
        self,
        result: Transcript | str = "open compose",
        *,
        error: Exception | None = None,
        started_event: threading.Event | None = None,
        release_event: threading.Event | None = None,
        clock: FakeClock | None = None,
        advance_s: float = 0.0,
        result_override: Any = None,
    ) -> None:
        self.result = result if isinstance(result, Transcript) else Transcript(text=result)
        self.result_override = result_override
        self.error = error
        self.started_event = started_event
        self.release_event = release_event
        self.clock = clock
        self.advance_s = advance_s
        self.calls = 0
        self.pcm_lengths: list[int] = []
        self.timeouts: list[float | None] = []
        self.cancel_calls = 0

    def transcribe(self, pcm_16khz_mono: bytes, *, timeout_s: float | None = None) -> Any:
        self.calls += 1
        self.pcm_lengths.append(len(pcm_16khz_mono))
        self.timeouts.append(timeout_s)
        if self.started_event is not None:
            self.started_event.set()
        if self.release_event is not None:
            self.release_event.wait(timeout=5.0)
        if self.clock is not None and self.advance_s:
            self.clock.advance(self.advance_s)
        if self.error is not None:
            raise self.error
        if self.result_override is not None:
            return self.result_override
        return self.result

    def cancel(self) -> None:
        self.cancel_calls += 1


@dataclass
class FakeSpeechOutput:
    """Test-only SpeechOutput that flips active while speaking (no audio)."""

    _active: bool = False
    spoken: list[str] = field(default_factory=list)
    cancel_calls: int = 0

    @property
    def active(self) -> bool:
        return self._active

    def speak(self, text: str, *, timeout_s: float | None = None) -> bool:
        self.spoken.append(text)
        self._active = True
        return True

    def finish(self) -> None:
        self._active = False

    def cancel(self) -> None:
        self.cancel_calls += 1
        self._active = False


def frame(ms: int = 20, *, value: int = 0) -> bytes:
    """Return synthetic 16 kHz mono s16le PCM bytes (zero or nonzero)."""

    samples = int(SAMPLE_RATE_HZ * ms / 1000)
    if value == 0:
        return b"\x00" * (samples * SAMPLE_WIDTH_BYTES)
    return value.to_bytes(2, "little", signed=True) * samples


def speech_frame(ms: int = 20) -> bytes:
    return frame(ms, value=1000)


def silence_frame(ms: int = 20) -> bytes:
    return frame(ms, value=0)


def wait_for(predicate: Any, *, timeout: float = 2.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.005)
    raise AssertionError("condition was not reached before timeout")


def make_pcm_file(path: Path, *, ms: int = 100) -> bytes:
    """Create a tiny synthetic raw PCM fixture file and return its bytes."""

    data = frame(ms, value=0)
    path.write_bytes(data)
    return data
