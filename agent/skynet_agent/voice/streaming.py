"""In-memory microphone and streaming decoder lifecycle for the local listener."""

from __future__ import annotations

import importlib
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Literal, Protocol

from skynet_agent.voice.asr import (
    TranscriberProtocol,
    Transcript,
    load_voice_model_spec,
    verify_voice_model_dir,
)
from skynet_agent.voice.capture import (
    SAMPLE_RATE_HZ,
    SAMPLE_WIDTH_BYTES,
    AudioSource,
    CaptureSession,
    VoiceError,
)
from skynet_agent.voice.controller import VoiceActivityDetector

MODEL_ID = "streaming-zipformer-en-2023-06-26"
FRAME_MS = 20
FRAME_BYTES = SAMPLE_RATE_HZ * SAMPLE_WIDTH_BYTES * FRAME_MS // 1000
MAX_UTTERANCE_SECONDS = 15
MAX_UTTERANCE_FRAMES = MAX_UTTERANCE_SECONDS * 1000 // FRAME_MS


class Decoder(Protocol):
    def reset(self) -> None: ...
    def accept(self, pcm: bytes) -> str: ...
    def finish(self) -> str | Callable[[], Transcript]: ...


class ZipformerDecoder:
    """One CPU recognizer, one incremental stream, and an explicit endpoint."""

    def __init__(self, model_dir: Path) -> None:
        files = verify_voice_model_dir(load_voice_model_spec(model_id=MODEL_ID), model_dir)
        sherpa = importlib.import_module("sherpa_onnx")
        self._numpy = importlib.import_module("numpy")
        self._recognizer = sherpa.OnlineRecognizer.from_transducer(
            tokens=str(files["tokens.txt"]),
            encoder=str(files["encoder-epoch-99-avg-1-chunk-16-left-128.int8.onnx"]),
            decoder=str(files["decoder-epoch-99-avg-1-chunk-16-left-128.onnx"]),
            joiner=str(files["joiner-epoch-99-avg-1-chunk-16-left-128.int8.onnx"]),
            num_threads=2,
            provider="cpu",
            sample_rate=SAMPLE_RATE_HZ,
            enable_endpoint_detection=False,
        )
        self._stream: Any = None

    def reset(self) -> None:
        self._stream = self._recognizer.create_stream()

    def _result(self) -> str:
        while self._recognizer.is_ready(self._stream):
            self._recognizer.decode_stream(self._stream)
        return str(self._recognizer.get_result(self._stream)).strip()

    def accept(self, pcm: bytes) -> str:
        samples = self._numpy.frombuffer(pcm, dtype="<i2").astype("float32") / 32768.0
        self._stream.accept_waveform(SAMPLE_RATE_HZ, samples)
        return self._result()

    def finish(self) -> str:
        self._stream.accept_waveform(
            SAMPLE_RATE_HZ, self._numpy.zeros(SAMPLE_RATE_HZ * 66 // 100, dtype="float32")
        )
        self._stream.input_finished()
        return self._result()


class RefinedDecoder:
    """Publish streaming partials and decode the bounded utterance once with Whisper."""

    def __init__(
        self, streaming: Decoder, final: TranscriberProtocol, *, timeout_s: float = 2.0
    ) -> None:
        self._streaming = streaming
        self._final = final
        self._timeout_s = timeout_s
        self._pcm = bytearray()

    def reset(self) -> None:
        self._pcm.clear()
        self._streaming.reset()

    def accept(self, pcm: bytes) -> str:
        self._pcm.extend(pcm)
        return self._streaming.accept(pcm)

    def finish(self) -> Callable[[], Transcript]:
        pcm = bytes(self._pcm)

        def refine() -> Transcript:
            return self._final.transcribe(pcm, timeout_s=self._timeout_s)

        return refine


@dataclass(frozen=True)
class Speech:
    kind: Literal["started", "partial", "final", "rejected"]
    text: str = ""
    speech_end_at: float = 0.0
    endpoint_at: float = 0.0
    refinement: Callable[[], Transcript] | None = None


class Utterances:
    """Frame-clock VAD and endpointing, with a short pre-roll and a hard speech limit."""

    def __init__(self, decoder: Decoder, vad: VoiceActivityDetector, endpoint_ms: int) -> None:
        if not 100 <= endpoint_ms <= 2000 or endpoint_ms % FRAME_MS:
            raise ValueError("endpoint must be 100–2000 ms in 20 ms increments")
        self.decoder = decoder
        self.vad = vad
        self.endpoint_frames = endpoint_ms // FRAME_MS
        self._preroll: deque[bytes] = deque(maxlen=6)
        self.reset()

    def reset(self, *, discard_until_silence: bool = False) -> None:
        self._preroll.clear()
        self._discard = discard_until_silence
        self._frames = self._voiced = self._quiet = 0
        self._speech_end = 0.0
        self._partial = ""
        if (reset_vad := getattr(self.vad, "reset", None)) is not None:
            reset_vad()
        self.decoder.reset()

    def feed(self, pcm: bytes, captured_at: float) -> Speech | None:
        speech = self.vad.is_speech(pcm)
        self._quiet = 0 if speech else min(self._quiet + 1, self.endpoint_frames)
        if self._discard:
            if self._quiet >= self.endpoint_frames:
                self.reset()
            return None
        if not self._frames:
            self._preroll.append(pcm)
            self._voiced = self._voiced + 1 if speech else 0
            if self._voiced < 2:
                return None
            self._speech_end = captured_at
            self._frames = len(self._preroll)
            self.decoder.accept(b"".join(self._preroll))
            self._preroll.clear()
            return Speech("started")

        self._frames += 1
        if speech:
            self._voiced += 1
            self._speech_end = captured_at
        if self._quiet >= self.endpoint_frames:
            text = self.decoder.finish() if self._voiced >= 5 else ""
            event = Speech(
                "final",
                text if isinstance(text, str) else "",
                self._speech_end,
                captured_at,
                text if callable(text) else None,
            )
            self.reset()
            return event if text else replace(event, kind="rejected", text="no_speech")
        if self._frames >= MAX_UTTERANCE_FRAMES:
            event = Speech("rejected", "utterance_limit", self._speech_end, captured_at)
            self.reset(discard_until_silence=True)
            return event
        text = self.decoder.accept(pcm)
        if self._voiced >= 5 and text and text != self._partial:
            self._partial = text
            return Speech("partial", text, self._speech_end)
        return None


class StreamingListener:
    """Capture and decode on separate workers. The foreground owns enable and recovery."""

    def __init__(
        self,
        source: Callable[[], AudioSource],
        utterances: Utterances,
        *,
        queue_frames: int = 25,
        queue_refinement: bool = False,
        on_voice: Callable[[bool], None] | None = None,
        activity_vad: VoiceActivityDetector | None = None,
    ) -> None:
        if queue_frames < 1:
            raise ValueError("queue_frames must be positive")
        self._source = source
        self._utterances = utterances
        self._queue_frames = queue_frames
        self._on_voice = on_voice
        self._activity_vad = activity_vad or utterances.vad
        self._refining = False
        self._queue_refinement = queue_refinement
        self._pending_refinement: tuple[int, Speech] | None = None
        self._frames: deque[tuple[bytes, float]] = deque()
        self._events: deque[Speech] = deque(maxlen=16)
        self._condition = threading.Condition()
        self._capture: CaptureSession | None = None
        self._token: object | None = None
        self._received = False
        self._epoch = 0
        self._discard = False
        self._closed = False
        self.enabled = False
        self.error: str | None = None
        self._retry_at = 0.0
        self.overruns = 0
        self.refinements_dropped = 0
        self.peak_frames = 0
        self._worker = threading.Thread(
            target=self._decode, name="skynet-streaming-asr", daemon=True
        )
        self._worker.start()

    @property
    def epoch(self) -> int:
        with self._condition:
            return self._epoch

    def _invalidate(self, *, discard: bool = False) -> None:
        self._epoch += 1
        self._discard = discard
        self._frames.clear()
        self._events.clear()
        self._pending_refinement = None
        self._condition.notify()

    def mute(self) -> None:
        self.enabled = False
        self._release()

    def _release(self) -> None:
        with self._condition:
            self._token = None
            self._received = False
            self._invalidate()
        capture, self._capture = self._capture, None
        if capture is not None:
            capture.cancel()

    def enable(self) -> None:
        if not self.enabled and not self._closed and self.error is None:
            self.enabled = True
            self._retry_at = 0.0

    def service(self) -> str:
        if self.error is not None:
            self.mute()
        if not self.enabled:
            return "muted"
        if self._capture is not None:
            if self._capture.active:
                with self._condition:
                    if self._received:
                        return "listening"
                return "recovering" if self._retry_at else "opening"
            self._release()
            self._retry_at = time.monotonic() + 0.75
        if time.monotonic() < self._retry_at:
            return "recovering"

        token = object()
        with self._condition:
            self._token = token
        carry = bytearray()
        voiced = quiet = 0
        speaking = False
        if self._on_voice is not None:
            if (reset := getattr(self._activity_vad, "reset", None)) is not None:
                reset()
            self._on_voice(False)

        def on_chunk(chunk: bytes) -> None:
            nonlocal voiced, quiet, speaking
            carry.extend(chunk)
            if len(carry) < FRAME_BYTES:
                return
            pcm = bytes(carry[:FRAME_BYTES])
            del carry[:FRAME_BYTES]
            with self._condition:
                if self._token is not token:
                    return
                self._received = True
                if self._on_voice is not None:
                    is_speech = self._activity_vad.is_speech(pcm)
                    voiced = voiced + 1 if is_speech else 0
                    quiet = 0 if is_speech else quiet + 1
                    if (not speaking and voiced >= 3) or (
                        speaking and quiet >= self._utterances.endpoint_frames
                    ):
                        speaking = not speaking
                        self._on_voice(speaking)
                if len(self._frames) == self._queue_frames:
                    self.overruns += 1
                    self._invalidate(discard=True)
                self._frames.append((pcm, time.monotonic()))
                self.peak_frames = max(self.peak_frames, len(self._frames))
                self._condition.notify()

        try:
            self._capture = CaptureSession(
                self._source(),
                consent=True,
                on_chunk=on_chunk,
                frame_ms=FRAME_MS,
                max_buffer_seconds=0.1,
            )
            self._capture.start()
        except VoiceError:
            self._release()
            self._retry_at = time.monotonic() + 0.75
            return "recovering"
        return "recovering" if self._retry_at else "opening"

    def drain(self) -> tuple[int, list[Speech]]:
        with self._condition:
            events = list(self._events)
            self._events.clear()
            return self._epoch, events

    def _decode(self) -> None:
        seen: int | None = None
        try:
            while True:
                with self._condition:
                    while not self._closed and self._epoch == seen and not self._frames:
                        self._condition.wait()
                    if self._closed:
                        return
                    epoch, discard = self._epoch, self._discard
                    frame = self._frames.popleft() if self._frames else None
                if epoch != seen:
                    self._utterances.reset(discard_until_silence=discard)
                    seen = epoch
                event = self._utterances.feed(*frame) if frame is not None else None
                if event is not None:
                    with self._condition:
                        if epoch == self._epoch:
                            if event.refinement is None:
                                self._events.append(event)
                            elif self._refining:
                                if self._queue_refinement and self._pending_refinement is None:
                                    self._pending_refinement = (epoch, event)
                                else:
                                    self.refinements_dropped += 1
                                    if self._queue_refinement:
                                        self._events.append(
                                            replace(
                                                event,
                                                kind="rejected",
                                                text="recognizer_busy",
                                                refinement=None,
                                            )
                                        )
                            else:
                                self._refining = True
                                threading.Thread(
                                    target=self._refine,
                                    args=(epoch, event),
                                    name="skynet-final-asr",
                                    daemon=True,
                                ).start()
        except Exception as exc:
            self.error = repr(exc)

    def _refine(self, epoch: int, event: Speech) -> None:
        try:
            while True:
                assert event.refinement is not None
                result = event.refinement()
                with self._condition:
                    if epoch == self._epoch:
                        self._events.append(
                            replace(event, text=result.text, refinement=None)
                            if result.ok
                            else replace(
                                event,
                                kind="rejected",
                                text=(result.error or "").partition(":")[0],
                                refinement=None,
                            )
                        )
                    pending, self._pending_refinement = self._pending_refinement, None
                    if pending is None:
                        self._refining = False
                        return
                    epoch, event = pending
        except Exception as exc:
            self.error = repr(exc)
            with self._condition:
                self._refining = False
                self._pending_refinement = None

    def close(self) -> None:
        self.mute()
        with self._condition:
            self._closed = True
            self._condition.notify()
        self._worker.join(timeout=0.1)
