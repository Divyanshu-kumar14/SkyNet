"""Local full-duplex playback and fencing for text-only conversational turns."""

from __future__ import annotations

import os
import re
import subprocess
import threading
import time
import wave
from collections import deque
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from difflib import SequenceMatcher
from typing import IO

from skynet_agent.protocol import ProtocolError

Respond = Callable[[str, Callable[[str], None], threading.Event], None]
_SEGMENT = re.compile(r"^.{1,179}?[.!?](?=\s|$)", re.DOTALL)


@contextmanager
def echo_route(source: str | None, sink: str | None) -> Iterator[tuple[str, str]]:
    """Create a private AEC pair without moving default streams."""

    def pactl(*args: str) -> str:
        return subprocess.check_output(
            ["pactl", *args], text=True, stderr=subprocess.PIPE, timeout=3
        ).strip()

    source = source or pactl("get-default-source")
    sink = sink or pactl("get-default-sink")
    if source.endswith(".monitor"):
        raise ValueError("Full duplex requires a microphone source, not a monitor")
    name = f"skynet_aec_{os.getpid()}"
    module = pactl(
        "load-module",
        "module-echo-cancel",
        f"source_name={name}_mic",
        f"sink_name={name}_speaker",
        f"source_master={source}",
        f"sink_master={sink}",
        "rate=48000",
        "channels=1",
        "aec_method=webrtc",
        "aec_args=webrtc.noise_suppression=false",
    )
    try:
        yield f"{name}_mic", f"{name}_speaker"
    finally:
        pactl("unload-module", module)


class Duplex:
    """One playback worker. Only the current generation can enqueue audio."""

    def __init__(self, sink: str, voice: str, respond: Respond) -> None:
        self._player = [
            "pacat",
            "--playback",
            f"--device={sink}",
            "--latency-msec=25",
            "--raw",
            "--format=s16le",
            "--channels=1",
        ]
        self._synth = ["espeak-ng", "--stdin", "--stdout", "-v", voice]
        self._respond = respond
        self._ready = threading.Condition()
        self._queue: deque[tuple[int, str]] = deque(maxlen=24)
        self._generation = 0
        self._spoken_generation = 0
        self._recent: deque[tuple[float, float, str]] = deque(maxlen=4)
        self._voice_started = 0.0
        self._jobs: dict[int, threading.Event] = {}
        self._processes: tuple[subprocess.Popen[bytes], ...] = ()
        self._closed = False
        self.user_speaking = False
        self.interruptions = self.suppressed = self.dropped_segments = self.playback_errors = 0
        self.barge_in_at = self.first_synth_at = self.first_text_at = self.first_segment_at = 0.0
        self._worker = threading.Thread(target=self._play, name="skynet-tts", daemon=True)
        self._worker.start()

    def _silence_locked(self) -> None:
        self._spoken_generation = 0
        self._queue.clear()
        for proc in reversed(self._processes):
            proc.kill()

    def voice_activity(self, active: bool) -> None:
        with self._ready:
            self.user_speaking = active
            if active:
                self._voice_started = time.monotonic()
                if self._spoken_generation and (self._processes or self._queue):
                    self.interruptions += 1
                    self.barge_in_at = time.monotonic()
                self._silence_locked()
            else:
                self._ready.notify()

    def silence(self, *, cancel_response: bool = False) -> None:
        with self._ready:
            self._silence_locked()
            if cancel_response:
                self._generation += 1
                for cancel in self._jobs.values():
                    cancel.set()

    def matches_playback(self, text: str, speech_end_at: float) -> bool:
        words = " ".join(re.findall(r"\w+", text.casefold()))
        with self._ready:
            for started, until, segment in self._recent:
                if (
                    started <= speech_end_at <= until + 0.8
                    and words
                    and (words in segment or SequenceMatcher(None, words, segment).ratio() >= 0.8)
                ):
                    self.suppressed += 1
                    return True
        return False

    def superseded_utterance(self, speech_end_at: float) -> bool:
        with self._ready:
            return self._voice_started > speech_end_at

    def answer(
        self,
        text: str,
        show: Callable[[str], None],
        *,
        verbatim: bool = False,
        speech_end_at: float | None = None,
    ) -> None:
        with self._ready:
            if speech_end_at is not None and (
                self.user_speaking or self._voice_started > speech_end_at
            ):
                return
            self.silence(cancel_response=True)
            if self._closed or len(self._jobs) >= 2:
                show("Conversation is still draining. Try again shortly.")
                return
            generation = self._generation
            self._spoken_generation = generation
            self.first_text_at = self.first_synth_at = self.first_segment_at = 0.0
            cancel = self._jobs[generation] = threading.Event()
            self._ready.notify()

        def work() -> None:
            pending = ""
            segment_limit = 64

            def emit(delta: str, *, final: bool = False) -> None:
                nonlocal pending, segment_limit
                pending += "".join(char if char.isprintable() else " " for char in delta)
                with self._ready:
                    if generation != self._generation:
                        return
                    if pending and not self.first_text_at:
                        self.first_text_at = time.monotonic()
                while pending:
                    match = _SEGMENT.match(pending)
                    if match is not None and match.end() <= segment_limit:
                        end = match.end()
                    elif len(pending) >= segment_limit:
                        end = pending.rfind(" ", segment_limit // 2, segment_limit)
                        if end == -1:
                            end = segment_limit
                    elif final:
                        end = len(pending)
                    else:
                        break
                    segment, pending = pending[:end].strip(), pending[end:].lstrip()
                    if not segment:
                        continue
                    segment_limit = 180
                    with self._ready:
                        if generation != self._generation:
                            return
                        show(segment)
                        if generation == self._spoken_generation:
                            if len(self._queue) == self._queue.maxlen:
                                self.dropped_segments += 1
                            else:
                                self.first_segment_at = self.first_segment_at or time.monotonic()
                                self._queue.append((generation, segment))
                                self._ready.notify()

            try:
                if verbatim:
                    emit(text)
                else:
                    self._respond(text, emit, cancel)
                emit("", final=True)
            except (OSError, RuntimeError, ProtocolError, EOFError) as exc:
                with self._ready:
                    if generation == self._generation:
                        show(f"Conversation failed ({exc}).")
            finally:
                with self._ready:
                    del self._jobs[generation]

        threading.Thread(target=work, name="skynet-voice-generation", daemon=True).start()

    def _play(self) -> None:
        while True:
            with self._ready:
                self._ready.wait_for(
                    lambda: self._closed or (bool(self._queue) and not self.user_speaking)
                )
                if self._closed:
                    return
                generation, segment = self._queue.popleft()
            synth = player = None
            try:
                with self._ready:
                    if generation != self._spoken_generation:
                        continue
                    synth = subprocess.Popen(
                        self._synth,
                        stdin=subprocess.PIPE,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.DEVNULL,
                    )
                    self._processes = (synth,)
                assert synth.stdin is not None and synth.stdout is not None
                synth.stdin.write((segment + "\n").encode())
                synth.stdin.close()
                audio = wave.open(synth.stdout, "rb")
                first = audio.readframes(128)
                with self._ready:
                    if generation != self._spoken_generation:
                        continue
                    if not first or audio.getsampwidth() != 2 or audio.getnchannels() != 1:
                        self.playback_errors += 1
                        continue
                    self.first_synth_at = self.first_synth_at or time.monotonic()
                    player = subprocess.Popen(
                        [*self._player, f"--rate={audio.getframerate()}"],
                        stdin=subprocess.PIPE,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                    self._processes = (synth, player)
                    words = " ".join(re.findall(r"\w+", segment.casefold()))
                    self._recent.append((time.monotonic(), float("inf"), words))
                assert player.stdin is not None
                self._transfer(first, synth.stdout, player.stdin)
                if player.wait(timeout=25) != 0:
                    with self._ready:
                        if generation == self._spoken_generation:
                            self.playback_errors += 1
            except OSError, EOFError, wave.Error, subprocess.TimeoutExpired:
                with self._ready:
                    if generation == self._spoken_generation:
                        self.playback_errors += 1
            finally:
                for proc in (player, synth):
                    if proc is not None:
                        proc.kill()
                        proc.wait()
                        for stream in (proc.stdin, proc.stdout):
                            if stream is not None:
                                with suppress(OSError):
                                    stream.close()
                with self._ready:
                    self._processes = ()
                    if player is not None:
                        started, _, words = self._recent.pop()
                        self._recent.append((started, time.monotonic(), words))

    @staticmethod
    def _transfer(first: bytes, source: IO[bytes], sink: IO[bytes]) -> None:
        sink.write(first)
        sink.flush()
        while chunk := source.read(1024):
            sink.write(chunk)
        sink.close()

    def close(self) -> None:
        with self._ready:
            self._closed = True
            self.silence(cancel_response=True)
            self._ready.notify_all()
        self._worker.join(timeout=1)
