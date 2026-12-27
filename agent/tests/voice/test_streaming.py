from __future__ import annotations

import contextlib
import os
import threading
import time
from collections.abc import Callable
from queue import Queue
from typing import Any, Literal

import pytest

from skynet_agent.voice import asr, streaming
from skynet_agent.voice.asr import Transcript
from skynet_agent.voice.capture import CaptureUnavailableError, pipewire_capture_command
from skynet_agent.voice.controller import EnergyVad
from skynet_agent.voice.desktop import desktop_decoder, desktop_event, desktop_vad, stop_requested
from skynet_agent.voice.listen import route_final, terminal_session
from skynet_agent.voice.streaming import (
    FRAME_BYTES,
    FRAME_MS,
    RefinedDecoder,
    Speech,
    StreamingListener,
    Utterances,
)

SILENCE = bytes(FRAME_BYTES)
SPEECH = (1000).to_bytes(2, "little", signed=True) * (FRAME_BYTES // 2)


def test_desktop_voice_stop_requires_exact_final_wake_command() -> None:
    assert stop_requested(Speech("final", "SkyNet, emergency stop!"))
    assert stop_requested(Speech("final", "Sky net emergency stop"))
    assert not stop_requested(Speech("partial", "SkyNet emergency stop"))
    assert not stop_requested(Speech("final", "emergency stop"))
    assert not stop_requested(Speech("final", "Tell SkyNet emergency stop"))
    assert not stop_requested(Speech("final", "SkyNet emergency stop button"))


@pytest.mark.parametrize("opt_out,available", [(False, True), (True, True), (False, False)])
def test_desktop_decoder_selection(
    monkeypatch: pytest.MonkeyPatch, opt_out: bool, available: bool
) -> None:
    prepared = False

    class Whisper:
        def __init__(
            self, *, max_audio_seconds: int, single_pass: bool, speech_filter: bool
        ) -> None:
            assert max_audio_seconds == streaming.MAX_UTTERANCE_SECONDS
            assert single_pass and speech_filter

        def prepare(self) -> None:
            nonlocal prepared
            prepared = True
            if not available:
                raise FileNotFoundError("Whisper model is absent")

    decoder = Decoder()
    monkeypatch.delenv("SKYNET_DESKTOP_VOICE_REFINE", raising=False)
    if opt_out:
        monkeypatch.setenv("SKYNET_DESKTOP_VOICE_REFINE", "0")
    monkeypatch.setattr(streaming, "ZipformerDecoder", lambda _: decoder)
    monkeypatch.setattr(asr, "Transcriber", Whisper)

    selected, warning = desktop_decoder()
    assert prepared is not opt_out
    if opt_out or not available:
        assert selected is decoder
        assert warning == ("Whisper disabled" if opt_out else "Whisper unavailable")
    else:
        assert isinstance(selected, RefinedDecoder)
        assert warning is None


def test_desktop_vad_uses_energy_default_and_accepts_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("SKYNET_DESKTOP_VOICE_VAD_RMS", raising=False)
    assert desktop_vad().is_speech(SPEECH)
    monkeypatch.setenv("SKYNET_DESKTOP_VOICE_VAD_RMS", "12000")
    vad = desktop_vad()
    assert not vad.is_speech(SPEECH)
    assert vad.is_speech((12000).to_bytes(2, "little", signed=True) * (FRAME_BYTES // 2))
    monkeypatch.setenv("SKYNET_DESKTOP_VOICE_VAD_RMS", "nan")
    with pytest.raises(ValueError, match="SKYNET_DESKTOP_VOICE_VAD_RMS"):
        desktop_vad()


@pytest.mark.parametrize(
    "kind,text,refined,auto_send",
    [
        ("final", "", True, None),
        ("final", " … ", True, None),
        ("partial", "hello", True, False),
        ("final", "hello", False, False),
        ("final", "hello", True, True),
        ("final", "SkyNet emergency stop", True, False),
    ],
)
def test_desktop_auto_send_requires_usable_refined_final(
    kind: Literal["partial", "final"], text: str, refined: bool, auto_send: bool | None
) -> None:
    frame = desktop_event(Speech(kind, text), refined=refined)
    assert (frame["auto_send"] if frame is not None else None) is auto_send


class Decoder:
    def reset(self) -> None:
        self.calls = 0

    def accept(self, pcm: bytes) -> str:
        self.calls += 1
        return "start task open calculator" if self.calls >= 3 else ""

    def finish(self) -> str:
        return "start task open calculator"


class Source:
    def __init__(self) -> None:
        self.data: Queue[bytes] = Queue()
        self.closed = threading.Event()

    def open(self) -> None:
        pass

    def read(self, max_bytes: int) -> bytes:
        data = self.data.get(timeout=3)
        if not data:
            raise CaptureUnavailableError("disconnected")
        assert len(data) <= max_bytes
        return data

    def close(self) -> None:
        self.closed.set()
        self.data.put(b"")


def wait_for(predicate: Callable[[], bool], timeout: float = 2) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline
        time.sleep(0.005)


def test_device_target_is_explicit_and_has_no_fallback() -> None:
    command = pipewire_capture_command("pw-record", target="input-node", stream=True)
    assert "--target=input-node" in command
    assert "--latency=20ms" in command
    assert any("node.dont-fallback = true" in arg for arg in command)


def test_utterance_partials_endpoint_and_silence() -> None:
    pipeline = Utterances(Decoder(), EnergyVad(), 160)
    frames = [SILENCE] * 20 + [SPEECH] * 8 + [SILENCE] * 28
    observed = [
        result
        for i, pcm in enumerate(frames)
        if (result := pipeline.feed(pcm, i * FRAME_MS / 1000))
    ]
    assert [event.kind for event in observed] == ["started", "partial", "final"]
    assert observed[-1].endpoint_at - observed[-1].speech_end_at == pytest.approx(0.16)
    assert route_final(observed[1], None) is None
    task = route_final(observed[-1], None)
    assert task is not None and task.kind == "task" and task.value == "open calculator"


def test_final_refinement_has_its_own_text_and_clears_its_pcm() -> None:
    class Final:
        def transcribe(self, pcm: bytes, *, timeout_s: float | None = None) -> Transcript:
            assert timeout_s == 2
            return (
                Transcript(text="task status") if pcm == SPEECH * 3 else Transcript(error="empty")
            )

    decoder = RefinedDecoder(Decoder(), Final())
    decoder.reset()
    for _ in range(2):
        assert decoder.accept(SPEECH) == ""
    assert decoder.accept(SPEECH) == "start task open calculator"
    assert decoder.finish()() == "task status"
    decoder.reset()
    assert decoder.finish()() == ""


def test_blocked_refinement_keeps_draining_audio_and_cannot_cross_mute() -> None:
    entered, release, finished = threading.Event(), threading.Event(), threading.Event()

    class Final:
        def transcribe(self, pcm: bytes, *, timeout_s: float | None = None) -> Transcript:
            entered.set()
            assert release.wait(3)
            finished.set()
            return Transcript(text="task status")

    source = Source()
    listener = StreamingListener(
        lambda: source, Utterances(RefinedDecoder(Decoder(), Final()), EnergyVad(), 100)
    )
    try:
        listener.enable()
        assert listener.service() == "opening"
        for frame in [SPEECH] * 8 + [SILENCE] * 5:
            source.data.put(frame)
        assert entered.wait(1)
        for frame in [SPEECH] * 8 + [SILENCE] * 5:
            source.data.put(frame)
        wait_for(lambda: listener.refinements_dropped == 1)
        assert listener.overruns == 0
        assert listener.service() == "listening"
        listener.mute()
        release.set()
        assert finished.wait(1)
        assert listener.drain()[1] == []
    finally:
        release.set()
        listener.close()


@pytest.mark.parametrize(
    ("text", "wake", "kind"),
    [
        ("I started a task yesterday", None, "conversation"),
        ("start task Open Firefox.", None, "task"),
        ("task status?", None, "status"),
        ("Hey SkyNet, what is currently visible?", "hey skynet", "visible"),
        ("cancel task", None, "cancel"),
        ("emergency stop!", None, "stop"),
        ("cancel the task about a stop sign", None, "clarify"),
        ("Can you send this?", None, "clarify"),
        ("cancel task", "hey skynet", "conversation"),
        ("hey skynetly cancel task", "hey skynet", "conversation"),
        ("Hey SkyNet, emergency stop.", "hey skynet", "stop"),
        ("Hey SkyNet", "hey skynet", "clarify"),
        ("\x1b[7mstart task", None, None),
    ],
)
def test_only_exact_final_commands_route(text: str, wake: str | None, kind: str | None) -> None:
    assert route_final(Speech("partial", text), wake) is None
    intent = route_final(Speech("final", text), wake)
    assert (intent.kind if intent else None) == kind


def test_mute_invalidates_work_and_disconnect_reopens_target() -> None:
    class BlockingDecoder(Decoder):
        def accept(self, pcm: bytes) -> str:
            decoding.set()
            assert release.wait(2)
            return super().accept(pcm)

    decoding, release = threading.Event(), threading.Event()
    first, second, third = Source(), Source(), Source()
    sources = iter([first, second, third])
    listener = StreamingListener(
        lambda: next(sources), Utterances(BlockingDecoder(), EnergyVad(), 100), queue_frames=3
    )
    try:
        assert listener.service() == "muted"
        listener.enable()
        assert listener.service() == "opening"
        first.data.put(SPEECH[:301])
        first.data.put(SPEECH[301:])
        first.data.put(SPEECH)
        assert decoding.wait(1)
        for _ in range(20):
            first.data.put(SPEECH)
        wait_for(lambda: listener.overruns > 0)
        assert listener.peak_frames == 3
        listener.mute()
        assert first.closed.is_set()
        assert listener.service() == "muted"
        release.set()
        assert listener.drain()[1] == []
        listener.enable()
        assert listener.service() == "opening"
        second.data.put(b"")
        assert second.closed.wait(1)
        assert listener.service() == "recovering"
        third.data.put(SILENCE)
        wait_for(lambda: listener.service() == "listening")
        assert not third.closed.is_set()
        assert listener.drain()[1] == []
    finally:
        release.set()
        listener.close()
    assert third.closed.is_set()


@pytest.mark.parametrize("hands_free", [False, True])
def test_terminal_reviews_exact_task_and_mute_discards_review(
    capsys: Any, hands_free: bool
) -> None:
    class Listener:
        enabled = False
        error = None
        epoch = 0
        events: Queue[Speech] = Queue()

        def service(self) -> str:
            return "listening" if self.enabled else "muted"

        def enable(self) -> None:
            self.enabled = True

        def mute(self) -> None:
            self.enabled = False
            self.epoch += 1

        def drain(self) -> tuple[int, list[Speech]]:
            return self.epoch, [] if self.events.empty() else [self.events.get_nowait()]

    fd, write_fd = os.pipe()
    listener = Listener()
    calls: Queue[tuple[str, dict[str, Any]]] = Queue()
    task_id = "e" * 32

    def request(op: str, payload: dict[str, Any]) -> dict[str, Any]:
        calls.put((op, payload))
        if op == "agent.tasks":
            return {
                "ok": True,
                "result": {
                    "tasks": [{"task_id": task_id, "state": "running"}],
                    "counts": {"active": 1, "queued": 0},
                },
            }
        if op == "agent.plan":
            return {
                "ok": True,
                "result": {"task_id": task_id, "state": "running", "plan_revision": 4},
            }
        if op == "agent.modify":
            return {"ok": True, "result": {"task_id": task_id, "plan_revision": 5}}
        return {"ok": True, "result": {"task_id": task_id, "state": "cancelling"}}

    def run() -> None:
        terminal_session(
            listener,
            request,
            lambda: pytest.fail("unexpected stop"),
            "hey skynet" if hands_free else None,
            input_fd=fd,
            hands_free=hands_free,
        )

    def say(text: str, kind: Literal["partial", "final"] = "final") -> None:
        listener.events.put(Speech(kind, f"hey skynet {text}" if hands_free else text))

    def confirm(number: int) -> None:
        if hands_free:
            say("confirm request")
        else:
            os.write(write_fd, f"confirm {number}\n".encode())

    def wait_message(message: str) -> None:
        seen = ""

        def found() -> bool:
            nonlocal seen
            seen += capsys.readouterr().err
            return message in seen

        wait_for(found)

    worker = threading.Thread(target=run)
    worker.start()
    try:
        say("start task open calculator", "partial")
        wait_message("Partial (tentative task)")
        assert calls.empty()
        say("emergency stop", "partial")
        wait_message("Partial (tentative stop)")
        assert calls.empty()
        say("click the calculator button" if hands_free else "start task open calculator")
        wait_message("confirm 1")
        assert calls.empty()
        os.write(write_fd, b"mute\n")
        wait_message("Microphone muted")
        confirm(1)
        time.sleep(0.05)
        assert calls.empty()
        os.write(write_fd, b"unmute\n")
        wait_message("Microphone listening")
        say("cancel task")
        assert calls.get(timeout=1)[0] == "agent.tasks"
        wait_message(f"Cancel task {task_id}. Type confirm 2")
        assert calls.empty()
        if hands_free:
            listener.events.put(Speech("final", "confirm request"))
            time.sleep(0.05)
            assert calls.empty()
        confirm(2)
        assert calls.get(timeout=1) == (
            "agent.cancel",
            {"task_id": task_id, "reason": "user_voice_confirmed"},
        )
        wait_message("cancelling")
        say("restrict the results to official documentation")
        assert calls.get(timeout=1) == ("agent.plan", {})
        wait_message("confirm 3")
        assert calls.empty()
        confirm(3)
        assert calls.get(timeout=1) == (
            "agent.modify",
            {
                "task_id": task_id,
                "expected_revision": 4,
                "operation": "add_requirement",
                "value": "restrict the results to official documentation",
            },
        )
        wait_message("revision 5 accepted")
        say(
            "click the calculator button"
            if hands_free
            else "start task click the calculator button"
        )
        wait_message("confirm 4")
        assert calls.empty()
        confirm(4)
        assert calls.get(timeout=1) == (
            "agent.submit",
            {"instruction": "click the calculator button", "wait_for_confirmation": True},
        )
    finally:
        with contextlib.suppress(OSError):
            os.write(write_fd, b"quit\n")
        worker.join(timeout=2)
        os.close(fd)
        os.close(write_fd)
    assert not worker.is_alive()


def test_voice_emergency_stop_executes_without_confirmation(capsys: Any) -> None:
    class Listener:
        enabled = True
        error = None
        epoch = 0
        events: Queue[Speech] = Queue()

        def service(self) -> str:
            return "listening"

        def enable(self) -> None:
            self.enabled = True

        def mute(self) -> None:
            self.enabled = False
            self.epoch += 1

        def drain(self) -> tuple[int, list[Speech]]:
            return self.epoch, [] if self.events.empty() else [self.events.get_nowait()]

    listener = Listener()
    fd, write_fd = os.pipe()
    stopped = threading.Event()

    def stop_now() -> int:
        stopped.set()
        return 0

    def run() -> None:
        terminal_session(
            listener,
            lambda _op, _payload: {"ok": True, "result": {}},
            stop_now,
            None,
            input_fd=fd,
        )

    worker = threading.Thread(target=run)
    worker.start()
    try:
        listener.events.put(Speech("final", "emergency stop"))
        assert stopped.wait(timeout=2), "emergency stop must fire immediately without confirm"
        wait_for(lambda: "Voice stop request completed." in capsys.readouterr().err)
    finally:
        with contextlib.suppress(OSError):
            os.write(write_fd, b"quit\n")
        worker.join(timeout=2)
        os.close(fd)
        os.close(write_fd)
