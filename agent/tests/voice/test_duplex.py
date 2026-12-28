from __future__ import annotations

import shutil
import sys
import threading
import time
from collections.abc import Callable
from contextlib import ExitStack
from typing import IO
from unittest.mock import Mock

from pytest import MonkeyPatch, mark

from skynet_agent.voice import capture, desktop, duplex, streaming
from skynet_agent.voice.desktop import play_reply
from skynet_agent.voice.duplex import Duplex


def test_barge_in_drops_queued_audio_and_new_turn_fences_late_text(
    monkeypatch: MonkeyPatch,
) -> None:
    monkeypatch.setattr(Duplex, "_play", lambda self: None)
    first = threading.Event()
    done = threading.Event()
    second = threading.Event()
    shown: list[str] = []

    def respond(text: str, emit: Callable[[str], None], cancel: threading.Event) -> None:
        if text == "first":
            emit("This is the first sentence. ")
            first.set()
            assert cancel.wait(2)
            emit("Start task open terminal. ")
            done.set()
        else:
            emit("The answer is two. ")
            second.set()

    duplex = Duplex("unused", "en-us", respond)
    try:
        duplex.answer("first", shown.append)
        assert first.wait(2)
        with duplex._ready:
            assert len(duplex._queue) == 1
        duplex.voice_activity(True)
        with duplex._ready:
            assert not duplex._queue
            assert not next(iter(duplex._jobs.values())).is_set()
        duplex.answer("second", shown.append)
        assert done.wait(2) and second.wait(2)
        assert shown == ["This is the first sentence.", "The answer is two."]
        with duplex._ready:
            assert duplex.user_speaking
            assert [text for _, text in duplex._queue] == ["The answer is two."]
        duplex.voice_activity(False)
    finally:
        duplex.close()


def test_desktop_spoken_reply_is_bounded_and_cancelled_by_barge_in(
    monkeypatch: MonkeyPatch,
) -> None:
    monkeypatch.setattr(Duplex, "_play", lambda self: None)
    duplex = Duplex("unused", "en-us", Mock(side_effect=AssertionError("unexpected model call")))
    try:
        end = time.monotonic()
        assert not play_reply(duplex, {"sequence": 1, "text": "A" * 513}, 1, end)
        assert not play_reply(duplex, {"sequence": 2, "text": "Hello"}, 1, end)
        assert play_reply(duplex, {"sequence": 1, "text": "Hello"}, 1, end)
        with duplex._ready:
            assert duplex._ready.wait_for(lambda: bool(duplex._queue), timeout=2)
            player = Mock()
            duplex._processes = (player,)
        duplex.voice_activity(True)
        player.kill.assert_called_once()
        assert not duplex._queue
        duplex.voice_activity(False)
        assert play_reply(duplex, {"sequence": 1, "text": "Stale"}, 1, end)
        assert not duplex._queue
        next_player = Mock()
        duplex._processes = (next_player,)
        duplex.silence(cancel_response=True)
        next_player.kill.assert_called_once()
        duplex._processes = ()
    finally:
        duplex.close()


@mark.parametrize("tts", [False, True])
def test_desktop_uses_private_echo_route_only_when_opted_in(
    monkeypatch: MonkeyPatch, tts: bool
) -> None:
    pactl = Mock(side_effect=["default-speaker", "42", ""])
    monkeypatch.setattr(duplex.subprocess, "check_output", pactl)
    monkeypatch.setattr(desktop.shutil, "which", lambda name: f"/fake/{name}")
    monkeypatch.setattr(desktop, "desktop_decoder", lambda: (Mock(), None))
    monkeypatch.setattr(desktop, "desktop_vad", Mock(side_effect=[Mock(), Mock()]))
    monkeypatch.setattr(desktop.select, "select", lambda *_: ([None], [], []))
    playback, listener, source = Mock(), Mock(), Mock()
    listener.return_value.overruns = listener.return_value.refinements_dropped = 0
    monkeypatch.setattr(desktop, "Duplex", playback)
    monkeypatch.setattr(streaming, "StreamingListener", listener)
    monkeypatch.setattr(capture, "PipeWireAudioSource", source)
    with ExitStack() as cleanup:
        assert desktop._run("test-mic", tts, cleanup, Mock()) == 0
        listener.call_args.args[0]()
    command = source.call_args.kwargs["command"]
    if tts:
        mic = next(arg for arg in command if arg.startswith("--target="))
        name = mic.removeprefix("--target=").removesuffix("_mic")
        assert name.startswith("skynet_aec_")
        assert playback.call_args.args[0] == f"{name}_speaker"
        assert "source_master=test-mic" in pactl.call_args_list[1].args[0]
        assert pactl.call_args.args[0] == ["pactl", "unload-module", "42"]
        playback.return_value.silence.assert_called_once_with(cancel_response=True)
        playback.return_value.close.assert_called_once()
    else:
        assert "--target=test-mic" in command
        pactl.assert_not_called()
        playback.assert_not_called()
    listener.return_value.close.assert_called_once()


@mark.skipif(shutil.which("espeak-ng") is None, reason="eSpeak NG is optional")
def test_single_digit_answer_produces_audible_pcm(monkeypatch: MonkeyPatch) -> None:
    synthesized = threading.Event()
    pcm = bytearray()

    def transfer(first: bytes, source: IO[bytes], sink: IO[bytes]) -> None:
        pcm.extend(first + source.read())
        sink.close()
        synthesized.set()

    duplex = Duplex("unused", "en-us", lambda text, emit, cancel: emit("4"))
    try:
        monkeypatch.setattr(duplex, "_transfer", transfer)
        monkeypatch.setattr(
            duplex, "_player", [sys.executable, "-c", "import sys; sys.stdin.buffer.read()"]
        )
        duplex.answer("What is two plus two?", lambda _: None)
        assert synthesized.wait(2)
        assert len(pcm) > 3200 and any(pcm)
    finally:
        duplex.close()
