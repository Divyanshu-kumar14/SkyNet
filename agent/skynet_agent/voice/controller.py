"""Push-to-talk and optional wake-word listening voice controllers.

Trust and safety invariants:

- Microphones are off by default. Both controllers require explicit consent
  before any source/indicator opens, and no consent means no capture.
- Push-to-talk cancellation is generation-based: ``cancel()`` invalidates the
  current generation, so an in-flight transcription from that generation can
  never execute its next action.
- Transcripts are untrusted user input validated before execution; malformed
  or policy-denied transcripts execute nothing.
- Optional listening uses VAD + a strict wake phrase, keeps a visible
  indicator, and discards background audio without producing commands.
- Speaking during an action batch cancels queued actions and resumes only
  after 500 ms of user idle **and** a still-valid plan (fail-closed by
  default). TTS active mutes the uplink and cannot self-trigger.
"""

from __future__ import annotations

import array
import inspect
import math
import re
import sys
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Protocol, runtime_checkable

from .asr import (
    DEFAULT_TIMEOUT_S,
    Transcriber,
    TranscriberProtocol,
    Transcript,
    validate_transcript_for_execution,
)
from .capture import (
    BYTES_PER_SECOND,
    DEFAULT_FRAME_MS,
    DEFAULT_JOIN_TIMEOUT_S,
    DEFAULT_MAX_BUFFER_SECONDS,
    SAMPLE_WIDTH_BYTES,
    AudioSource,
    CaptureError,
    CaptureSession,
    ConsentRequiredError,
    PipeWireAudioSource,
    UplinkMutedError,
    VoiceStateError,
)
from .tts import SpeechOutput, uplink_muted

RESUME_IDLE_MS = 500
DEFAULT_ENDPOINT_SILENCE_MS = 250
DEFAULT_MIN_UTTERANCE_MS = 20.0
DEFAULT_MAX_UTTERANCE_SECONDS = 12.0
_WAKE_TOKEN_RE = re.compile(r"[A-Za-z0-9]+(?:'[A-Za-z0-9]+)?")
_COMMAND_LEADING_PUNCT = " \t\r\n,.;:!?-–—\"'"


@dataclass(frozen=True)
class VoiceMetrics:
    """Measured timing facts; never inferred or fabricated."""

    capture_stop_ms: float | None = None
    transcribe_ms: float | None = None
    ptt_to_action_ms: float | None = None
    generation: int = 0


@dataclass(frozen=True)
class PushToTalkResult:
    """Outcome of one push-to-talk utterance."""

    generation: int
    transcript: Transcript
    cancelled: bool = False
    action_executed: bool = False
    action_result: object | None = None
    reason: str | None = None
    capture_stop_ms: float | None = None
    transcribe_ms: float | None = None
    release_to_action_ms: float | None = None
    captured_ms: float = 0.0
    captured_bytes: int = 0


@dataclass(frozen=True)
class _WorkerOutcome:
    transcript: Transcript
    cancelled: bool
    action_executed: bool
    action_result: object | None
    reason: str | None
    transcribe_ms: float
    release_to_action_ms: float | None


def _invoke_transcriber(
    transcriber: TranscriberProtocol,
    pcm: bytes,
    timeout_s: float | None,
) -> Transcript:
    method = transcriber.transcribe
    try:
        signature = inspect.signature(method)
    except TypeError, ValueError:
        raw: Any = method(pcm, timeout_s=timeout_s)
    else:
        accepts_timeout = "timeout_s" in signature.parameters or any(
            parameter.kind is inspect.Parameter.VAR_KEYWORD
            for parameter in signature.parameters.values()
        )
        if timeout_s is not None and accepts_timeout:
            raw = method(pcm, timeout_s=timeout_s)
        else:
            raw = method(pcm)
    if not isinstance(raw, Transcript):
        return Transcript(error="malformed_transcript_result")
    return raw


class PushToTalkController:
    """Explicit-consent push-to-talk microphone controller.

    Microphone capture stays off until ``start()`` is called with explicit
    consent. ``stop()`` closes capture first (indicator off), then transcribes
    in a cancellable worker generation and invokes the action executor only if
    the generation is still current and the transcript is valid/policy-allowed.
    """

    def __init__(
        self,
        *,
        transcriber: TranscriberProtocol | None = None,
        source_factory: Callable[[], AudioSource] | None = None,
        source: AudioSource | None = None,
        speech_output: SpeechOutput | None = None,
        action_executor: Callable[[str], object] | None = None,
        policy: Callable[[Transcript], bool] | None = None,
        indicator: Callable[[bool], None] | None = None,
        consent: bool = False,
        monotonic: Callable[[], float] = time.monotonic,
        inference_timeout_s: float | None = DEFAULT_TIMEOUT_S,
        max_buffer_seconds: float = DEFAULT_MAX_BUFFER_SECONDS,
        frame_ms: int = DEFAULT_FRAME_MS,
        join_timeout_s: float = DEFAULT_JOIN_TIMEOUT_S,
    ) -> None:
        if source_factory is not None and source is not None:
            raise ValueError("provide either source_factory or source, not both")
        if inference_timeout_s is not None and (
            isinstance(inference_timeout_s, bool)
            or not isinstance(inference_timeout_s, (int, float))
            or not math.isfinite(float(inference_timeout_s))
            or float(inference_timeout_s) <= 0
        ):
            raise ValueError("inference_timeout_s must be positive or None")
        self._transcriber = transcriber
        self._source_factory = source_factory
        self._source = source
        self._speech_output = speech_output
        self._action_executor = action_executor
        self._policy = policy
        self._indicator = indicator
        self._consent = consent is True
        self._monotonic = monotonic
        self._inference_timeout_s = (
            float(inference_timeout_s) if inference_timeout_s is not None else None
        )
        self._max_buffer_seconds = float(max_buffer_seconds)
        self._frame_ms = frame_ms
        self._join_timeout_s = join_timeout_s
        self._lock = threading.RLock()
        self._condition = threading.Condition(self._lock)
        self._generation = 0
        self._listening = False
        self._starting = False
        self._capture_closing = False
        self._inference_running = False
        self._closed = False
        self._capture: CaptureSession | None = None
        self._state = "off"
        self._indicator_visible = False
        self._last_result: PushToTalkResult | None = None
        self._metrics = VoiceMetrics()

    @property
    def consent(self) -> bool:
        with self._lock:
            return self._consent

    @property
    def generation(self) -> int:
        with self._lock:
            return self._generation

    @property
    def listening(self) -> bool:
        with self._lock:
            return self._listening

    @property
    def state(self) -> str:
        with self._lock:
            return self._state

    @property
    def indicator_visible(self) -> bool:
        with self._lock:
            return self._indicator_visible

    @property
    def microphone_open(self) -> bool:
        with self._lock:
            capture = self._capture
        return bool(capture is not None and capture.active)

    @property
    def uplink_muted(self) -> bool:
        return uplink_muted(self._speech_output)

    @property
    def metrics(self) -> VoiceMetrics:
        with self._lock:
            return self._metrics

    @property
    def last_result(self) -> PushToTalkResult | None:
        with self._lock:
            return self._last_result

    def grant_consent(self) -> None:
        """Record explicit user consent for microphone capture."""

        with self._lock:
            self._consent = True

    def set_consent(self, consent: bool) -> None:
        if not isinstance(consent, bool):
            raise TypeError("consent must be a bool")
        if consent:
            self.grant_consent()
        else:
            self.revoke_consent()

    def revoke_consent(self) -> None:
        """Withdraw consent immediately and stop any active capture."""

        with self._lock:
            self._consent = False
        self.cancel()

    def _get_transcriber(self) -> TranscriberProtocol:
        with self._lock:
            if self._transcriber is None:
                self._transcriber = Transcriber()
            return self._transcriber

    def _make_source(self) -> AudioSource:
        if self._source_factory is not None:
            return self._source_factory()
        if self._source is not None:
            return self._source
        return PipeWireAudioSource()

    def _handle_capture_indicator(self, visible: bool) -> None:
        with self._lock:
            self._indicator_visible = visible
        if self._indicator is not None:
            self._indicator(visible)

    def start(self) -> int:
        """Open the microphone with explicit consent and return the generation."""

        with self._lock:
            if self._closed:
                raise VoiceStateError("controller is closed")
            if not self._consent:
                raise ConsentRequiredError(
                    "explicit user consent is required before opening the microphone"
                )
            if uplink_muted(self._speech_output):
                raise UplinkMutedError("uplink is muted while speech output is active")
            if self._listening or self._starting:
                raise VoiceStateError("push-to-talk is already active")
            if self._state == "processing" or self._capture_closing or self._inference_running:
                raise VoiceStateError("Previous recognition is still finishing. Try again.")
            source = self._make_source()
            self._starting = True
            self._generation += 1
            generation = self._generation
            self._state = "starting"
            capture = CaptureSession(
                source,
                consent=True,
                indicator=self._handle_capture_indicator,
                max_buffer_seconds=self._max_buffer_seconds,
                frame_ms=self._frame_ms,
                monotonic=self._monotonic,
                join_timeout_s=self._join_timeout_s,
                mute_provider=lambda: uplink_muted(self._speech_output),
            )
            self._capture = capture
        try:
            capture.start()
        except Exception:
            with self._lock:
                if self._capture is capture:
                    self._capture = None
                self._starting = False
                self._listening = False
                self._state = "off"
                self._indicator_visible = False
            raise
        with self._lock:
            cancelled = self._generation != generation or self._capture is not capture
            if not cancelled:
                self._starting = False
                self._listening = True
                self._state = "listening"
        if cancelled:
            try:
                capture.cancel()
            finally:
                with self._lock:
                    self._starting = False
            raise VoiceStateError("capture was cancelled while opening")
        return generation

    def cancel(self) -> None:
        """Cancel the current utterance/inference and invalidate its generation."""

        with self._condition:
            self._generation += 1
            capture = self._capture
            self._capture = None
            self._listening = False
            self._state = "off"
            if capture is not None:
                self._capture_closing = True
            self._condition.notify_all()
        if capture is not None:
            try:
                capture.cancel()
            finally:
                with self._lock:
                    self._capture_closing = False
        transcriber = self._transcriber
        if transcriber is not None:
            cancel_method = getattr(transcriber, "cancel", None)
            if callable(cancel_method):
                try:
                    cancel_method()
                except Exception:
                    pass

    def stop(
        self,
        *,
        timeout_s: float | None = None,
        on_processing: Callable[[], None] | None = None,
    ) -> PushToTalkResult | None:
        """Close capture promptly, transcribe, and conditionally execute an action."""

        timeout = self._inference_timeout_s if timeout_s is None else timeout_s
        if timeout is not None and (not math.isfinite(timeout) or timeout <= 0):
            raise ValueError("timeout_s must be positive")
        release_time = self._monotonic()
        with self._lock:
            capture = self._capture if self._listening else None
            opening = self._starting
            generation = self._generation
            if capture is not None:
                self._capture = None
                self._capture_closing = True
                self._listening = False
                self._state = "processing"
        if opening:
            self.cancel()
            return None
        if capture is None:
            return None
        try:
            pcm = capture.stop()
        except KeyboardInterrupt:
            capture.cancel()
            self.cancel()
            raise
        finally:
            with self._lock:
                self._capture_closing = False
        capture_stop_ms = capture.last_stop_ms
        captured_ms = len(pcm) * 1000.0 / BYTES_PER_SECOND
        captured_bytes = len(pcm)
        with self._lock:
            stale_after_capture = self._generation != generation or self._closed
        if stale_after_capture:
            result = PushToTalkResult(
                generation=generation,
                transcript=Transcript(error="cancelled"),
                cancelled=True,
                reason="cancelled_during_capture",
                capture_stop_ms=capture_stop_ms,
                captured_ms=captured_ms,
                captured_bytes=captured_bytes,
            )
            self._record_result(result)
            return result
        error = capture.last_error
        if uplink_muted(self._speech_output):
            error = "tts_active_uplink_muted"
        if error or not pcm or not EnergyVad(rms_threshold=80).is_speech(pcm):
            error = error or ("no_speech_detected" if pcm else "empty_audio")
            result = PushToTalkResult(
                generation=generation,
                transcript=Transcript(error=error),
                reason=error,
                capture_stop_ms=capture_stop_ms,
                captured_ms=captured_ms,
                captured_bytes=captured_bytes,
            )
            self._record_result(result)
            return result

        if on_processing is not None:
            try:
                on_processing()
            except Exception:
                self.cancel()
                raise

        holder: dict[str, _WorkerOutcome] = {}
        done = threading.Event()
        dispatch_started = threading.Event()

        def worker() -> None:
            transcribe_started = self._monotonic()
            try:
                transcriber = self._get_transcriber()
                transcript = _invoke_transcriber(transcriber, pcm, timeout)
            except Exception as exc:
                transcript = Transcript(error=f"transcription_failed: {exc}")
            transcribe_ms = max(0.0, (self._monotonic() - transcribe_started) * 1000.0)
            with self._lock:
                stale = self._generation != generation or self._closed
            if stale:
                outcome = _WorkerOutcome(
                    transcript=transcript,
                    cancelled=True,
                    action_executed=False,
                    action_result=None,
                    reason="cancelled_during_inference",
                    transcribe_ms=transcribe_ms,
                    release_to_action_ms=None,
                )
            else:
                validated, error = validate_transcript_for_execution(transcript)
                if validated is None:
                    outcome = _WorkerOutcome(
                        transcript=transcript,
                        cancelled=False,
                        action_executed=False,
                        action_result=None,
                        reason=error,
                        transcribe_ms=transcribe_ms,
                        release_to_action_ms=None,
                    )
                else:
                    policy_ok = True
                    policy_error: str | None = None
                    if self._policy is not None:
                        try:
                            policy_ok = bool(self._policy(validated))
                        except Exception as exc:
                            policy_ok = False
                            policy_error = f"policy_error: {exc}"
                    if not policy_ok:
                        outcome = _WorkerOutcome(
                            transcript=validated,
                            cancelled=False,
                            action_executed=False,
                            action_result=None,
                            reason=policy_error or "policy_denied",
                            transcribe_ms=transcribe_ms,
                            release_to_action_ms=None,
                        )
                    else:
                        executor = self._action_executor
                        with self._condition:
                            stale_now = self._generation != generation or self._closed
                            muted = uplink_muted(self._speech_output)
                            if not stale_now and not muted and executor is not None:
                                dispatch_started.set()
                                self._condition.notify_all()
                        if muted:
                            outcome = _WorkerOutcome(
                                validated,
                                False,
                                False,
                                None,
                                "tts_active_uplink_muted",
                                transcribe_ms,
                                None,
                            )
                        elif stale_now:
                            outcome = _WorkerOutcome(
                                transcript=validated,
                                cancelled=True,
                                action_executed=False,
                                action_result=None,
                                reason="cancelled_during_inference",
                                transcribe_ms=transcribe_ms,
                                release_to_action_ms=None,
                            )
                        elif executor is None:
                            outcome = _WorkerOutcome(
                                transcript=validated,
                                cancelled=False,
                                action_executed=False,
                                action_result=None,
                                reason="no_action_executor",
                                transcribe_ms=transcribe_ms,
                                release_to_action_ms=None,
                            )
                        else:
                            action_started = self._monotonic()
                            release_to_action_ms = max(
                                0.0, (action_started - release_time) * 1000.0
                            )
                            try:
                                action_result: object | None = executor(validated.text)
                                action_executed = True
                                reason: str | None = None
                            except Exception as exc:
                                action_result = None
                                action_executed = False
                                reason = f"action_failed: {exc}"
                            outcome = _WorkerOutcome(
                                transcript=validated,
                                cancelled=False,
                                action_executed=action_executed,
                                action_result=action_result,
                                reason=reason,
                                transcribe_ms=transcribe_ms,
                                release_to_action_ms=release_to_action_ms,
                            )
            with self._condition:
                holder["outcome"] = outcome
                self._inference_running = False
                done.set()
                self._condition.notify_all()

        thread = threading.Thread(
            target=worker,
            name="skynet-voice-ptt-inference",
            daemon=True,
        )
        with self._lock:
            if self._generation != generation or self._closed:
                result = PushToTalkResult(
                    generation=generation,
                    transcript=Transcript(error="cancelled"),
                    cancelled=True,
                    reason="cancelled_during_inference",
                    capture_stop_ms=capture_stop_ms,
                    captured_ms=captured_ms,
                    captured_bytes=captured_bytes,
                )
                self._record_result(result)
                return result
            self._inference_running = True
            try:
                thread.start()
            except RuntimeError:
                self._inference_running = False
                self._state = "off"
                raise
        with self._condition:

            def finished_or_cancelled() -> bool:
                return done.is_set() or self._generation != generation or self._closed

            timed_out = not self._condition.wait_for(
                lambda: finished_or_cancelled() or dispatch_started.is_set(), timeout=timeout
            )
            if timed_out:
                self._generation += 1
                self._state = "off"
            else:
                self._condition.wait_for(finished_or_cancelled)
            cancelled_now = self._generation != generation or self._closed
            outcome_value = holder.get("outcome")
        if cancelled_now and not done.is_set():
            result = PushToTalkResult(
                generation=generation,
                transcript=Transcript(
                    error="transcription_deadline_exceeded" if timed_out else "cancelled"
                ),
                cancelled=True,
                reason="transcription_deadline_exceeded"
                if timed_out
                else "cancelled_during_inference",
                capture_stop_ms=capture_stop_ms,
                transcribe_ms=None,
                release_to_action_ms=None,
                captured_ms=captured_ms,
                captured_bytes=captured_bytes,
            )
            self._record_result(result)
            return result
        if outcome_value is None:
            outcome_value = _WorkerOutcome(
                transcript=Transcript(error="transcription_failed"),
                cancelled=True,
                action_executed=False,
                action_result=None,
                reason="cancelled_during_inference",
                transcribe_ms=0.0,
                release_to_action_ms=None,
            )
        result = PushToTalkResult(
            generation=generation,
            transcript=outcome_value.transcript,
            cancelled=outcome_value.cancelled,
            action_executed=outcome_value.action_executed,
            action_result=outcome_value.action_result,
            reason=outcome_value.reason,
            capture_stop_ms=capture_stop_ms,
            transcribe_ms=outcome_value.transcribe_ms,
            release_to_action_ms=outcome_value.release_to_action_ms,
            captured_ms=captured_ms,
            captured_bytes=captured_bytes,
        )
        self._record_result(result)
        return result

    def _record_result(self, result: PushToTalkResult) -> None:
        with self._lock:
            if self._generation == result.generation:
                self._state = "off"
            if self._last_result is not None and self._last_result.generation > result.generation:
                return
            self._last_result = result
            self._metrics = VoiceMetrics(
                capture_stop_ms=result.capture_stop_ms,
                transcribe_ms=result.transcribe_ms,
                ptt_to_action_ms=result.release_to_action_ms,
                generation=result.generation,
            )

    def close(self) -> None:
        with self._condition:
            self._closed = True
            self._consent = False
        self.cancel()


# ---------------------------------------------------------------------------
# Optional wake-phrase / VAD listening state machine
# ---------------------------------------------------------------------------


class ListeningState(StrEnum):
    OFF = "off"
    LISTENING = "listening"
    COLLECTING = "collecting"
    ACTING = "acting"
    BARGE_IN_COOLDOWN = "barge_in_cooldown"
    PLAN_INVALID = "plan_invalid"


@dataclass(frozen=True)
class ListeningResult:
    state: str
    suppressed: str | None = None
    wake_detected: bool = False
    command: str | None = None
    executed: bool = False
    barge_in: bool = False
    batch_cancelled: bool = False
    transcript: Transcript | None = None


@runtime_checkable
class VoiceActivityDetector(Protocol):
    def is_speech(self, pcm_16khz_mono: bytes) -> bool: ...


class EnergyVad:
    """Simple bounded-energy VAD used only when no detector is injected."""

    def __init__(self, *, rms_threshold: float = 500.0) -> None:
        if not (isinstance(rms_threshold, (int, float)) and rms_threshold >= 0):
            raise ValueError("rms_threshold must be non-negative")
        self._threshold = float(rms_threshold)

    def is_speech(self, pcm_16khz_mono: bytes) -> bool:
        usable = len(pcm_16khz_mono) - (len(pcm_16khz_mono) % SAMPLE_WIDTH_BYTES)
        if usable <= 0:
            return False
        samples = array.array("h")
        samples.frombytes(pcm_16khz_mono[:usable])
        if sys.byteorder != "little":
            samples.byteswap()
        if not samples:
            return False
        energy = sum(sample * sample for sample in samples) / len(samples)
        return math.sqrt(energy) >= self._threshold


def _wake_tokens(phrase: str) -> list[str]:
    return [match.group(0).lower() for match in _WAKE_TOKEN_RE.finditer(phrase)]


def match_wake_phrase(text: str, wake_phrase: str) -> str | None:
    """Return the command after an exact leading wake phrase, else ``None``.

    False wake phrases such as "hey skynetly", "they skynet", or hyphenated
    near-matches do not match. The returned command preserves original case.
    """

    expected = _wake_tokens(wake_phrase)
    if not expected:
        return None
    matches = list(_WAKE_TOKEN_RE.finditer(text))
    if len(matches) < len(expected):
        return None
    for index, expected_token in enumerate(expected):
        match = matches[index]
        if match.group(0).lower() != expected_token:
            return None
        if index > 0:
            separator = text[matches[index - 1].end() : match.start()]
            if not any(char.isspace() for char in separator):
                return None
            if any(char.isalnum() for char in separator):
                return None
    last_end = matches[len(expected) - 1].end()
    return text[last_end:].lstrip(_COMMAND_LEADING_PUNCT).strip()


def _vad_speech(
    vad: VoiceActivityDetector | Callable[[bytes], bool],
    pcm: bytes,
) -> bool:
    is_speech = getattr(vad, "is_speech", None)
    if callable(is_speech):
        return bool(is_speech(pcm))
    if callable(vad):
        return bool(vad(pcm))
    raise TypeError("vad must be callable or expose is_speech")


class ListeningController:
    """Optional wake-phrase listening state machine (microphone off by default).

    ``feed()`` drives the state machine from bounded 16 kHz mono PCM chunks;
    ``start()`` can also attach a local capture source via ``source_factory``
    or ``source``. All VAD/ASR/cancellation behavior is exercised through the
    same state transitions in tests and production.
    """

    def __init__(
        self,
        *,
        vad: VoiceActivityDetector | Callable[[bytes], bool] | None = None,
        transcriber: TranscriberProtocol | None = None,
        wake_phrase: str = "hey skynet",
        consent: bool = False,
        speech_output: SpeechOutput | None = None,
        indicator: Callable[[bool], None] | None = None,
        action_executor: Callable[[str], object] | None = None,
        policy: Callable[[Transcript], bool] | None = None,
        cancel_batch: Callable[[], None] | None = None,
        plan_valid: Callable[[], bool] | None = None,
        initial_plan_valid: bool = False,
        source_factory: Callable[[], AudioSource] | None = None,
        source: AudioSource | None = None,
        monotonic: Callable[[], float] = time.monotonic,
        idle_resume_ms: int = RESUME_IDLE_MS,
        endpoint_silence_ms: int = DEFAULT_ENDPOINT_SILENCE_MS,
        max_utterance_seconds: float = DEFAULT_MAX_UTTERANCE_SECONDS,
        min_utterance_ms: float = DEFAULT_MIN_UTTERANCE_MS,
        frame_ms: int = DEFAULT_FRAME_MS,
        inference_timeout_s: float | None = DEFAULT_TIMEOUT_S,
        join_timeout_s: float = DEFAULT_JOIN_TIMEOUT_S,
    ) -> None:
        if source_factory is not None and source is not None:
            raise ValueError("provide either source_factory or source, not both")
        if not _wake_tokens(wake_phrase):
            raise ValueError("wake_phrase must contain at least one word")
        if type(idle_resume_ms) is not int or idle_resume_ms < 0:
            raise ValueError("idle_resume_ms must be a non-negative integer")
        if type(endpoint_silence_ms) is not int or endpoint_silence_ms <= 0:
            raise ValueError("endpoint_silence_ms must be a positive integer")
        if not (isinstance(max_utterance_seconds, (int, float)) and max_utterance_seconds > 0):
            raise ValueError("max_utterance_seconds must be positive")
        self._vad: VoiceActivityDetector | Callable[[bytes], bool] = (
            vad if vad is not None else EnergyVad()
        )
        self._transcriber = transcriber
        self._wake_phrase = wake_phrase
        self._consent = consent is True
        self._speech_output = speech_output
        self._indicator = indicator
        self._action_executor = action_executor
        self._policy = policy
        self._cancel_batch_callback = cancel_batch
        self._plan_valid_callback = plan_valid
        self._plan_valid_state = bool(initial_plan_valid)
        self._source_factory = source_factory
        self._source = source
        self._monotonic = monotonic
        self._idle_resume_ms = idle_resume_ms
        self._endpoint_silence_ms = endpoint_silence_ms
        self._max_utterance_bytes = int(max_utterance_seconds * BYTES_PER_SECOND)
        self._min_utterance_ms = float(min_utterance_ms)
        self._frame_ms = frame_ms
        self._inference_timeout_s = inference_timeout_s
        self._join_timeout_s = join_timeout_s
        self._lock = threading.RLock()
        self._enabled = False
        self._capture: CaptureSession | None = None
        self._state = ListeningState.OFF
        self._indicator_visible = False
        self._last_timestamp: float | None = None
        self._last_speech_time: float | None = None
        self._utterance = bytearray()
        self._pending_actions: list[Callable[[], object]] = []
        self._batch_id = 0
        self._commands_executed = 0
        self._wake_detections = 0
        self._barge_in_count = 0
        self._cancelled_batches = 0
        self._suppressed_count = 0
        self._last_result: ListeningResult | None = None

    @property
    def consent(self) -> bool:
        with self._lock:
            return self._consent

    @property
    def state(self) -> ListeningState:
        with self._lock:
            return self._state

    @property
    def enabled(self) -> bool:
        with self._lock:
            return self._enabled

    @property
    def microphone_open(self) -> bool:
        with self._lock:
            capture = self._capture
            enabled = self._enabled
        if capture is not None:
            return capture.active
        return enabled

    @property
    def indicator_visible(self) -> bool:
        with self._lock:
            return self._indicator_visible

    @property
    def uplink_muted(self) -> bool:
        return uplink_muted(self._speech_output)

    @property
    def plan_valid(self) -> bool:
        return self._is_plan_valid()

    @property
    def commands_executed(self) -> int:
        with self._lock:
            return self._commands_executed

    @property
    def wake_detections(self) -> int:
        with self._lock:
            return self._wake_detections

    @property
    def barge_in_count(self) -> int:
        with self._lock:
            return self._barge_in_count

    @property
    def cancelled_batches(self) -> int:
        with self._lock:
            return self._cancelled_batches

    @property
    def suppressed_count(self) -> int:
        with self._lock:
            return self._suppressed_count

    @property
    def pending_action_count(self) -> int:
        with self._lock:
            return len(self._pending_actions)

    @property
    def last_result(self) -> ListeningResult | None:
        with self._lock:
            return self._last_result

    def _is_plan_valid(self) -> bool:
        if self._plan_valid_callback is not None:
            try:
                return bool(self._plan_valid_callback())
            except Exception:
                return False
        return self._plan_valid_state

    def set_plan_valid(self, valid: bool) -> None:
        with self._lock:
            self._plan_valid_state = bool(valid)

    def grant_consent(self) -> None:
        with self._lock:
            self._consent = True

    def set_consent(self, consent: bool) -> None:
        if not isinstance(consent, bool):
            raise TypeError("consent must be a bool")
        if consent:
            self.grant_consent()
        else:
            self.revoke_consent()

    def revoke_consent(self) -> None:
        with self._lock:
            self._consent = False
        if self.enabled:
            self.stop()

    def _set_indicator_state(self, visible: bool) -> None:
        with self._lock:
            self._indicator_visible = visible
        if self._indicator is not None:
            self._indicator(visible)

    def _lower_indicator_safe(self) -> None:
        try:
            self._set_indicator_state(False)
        except Exception:
            with self._lock:
                self._indicator_visible = False

    def _capture_chunk(self, chunk: bytes) -> None:
        try:
            self.feed(chunk)
        except Exception:
            with self._lock:
                self._last_result = ListeningResult(
                    state=str(self._state),
                    suppressed="capture_feed_failed",
                )

    def _capture_muted(self) -> None:
        with self._lock:
            self._suppress_playback_locked()

    def _suppress_playback_locked(self) -> ListeningResult:
        self._utterance.clear()
        if self._state is ListeningState.COLLECTING:
            self._state = ListeningState.LISTENING
        return self._suppressed_locked("tts_active_uplink_muted")

    def start(self) -> None:
        """Enable optional listening with explicit consent and visible indicator."""

        with self._lock:
            if self._enabled:
                raise VoiceStateError("listening is already enabled")
            if not self._consent:
                raise ConsentRequiredError(
                    "explicit user consent is required before opening the microphone"
                )
            if uplink_muted(self._speech_output):
                raise UplinkMutedError("uplink is muted while speech output is active")
            self._enabled = True
            self._state = ListeningState.LISTENING
            self._utterance.clear()
            self._last_speech_time = None
            self._last_timestamp = None
            self._pending_actions.clear()
        source_factory = self._source_factory
        source = self._source
        if source_factory is not None or source is not None:
            try:
                audio_source = source_factory() if source_factory is not None else source
                if audio_source is None:
                    raise CaptureError("no audio source configured")
                capture = CaptureSession(
                    audio_source,
                    consent=True,
                    indicator=self._set_indicator_state,
                    on_chunk=self._capture_chunk,
                    on_muted=self._capture_muted,
                    max_buffer_seconds=DEFAULT_MAX_BUFFER_SECONDS,
                    frame_ms=self._frame_ms,
                    monotonic=self._monotonic,
                    join_timeout_s=self._join_timeout_s,
                    mute_provider=lambda: uplink_muted(self._speech_output),
                )
                with self._lock:
                    self._capture = capture
                capture.start()
            except Exception:
                with self._lock:
                    self._capture = None
                    self._enabled = False
                    self._state = ListeningState.OFF
                    self._indicator_visible = False
                self._lower_indicator_safe()
                raise
        else:
            try:
                self._set_indicator_state(True)
            except Exception as exc:
                with self._lock:
                    self._enabled = False
                    self._state = ListeningState.OFF
                    self._indicator_visible = False
                raise CaptureError(f"visible listening indicator failed: {exc}") from exc

    def stop(self) -> None:
        """Disable listening, close capture, and turn the indicator off."""

        with self._lock:
            capture = self._capture
            self._capture = None
            self._enabled = False
            self._state = ListeningState.OFF
            self._utterance.clear()
            self._pending_actions.clear()
        if capture is not None:
            capture.stop()
        with self._lock:
            needs_lower = self._indicator_visible
        if needs_lower:
            self._lower_indicator_safe()

    def _suppressed_locked(self, reason: str) -> ListeningResult:
        self._suppressed_count += 1
        result = ListeningResult(state=str(self._state), suppressed=reason)
        self._last_result = result
        return result

    def _cancel_pending_locked(self) -> bool:
        cancelled = bool(self._pending_actions)
        self._pending_actions.clear()
        callback = self._cancel_batch_callback
        if callback is not None:
            try:
                callback()
            except Exception:
                pass
            cancelled = True
        if cancelled:
            self._cancelled_batches += 1
        return cancelled

    def _maybe_resume_locked(self, now: float) -> bool:
        if self._state not in (
            ListeningState.BARGE_IN_COOLDOWN,
            ListeningState.PLAN_INVALID,
        ):
            return False
        last = self._last_speech_time
        idle_ms = float("inf") if last is None else (now - last) * 1000.0
        if idle_ms < self._idle_resume_ms:
            return False
        if self._is_plan_valid():
            self._state = ListeningState.LISTENING
            return True
        self._state = ListeningState.PLAN_INVALID
        return False

    def _validate_timestamp(self, timestamp: float | None) -> float | None:
        if timestamp is None:
            now = self._monotonic()
        else:
            if isinstance(timestamp, bool) or not isinstance(timestamp, (int, float)):
                return None
            now = float(timestamp)
        if not math.isfinite(now):
            return None
        if self._last_timestamp is not None and now < self._last_timestamp:
            now = self._last_timestamp
        self._last_timestamp = now
        return now

    def _trigger_barge_in_locked(self, now: float) -> ListeningResult:
        if self._state is not ListeningState.ACTING:
            return self._suppressed_locked("not_acting")
        self._last_speech_time = now
        self._barge_in_count += 1
        self._utterance.clear()
        cancelled = self._cancel_pending_locked()
        self._state = ListeningState.BARGE_IN_COOLDOWN
        result = ListeningResult(
            state=str(self._state),
            suppressed="barge_in_cancelled_batch",
            barge_in=True,
            batch_cancelled=cancelled,
        )
        self._last_result = result
        return result

    def feed(
        self,
        pcm_16khz_mono: bytes | bytearray | memoryview,
        *,
        timestamp: float | None = None,
    ) -> ListeningResult:
        """Feed one bounded PCM chunk and advance the listening state machine."""

        if not isinstance(pcm_16khz_mono, (bytes, bytearray, memoryview)):
            with self._lock:
                self._suppressed_count += 1
                return ListeningResult(state=str(self._state), suppressed="invalid_audio")
        pcm = bytes(pcm_16khz_mono)
        if not pcm:
            with self._lock:
                self._suppressed_count += 1
                return ListeningResult(state=str(self._state), suppressed="empty_audio")
        with self._lock:
            if not self._enabled or self._consent is not True:
                return self._suppressed_locked("microphone_off")
            now = self._validate_timestamp(timestamp)
            if now is None:
                return self._suppressed_locked("invalid_timestamp")
            if uplink_muted(self._speech_output):
                return self._suppress_playback_locked()
            try:
                speech = _vad_speech(self._vad, pcm)
            except Exception:
                speech = False
                self._utterance.clear()
                if self._state is ListeningState.COLLECTING:
                    self._state = ListeningState.LISTENING
                return self._suppressed_locked("vad_error")
            if self._state is ListeningState.ACTING:
                if speech:
                    return self._trigger_barge_in_locked(now)
                return ListeningResult(state=str(self._state))
            if self._state in (
                ListeningState.BARGE_IN_COOLDOWN,
                ListeningState.PLAN_INVALID,
            ):
                if speech:
                    self._last_speech_time = now
                    self._utterance.clear()
                    return self._suppressed_locked("waiting_for_idle_and_valid_plan")
                if self._maybe_resume_locked(now):
                    return ListeningResult(state=str(self._state), suppressed="resumed")
                if self._state is ListeningState.PLAN_INVALID:
                    reason = "plan_invalid"
                else:
                    reason = "barge_in_cooldown"
                return self._suppressed_locked(reason)
            if speech:
                if self._state is ListeningState.LISTENING:
                    self._state = ListeningState.COLLECTING
                    self._utterance.clear()
                self._utterance.extend(pcm)
                self._last_speech_time = now
                if len(self._utterance) > self._max_utterance_bytes:
                    self._utterance.clear()
                    self._state = ListeningState.LISTENING
                    return self._suppressed_locked("utterance_too_long")
                return ListeningResult(state=str(self._state))
            if self._state is ListeningState.COLLECTING:
                last = self._last_speech_time
                if last is not None and (now - last) * 1000.0 >= self._endpoint_silence_ms:
                    utterance = bytes(self._utterance)
                    self._utterance.clear()
                    self._state = ListeningState.LISTENING
                    return self._process_utterance_locked(utterance)
                return ListeningResult(state=str(self._state))
            return ListeningResult(state=str(self._state))

    def tick(self, *, timestamp: float | None = None) -> ListeningResult:
        """Advance idle/cooldown timers without audio (useful after TTS)."""

        with self._lock:
            if not self._enabled or self._consent is not True:
                return self._suppressed_locked("microphone_off")
            now = self._validate_timestamp(timestamp)
            if now is None:
                return self._suppressed_locked("invalid_timestamp")
            self._maybe_resume_locked(now)
            if self._state in (
                ListeningState.BARGE_IN_COOLDOWN,
                ListeningState.PLAN_INVALID,
            ):
                if self._state is ListeningState.PLAN_INVALID:
                    reason = "plan_invalid"
                else:
                    reason = "barge_in_cooldown"
                return ListeningResult(state=str(self._state), suppressed=reason)
            return ListeningResult(state=str(self._state))

    def _process_utterance_locked(self, pcm: bytes) -> ListeningResult:
        duration_ms = len(pcm) * 1000.0 / BYTES_PER_SECOND
        if duration_ms < self._min_utterance_ms:
            return self._suppressed_locked("utterance_too_short")
        with self._lock:
            transcriber = self._transcriber
        if transcriber is None:
            try:
                transcriber = Transcriber()
                with self._lock:
                    self._transcriber = transcriber
            except Exception as exc:
                self._suppressed_count += 1
                result = ListeningResult(
                    state=str(self._state),
                    suppressed="transcriber_unavailable",
                    transcript=Transcript(error=f"transcription_failed: {exc}"),
                )
                self._last_result = result
                return result
        try:
            transcript = _invoke_transcriber(transcriber, pcm, self._inference_timeout_s)
        except Exception as exc:
            transcript = Transcript(error=f"transcription_failed: {exc}")
        validated, error = validate_transcript_for_execution(transcript)
        if validated is None:
            self._suppressed_count += 1
            result = ListeningResult(
                state=str(self._state),
                suppressed=error,
                transcript=transcript,
            )
            self._last_result = result
            return result
        if uplink_muted(self._speech_output):
            return self._suppress_playback_locked()
        wake_command = match_wake_phrase(validated.text, self._wake_phrase)
        if wake_command is None:
            self._suppressed_count += 1
            result = ListeningResult(
                state=str(self._state),
                suppressed="no_wake_phrase",
                transcript=validated,
            )
            self._last_result = result
            return result
        self._wake_detections += 1
        if not wake_command:
            self._suppressed_count += 1
            result = ListeningResult(
                state=str(self._state),
                suppressed="empty_wake_command",
                wake_detected=True,
                transcript=validated,
            )
            self._last_result = result
            return result
        if self._policy is not None:
            try:
                allowed = bool(self._policy(validated))
            except Exception:
                allowed = False
            if not allowed:
                self._suppressed_count += 1
                result = ListeningResult(
                    state=str(self._state),
                    suppressed="policy_denied",
                    wake_detected=True,
                    command=wake_command,
                    transcript=validated,
                )
                self._last_result = result
                return result
        executor = self._action_executor
        if executor is None:
            self._suppressed_count += 1
            result = ListeningResult(
                state=str(self._state),
                suppressed="no_action_executor",
                wake_detected=True,
                command=wake_command,
                transcript=validated,
            )
            self._last_result = result
            return result
        executed = False
        reason: str | None = None
        try:
            executor(wake_command)
            executed = True
            self._commands_executed += 1
        except Exception as exc:
            reason = f"action_failed: {exc}"
        result = ListeningResult(
            state=str(self._state),
            suppressed=reason,
            wake_detected=True,
            command=wake_command,
            executed=executed,
            transcript=validated,
        )
        self._last_result = result
        return result

    def begin_action_batch(
        self,
        actions: Sequence[Callable[[], object]] = (),
    ) -> int:
        """Mark an action batch as active so speech triggers barge-in cancel."""

        with self._lock:
            if not self._enabled or self._consent is not True:
                raise VoiceStateError("listening is not enabled with consent")
            if self._state is ListeningState.ACTING:
                raise VoiceStateError("an action batch is already active")
            self._batch_id += 1
            self._pending_actions = list(actions)
            self._state = ListeningState.ACTING
            self._utterance.clear()
            return self._batch_id

    def run_next_action(self) -> bool:
        """Pop and run one queued action if the batch was not cancelled."""

        with self._lock:
            if self._state is not ListeningState.ACTING or not self._pending_actions:
                return False
            action = self._pending_actions.pop(0)
        action()
        return True

    def finish_action_batch(self) -> None:
        with self._lock:
            if self._state is ListeningState.ACTING:
                self._state = ListeningState.LISTENING
            self._pending_actions.clear()

    def barge_in(self, *, timestamp: float | None = None) -> ListeningResult:
        """Explicitly signal user speech while acting (e.g., from another UI)."""

        with self._lock:
            if not self._enabled or self._consent is not True:
                return self._suppressed_locked("microphone_off")
            now = self._validate_timestamp(timestamp)
            if now is None:
                return self._suppressed_locked("invalid_timestamp")
            if self._state is not ListeningState.ACTING:
                return self._suppressed_locked("not_acting")
            return self._trigger_barge_in_locked(now)

    def close(self) -> None:
        with self._lock:
            self._consent = False
        self.stop()
