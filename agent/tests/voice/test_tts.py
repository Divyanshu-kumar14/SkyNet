"""Task 14 optional TTS tests: disabled contract, licensing note, uplink muting."""

from __future__ import annotations

import pytest
from helpers import (
    FakeAudioSource,
    FakeSpeechOutput,
    FakeTranscriber,
    silence_frame,
    speech_frame,
)

from skynet_agent.voice.capture import UplinkMutedError
from skynet_agent.voice.controller import (
    ListeningController,
    ListeningState,
    PushToTalkController,
)
from skynet_agent.voice.tts import (
    TTS_LICENSING_NOTE,
    DisabledSpeechOutput,
    NullSpeechOutput,
    SpeechOutput,
    SpeechOutputError,
    uplink_muted,
)


def test_disabled_tts_is_honest_no_backend_and_records_licensing_limit() -> None:
    output = DisabledSpeechOutput()
    assert isinstance(output, SpeechOutput)
    assert isinstance(output, NullSpeechOutput)
    assert output.active is False
    assert output.speak("hello") is False
    assert output.last_reason == "tts_disabled_no_licensed_backend"
    output.cancel()
    assert output.cancelled_count == 1
    assert output.active is False
    note = TTS_LICENSING_NOTE.lower()
    assert "piper" in note
    assert "gpl" in note
    assert "voice" in note and "license" in note
    assert "muted" in note
    assert "not" in note  # explicitly a limitation, not a full-duplex claim
    with pytest.raises(SpeechOutputError):
        output.speak("bad", timeout_s=0)  # type: ignore[arg-type]
    with pytest.raises(SpeechOutputError):
        output.speak(123)  # type: ignore[arg-type]


def test_uplink_muted_tracks_active_speech_and_fails_closed() -> None:
    assert uplink_muted(None) is False
    assert uplink_muted(DisabledSpeechOutput()) is False
    fake = FakeSpeechOutput()
    assert uplink_muted(fake) is False
    fake.speak("hello")
    assert uplink_muted(fake) is True
    fake.finish()
    assert uplink_muted(fake) is False

    class BrokenSpeech:
        @property
        def active(self) -> bool:
            raise RuntimeError("sensor failure")

        def speak(self, text: str, *, timeout_s: float | None = None) -> bool:
            return False

        def cancel(self) -> None:
            pass

    assert uplink_muted(BrokenSpeech()) is True


def test_ptt_refuses_to_open_mic_while_tts_active() -> None:
    source = FakeAudioSource([speech_frame()])
    indicators: list[bool] = []
    tts = FakeSpeechOutput()
    tts.speak("agent speaking")
    controller = PushToTalkController(
        transcriber=FakeTranscriber("open compose"),
        source=source,
        speech_output=tts,
        consent=True,
        indicator=indicators.append,
    )
    assert controller.uplink_muted is True
    with pytest.raises(UplinkMutedError):
        controller.start()
    assert source.open_calls == 0
    assert indicators == []
    assert controller.microphone_open is False
    tts.finish()
    controller.start()
    assert source.open_calls == 1
    assert indicators == [True]
    controller.cancel()
    assert indicator_visible_false(controller)
    assert controller.microphone_open is False


def test_ptt_discards_the_entire_recording_when_playback_overlaps() -> None:
    import threading

    reading = threading.Event()
    playback_chunk = threading.Event()
    playback_observed = threading.Event()
    tts = FakeSpeechOutput()

    class OverlapSource(FakeAudioSource):
        def read(self, max_bytes: int) -> bytes:
            if self.read_calls == 1:
                reading.set()
                assert playback_chunk.wait(2)
            return super().read(max_bytes)

    class ObservedOutput(FakeSpeechOutput):
        @property
        def active(self) -> bool:
            active = tts.active
            if active:
                playback_observed.set()
            return active

    source = OverlapSource([speech_frame(), speech_frame()])
    transcriber = FakeTranscriber("open compose")
    controller = PushToTalkController(
        transcriber=transcriber, source=source, speech_output=ObservedOutput(), consent=True
    )
    controller.start()
    try:
        assert reading.wait(2)
        tts.speak("SkyNet speaking")
        playback_chunk.set()
        assert playback_observed.wait(2)
        # Joining capture on release observes the already detected overlap.
        tts.finish()
        result = controller.stop()
        assert result is not None and result.reason == "tts_active_uplink_muted"
        assert not controller.microphone_open
        assert transcriber.calls == 0
    finally:
        playback_chunk.set()
        controller.close()


def indicator_visible_false(controller: PushToTalkController) -> bool:
    return controller.indicator_visible is False


def test_listening_suppresses_tts_audio_and_cannot_self_trigger() -> None:
    tts = FakeSpeechOutput()
    transcriber = FakeTranscriber("hey skynet open compose")
    executed: list[str] = []
    indicators: list[bool] = []
    controller = ListeningController(
        vad=lambda pcm: any(pcm),
        transcriber=transcriber,
        speech_output=tts,
        action_executor=executed.append,
        indicator=indicators.append,
        consent=True,
    )
    controller.start()
    assert indicators == [True]
    tts.speak("hey skynet open compose")
    assert controller.uplink_muted is True
    first = controller.feed(speech_frame(), timestamp=1.0)
    assert first.suppressed == "tts_active_uplink_muted"
    second = controller.feed(silence_frame(), timestamp=1.5)
    assert second.suppressed == "tts_active_uplink_muted"
    assert transcriber.calls == 0
    assert executed == []
    assert controller.commands_executed == 0
    assert controller.wake_detections == 0
    # TTS feedback also cannot trigger barge-in cancellation while acting.
    controller.begin_action_batch([lambda: executed.append("queued")])
    response = controller.feed(speech_frame(), timestamp=1.6)
    assert response.suppressed == "tts_active_uplink_muted"
    assert controller.barge_in_count == 0
    assert controller.pending_action_count == 1
    assert controller.state is ListeningState.ACTING
    # After TTS ends, real user speech still works (no permanent feedback loop).
    tts.finish()
    controller.finish_action_batch()
    assert controller.feed(speech_frame(), timestamp=2.0).state == "collecting"
    result = controller.feed(silence_frame(), timestamp=2.3)
    assert result.executed is True
    assert result.command == "open compose"
    assert executed == ["open compose"]
    controller.stop()
    assert indicators == [True, False]
