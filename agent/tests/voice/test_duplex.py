from __future__ import annotations

import shutil
import sys
import threading
from collections.abc import Callable
from typing import IO

from pytest import MonkeyPatch, mark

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
