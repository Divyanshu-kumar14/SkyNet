"""Push-to-talk microphone capture with explicit consent and bounded buffers.

Privacy and safety invariants enforced by this module:

- No microphone source is opened unless consent is explicitly ``True``.
- The visible indicator is raised before the source opens and is always
  lowered when capture stops, fails, or is cancelled.
- Audio is streamed from the local PipeWire adapter over stdout into an
  in-memory bounded buffer. No temporary audio files are created.
- The adapter command is executed without a shell and never writes to disk;
  ``pw-record``/``parec`` stream raw 16 kHz mono signed 16-bit PCM to stdout.
- Stopping closes the source promptly and records latency in milliseconds so
  the push-to-talk stop target (<100 ms) can be checked rather than assumed.
"""

from __future__ import annotations

import select
import shutil
import subprocess
import threading
import time
from collections.abc import Callable, Sequence
from typing import Protocol, runtime_checkable

SAMPLE_RATE_HZ = 16_000
CHANNELS = 1
SAMPLE_WIDTH_BYTES = 2
BYTES_PER_SECOND = SAMPLE_RATE_HZ * CHANNELS * SAMPLE_WIDTH_BYTES
DEFAULT_FRAME_MS = 40
DEFAULT_MAX_BUFFER_SECONDS = 30.0
DEFAULT_JOIN_TIMEOUT_S = 0.05
_MAX_READ_BYTES = 1024 * 1024


class VoiceError(RuntimeError):
    """Base error for local voice capture, ASR, TTS, and controller failures."""


class ConsentRequiredError(VoiceError):
    """Raised when capture is requested without explicit user consent."""


class CaptureError(VoiceError):
    """Raised when an audio capture source fails or is used incorrectly."""


class CaptureUnavailableError(CaptureError):
    """Raised when the local PipeWire capture adapter is unavailable."""


class CaptureMutedError(CaptureError):
    """Raised when uplink capture is muted while speech output is active."""


class VoiceStateError(VoiceError):
    """Raised for invalid controller or capture state transitions."""


class UplinkMutedError(VoiceError):
    """Raised when the uplink is muted because local speech output is active."""


@runtime_checkable
class AudioSource(Protocol):
    """Small local audio source abstraction, injectable for tests."""

    def open(self) -> None: ...

    def read(self, max_bytes: int) -> bytes: ...

    def close(self) -> None: ...


type PopenFactory = Callable[[list[str]], subprocess.Popen[bytes]]


class BoundedPcmBuffer:
    """Thread-safe bounded in-memory PCM buffer.

    Overflow drops the oldest bytes so the retained window stays bounded and
    recent push-to-talk audio is preserved. No audio is ever written to disk.
    """

    def __init__(
        self,
        max_bytes: int | None = None,
        *,
        max_seconds: float = DEFAULT_MAX_BUFFER_SECONDS,
        sample_rate: int = SAMPLE_RATE_HZ,
        channels: int = CHANNELS,
        sample_width_bytes: int = SAMPLE_WIDTH_BYTES,
    ) -> None:
        if type(sample_rate) is not int or sample_rate <= 0:
            raise ValueError("sample_rate must be a positive integer")
        if type(channels) is not int or channels <= 0:
            raise ValueError("channels must be a positive integer")
        if type(sample_width_bytes) is not int or sample_width_bytes <= 0:
            raise ValueError("sample_width_bytes must be a positive integer")
        if max_bytes is None:
            if not (isinstance(max_seconds, (int, float)) and max_seconds > 0):
                raise ValueError("max_seconds must be positive")
            max_bytes = int(sample_rate * channels * sample_width_bytes * float(max_seconds))
        if type(max_bytes) is not int or max_bytes < sample_width_bytes * channels:
            raise ValueError("max_bytes must be a positive frame-aligned integer")
        self._max_bytes = max_bytes
        self._bytes_per_second = sample_rate * channels * sample_width_bytes
        self._buffer = bytearray()
        self._dropped_bytes = 0
        self._lock = threading.Lock()

    @property
    def max_bytes(self) -> int:
        return self._max_bytes

    @property
    def byte_count(self) -> int:
        with self._lock:
            return len(self._buffer)

    @property
    def dropped_bytes(self) -> int:
        with self._lock:
            return self._dropped_bytes

    @property
    def duration_ms(self) -> float:
        return self.byte_count * 1000.0 / self._bytes_per_second

    def append(self, chunk: bytes | bytearray | memoryview) -> None:
        if not isinstance(chunk, (bytes, bytearray, memoryview)):
            raise TypeError("audio chunk must be bytes-like")
        data = bytes(chunk)
        if not data:
            return
        with self._lock:
            self._buffer.extend(data)
            overflow = len(self._buffer) - self._max_bytes
            if overflow > 0:
                del self._buffer[:overflow]
                self._dropped_bytes += overflow

    def drain(self) -> bytes:
        with self._lock:
            data = bytes(self._buffer)
            self._buffer.clear()
            return data

    def clear(self) -> None:
        with self._lock:
            self._buffer.clear()

    def snapshot(self) -> bytes:
        with self._lock:
            return bytes(self._buffer)


def pipewire_capture_command(
    executable: str,
    *,
    sample_rate: int = SAMPLE_RATE_HZ,
    channels: int = CHANNELS,
    target: str | None = None,
    stream: bool = False,
) -> list[str]:
    """Build the local PipeWire capture command that streams PCM to stdout."""

    name = executable.rsplit("/", 1)[-1]
    if name == "pw-record":
        options = ["--latency=20ms"] if stream else []
        if target is not None:
            options.extend(
                [
                    f"--target={target}",
                    "--properties={ node.dont-fallback = true node.dont-reconnect = true }",
                ]
            )
        return [
            executable,
            *options,
            "--rate",
            str(sample_rate),
            "--channels",
            str(channels),
            "--format",
            "s16",
            "--raw",
            "-",
        ]
    if name == "parec":
        return [
            executable,
            "--raw",
            "--format=s16le",
            f"--rate={sample_rate}",
            f"--channels={channels}",
            "--latency-msec=20",
        ]
    raise CaptureUnavailableError(f"unsupported PipeWire capture adapter: {executable}")


def default_pipewire_command() -> list[str]:
    """Resolve the installed PipeWire/PulseAudio capture CLI."""

    for candidate in ("pw-record", "parec"):
        found = shutil.which(candidate)
        if found is not None:
            return pipewire_capture_command(found)
    raise CaptureUnavailableError(
        "PipeWire capture unavailable: install pw-record (PipeWire) or parec (pulseaudio-utils)"
    )


def _default_popen(args: list[str]) -> subprocess.Popen[bytes]:
    return subprocess.Popen(
        args,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        bufsize=0,
        close_fds=True,
        shell=False,
    )


class PipeWireAudioSource:
    """Local subprocess adapter streaming raw PCM from PipeWire to stdout."""

    def __init__(
        self,
        *,
        command: Sequence[str] | None = None,
        sample_rate: int = SAMPLE_RATE_HZ,
        channels: int = CHANNELS,
        popen_factory: PopenFactory | None = None,
        read_timeout_s: float | None = None,
    ) -> None:
        if command is not None:
            if not command or any(not isinstance(part, str) or not part for part in command):
                raise ValueError("command must be a non-empty sequence of strings")
            self._command: list[str] | None = list(command)
        else:
            self._command = None
        self._sample_rate = sample_rate
        self._channels = channels
        self._popen = popen_factory if popen_factory is not None else _default_popen
        self._read_timeout_s = read_timeout_s
        self._process: subprocess.Popen[bytes] | None = None
        self._open = False
        self._lock = threading.Lock()

    @property
    def active(self) -> bool:
        with self._lock:
            return self._open

    @property
    def command(self) -> tuple[str, ...]:
        with self._lock:
            if self._command is not None:
                return tuple(self._command)
        return ()

    def open(self) -> None:
        with self._lock:
            if self._open:
                raise CaptureError("capture source is already open")
            command = self._command
            if command is None:
                command = default_pipewire_command()
            try:
                process = self._popen(command)
            except FileNotFoundError as exc:
                raise CaptureUnavailableError(f"capture adapter not found: {command[0]}") from exc
            except OSError as exc:
                raise CaptureUnavailableError(f"cannot start capture adapter: {exc}") from exc
            if getattr(process, "stdout", None) is None:
                try:
                    process.terminate()
                except OSError:
                    pass
                raise CaptureUnavailableError("capture adapter did not expose stdout")
            self._process = process
            self._open = True

    def read(self, max_bytes: int) -> bytes:
        if type(max_bytes) is not int or max_bytes <= 0 or max_bytes > _MAX_READ_BYTES:
            raise ValueError("max_bytes must be a positive bounded integer")
        with self._lock:
            if not self._open or self._process is None or self._process.stdout is None:
                raise CaptureError("capture source is not open")
            stream = self._process.stdout
        try:
            if self._read_timeout_s is not None:
                ready, _, _ = select.select([stream], [], [], self._read_timeout_s)
                if not ready:
                    raise CaptureUnavailableError("microphone stream stalled")
            data = stream.read(max_bytes)
        except (OSError, ValueError) as exc:
            raise CaptureError(f"capture read failed: {exc}") from exc
        if not data:
            raise CaptureUnavailableError(
                "microphone stream ended. Check the selected input and audio service."
            )
        if not isinstance(data, (bytes, bytearray)):
            raise CaptureError("capture adapter returned non-bytes audio")
        return bytes(data)

    def close(self) -> None:
        with self._lock:
            if not self._open and self._process is None:
                return
            process = self._process
            self._process = None
            self._open = False
        if process is None:
            return
        try:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=0.05)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=0.05)
        except OSError, subprocess.TimeoutExpired:
            pass
        finally:
            # The reader can hold the stream lock while blocked in read().
            if process.stdout is not None:
                try:
                    process.stdout.close()
                except OSError:
                    pass


class CaptureSession:
    """One explicit-consent capture session with bounded in-memory audio.

    ``on_chunk`` selects streaming mode for optional listening; when it is
    ``None`` push-to-talk audio is accumulated in the bounded buffer and
    returned once from ``stop()``.
    """

    def __init__(
        self,
        source: AudioSource,
        *,
        consent: bool = False,
        indicator: Callable[[bool], None] | None = None,
        on_chunk: Callable[[bytes], None] | None = None,
        on_muted: Callable[[], None] | None = None,
        buffer: BoundedPcmBuffer | None = None,
        max_buffer_seconds: float = DEFAULT_MAX_BUFFER_SECONDS,
        frame_ms: int = DEFAULT_FRAME_MS,
        monotonic: Callable[[], float] = time.monotonic,
        join_timeout_s: float = DEFAULT_JOIN_TIMEOUT_S,
        mute_provider: Callable[[], bool] | None = None,
    ) -> None:
        if type(frame_ms) is not int or not 1 <= frame_ms <= 1000:
            raise ValueError("frame_ms must be between 1 and 1000")
        if not (isinstance(join_timeout_s, (int, float)) and join_timeout_s >= 0):
            raise ValueError("join_timeout_s must be non-negative")
        self._source = source
        self._consent = consent is True
        self._indicator = indicator
        self._on_chunk = on_chunk
        self._on_muted = on_muted
        self._buffer = (
            buffer if buffer is not None else BoundedPcmBuffer(max_seconds=max_buffer_seconds)
        )
        self._frame_bytes = max(
            SAMPLE_WIDTH_BYTES,
            SAMPLE_RATE_HZ * CHANNELS * SAMPLE_WIDTH_BYTES * frame_ms // 1000,
        )
        self._monotonic = monotonic
        self._join_timeout_s = float(join_timeout_s)
        self._mute_provider = mute_provider
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._done_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._active = False
        self._indicator_visible = False
        self._last_stop_ms: float | None = None
        self._last_error: str | None = None

    @property
    def consent(self) -> bool:
        return self._consent

    @property
    def active(self) -> bool:
        with self._lock:
            return self._active

    @property
    def indicator_visible(self) -> bool:
        with self._lock:
            return self._indicator_visible

    @property
    def last_stop_ms(self) -> float | None:
        with self._lock:
            return self._last_stop_ms

    @property
    def last_error(self) -> str | None:
        with self._lock:
            return self._last_error

    @property
    def buffered_bytes(self) -> int:
        return self._buffer.byte_count

    @property
    def buffer(self) -> BoundedPcmBuffer:
        return self._buffer

    def _muted(self) -> bool:
        if self._mute_provider is None:
            return False
        try:
            return bool(self._mute_provider())
        except Exception:
            # Fail closed: if speech-output state cannot be checked, mute.
            return True

    def _set_indicator(self, visible: bool) -> None:
        if self._indicator is not None:
            self._indicator(visible)
        with self._lock:
            self._indicator_visible = visible

    def start(self) -> None:
        with self._lock:
            if self._active:
                raise VoiceStateError("capture is already active")
            if not self._consent:
                raise ConsentRequiredError(
                    "explicit user consent is required before opening the microphone"
                )
            if self._muted():
                raise CaptureMutedError("uplink is muted while speech output is active")
            self._last_error = None
            self._last_stop_ms = None
            self._stop_event = threading.Event()
            self._done_event = threading.Event()
            self._buffer.clear()
        try:
            self._set_indicator(True)
        except Exception as exc:
            self._set_indicator_safe(False)
            raise CaptureError(f"visible capture indicator failed: {exc}") from exc
        try:
            if self._stop_event.is_set():
                raise VoiceStateError("capture cancelled before opening the microphone")
            self._source.open()
            if self._stop_event.is_set():
                raise VoiceStateError("capture cancelled while opening the microphone")
        except Exception as exc:
            self._set_indicator_safe(False)
            self._close_source_safe()
            if isinstance(exc, VoiceError):
                raise
            raise CaptureUnavailableError(f"cannot open microphone source: {exc}") from exc
        with self._lock:
            self._active = True
            thread = threading.Thread(
                target=self._reader_loop,
                args=(self._stop_event,),
                name="skynet-voice-capture",
                daemon=True,
            )
            self._thread = thread
        try:
            thread.start()
        except Exception as exc:
            with self._lock:
                self._active = False
                self._thread = None
            self._close_source_safe()
            self._set_indicator_safe(False)
            raise CaptureError(f"cannot start capture reader: {exc}") from exc

    def _set_indicator_safe(self, visible: bool) -> None:
        try:
            self._set_indicator(visible)
        except Exception:
            with self._lock:
                self._indicator_visible = False

    def _close_source_safe(self) -> None:
        try:
            self._source.close()
        except Exception:
            pass

    def _reader_loop(self, stop_event: threading.Event) -> None:
        try:
            while not stop_event.is_set():
                try:
                    chunk = self._source.read(self._frame_bytes)
                except Exception as exc:
                    if not stop_event.is_set():
                        with self._lock:
                            self._last_error = f"capture_read_failed: {exc}"
                    break
                if not chunk:
                    break
                if stop_event.is_set():
                    break
                if not isinstance(chunk, (bytes, bytearray, memoryview)):
                    with self._lock:
                        self._last_error = "capture_read_failed: non-bytes audio chunk"
                    break
                data = bytes(chunk)
                if not data:
                    continue
                if self._muted():
                    if self._on_muted is not None:
                        self._on_muted()
                        continue
                    with self._lock:
                        self._last_error = "tts_active_uplink_muted"
                    self._buffer.clear()
                    break
                if self._on_chunk is not None:
                    try:
                        self._on_chunk(data)
                    except Exception as exc:
                        with self._lock:
                            self._last_error = f"capture_callback_failed: {exc}"
                        break
                else:
                    self._buffer.append(data)
        finally:
            with self._lock:
                failed = self._last_error is not None and not stop_event.is_set()
                if failed:
                    self._active = False
            if failed:
                self._close_source_safe()
                self._set_indicator_safe(False)
            self._done_event.set()

    def _shutdown(self, *, clear_buffer: bool) -> bytes:
        started = self._monotonic()
        with self._lock:
            was_active = self._active
            self._stop_event.set()
            self._active = False
            thread = self._thread
        self._close_source_safe()
        if thread is not None and thread.is_alive():
            thread.join(timeout=self._join_timeout_s)
        if clear_buffer:
            self._buffer.clear()
            pcm = b""
        elif self._on_chunk is not None:
            pcm = b""
        else:
            pcm = self._buffer.drain()
        if self.indicator_visible:
            self._set_indicator_safe(False)
        with self._lock:
            self._thread = None
            if was_active or thread is not None:
                self._last_stop_ms = max(0.0, (self._monotonic() - started) * 1000.0)
            self._done_event.set()
        return pcm

    def stop(self) -> bytes:
        """Stop capture, turn the indicator off, and return bounded PCM bytes."""

        return self._shutdown(clear_buffer=False)

    def cancel(self) -> None:
        """Close the source immediately and discard any captured audio."""

        self._shutdown(clear_buffer=True)


# Task-facing descriptive alias.
PushToTalkCapture = CaptureSession
