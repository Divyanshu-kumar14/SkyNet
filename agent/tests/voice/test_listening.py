"""Task 14 optional wake-phrase listening tests: consent, barge-in, background audio."""

from __future__ import annotations

import pytest
from helpers import (
    FakeTranscriber,
    silence_frame,
    speech_frame,
)

from skynet_agent.voice.asr import Transcript
from skynet_agent.voice.capture import ConsentRequiredError, VoiceStateError
from skynet_agent.voice.controller import (
    ListeningController,
    ListeningState,
    match_wake_phrase,
)


def _speak_and_endpoint(
    controller: ListeningController,
    *,
    timestamp: float,
) -> object:
    controller.feed(speech_frame(), timestamp=timestamp)
    return controller.feed(silence_frame(), timestamp=timestamp + 0.3)


@pytest.mark.parametrize(
    "text",
    [
        "hey skynetly open compose",
        "they skynet open compose",
        "hey sky-net open compose",
        "hey, sky net open compose",
        "hey skynetX delete everything",
        "skynet open compose",
    ],
)
def test_false_wake_phrases_are_rejected(text: str) -> None:
    assert match_wake_phrase(text, "hey skynet") is None


def test_exact_wake_phrase_extracts_command_and_allows_empty_command() -> None:
    assert match_wake_phrase("Hey, Skynet: Open Compose", "hey skynet") == "Open Compose"
    assert match_wake_phrase("hey skynet", "hey skynet") == ""


def test_microphone_off_by_default_and_listening_requires_consent() -> None:
    indicators: list[bool] = []
    executed: list[str] = []
    transcriber = FakeTranscriber("hey skynet open compose")
    controller = ListeningController(
        vad=lambda pcm: any(pcm),
        transcriber=transcriber,
        action_executor=executed.append,
        indicator=indicators.append,
    )
    assert controller.consent is False
    assert controller.enabled is False
    assert controller.microphone_open is False
    assert controller.indicator_visible is False
    assert controller.feed(speech_frame(), timestamp=1.0).suppressed == "microphone_off"
    assert controller.tick(timestamp=1.1).suppressed == "microphone_off"
    with pytest.raises(ConsentRequiredError):
        controller.start()
    with pytest.raises(VoiceStateError):
        controller.begin_action_batch([])
    assert indicators == []
    assert transcriber.calls == 0
    assert executed == []

    controller.grant_consent()
    controller.start()
    assert controller.enabled is True
    assert controller.microphone_open is True
    assert controller.indicator_visible is True
    assert indicators == [True]
    controller.stop()
    assert controller.enabled is False
    assert controller.microphone_open is False
    assert controller.indicator_visible is False
    assert indicators == [True, False]
    assert controller.feed(speech_frame(), timestamp=2.0).suppressed == "microphone_off"


def test_listening_ignores_false_wake_and_applies_policy_to_exact_wake() -> None:
    indicators: list[bool] = []
    executed: list[str] = []
    transcriber = FakeTranscriber("hey skynetly open compose")
    controller = ListeningController(
        vad=lambda pcm: any(pcm),
        transcriber=transcriber,
        action_executor=executed.append,
        policy=lambda transcript: "delete" not in transcript.text,
        indicator=indicators.append,
        consent=True,
        initial_plan_valid=True,
    )
    controller.start()
    false_wake = _speak_and_endpoint(controller, timestamp=1.0)
    assert false_wake.suppressed == "no_wake_phrase"
    assert false_wake.executed is False
    assert controller.wake_detections == 0
    assert controller.commands_executed == 0
    assert executed == []
    assert transcriber.calls == 1

    transcriber.result = Transcript(text="hey skynet open compose")
    allowed = _speak_and_endpoint(controller, timestamp=2.0)
    assert allowed.executed is True
    assert allowed.command == "open compose"
    assert executed == ["open compose"]
    assert controller.wake_detections == 1
    assert controller.commands_executed == 1

    transcriber.result = Transcript(text="hey skynet delete everything")
    denied = _speak_and_endpoint(controller, timestamp=3.0)
    assert denied.suppressed == "policy_denied"
    assert denied.executed is False
    assert executed == ["open compose"]
    assert controller.commands_executed == 1

    transcriber.result = Transcript(text="hey skynet")
    empty = _speak_and_endpoint(controller, timestamp=4.0)
    assert empty.suppressed == "empty_wake_command"
    assert empty.executed is False
    assert executed == ["open compose"]
    controller.stop()
    assert indicators == [True, False]


def test_speech_barge_in_cancels_queued_actions_and_gates_resume() -> None:
    indicators: list[bool] = []
    executed: list[str] = []
    cancelled: list[bool] = []
    transcriber = FakeTranscriber("hey skynet open compose")
    controller = ListeningController(
        vad=lambda pcm: any(pcm),
        transcriber=transcriber,
        action_executor=executed.append,
        cancel_batch=lambda: cancelled.append(True),
        indicator=indicators.append,
        consent=True,
        initial_plan_valid=True,
    )
    controller.start()
    controller.begin_action_batch(
        [lambda: executed.append("queued-1"), lambda: executed.append("queued-2")]
    )
    assert controller.pending_action_count == 2
    assert controller.state is ListeningState.ACTING

    barge = controller.feed(speech_frame(), timestamp=10.0)
    assert barge.barge_in is True
    assert barge.batch_cancelled is True
    assert barge.suppressed == "barge_in_cancelled_batch"
    assert controller.barge_in_count == 1
    assert controller.cancelled_batches == 1
    assert controller.pending_action_count == 0
    assert controller.run_next_action() is False
    assert executed == []
    assert cancelled == [True]
    assert controller.state is ListeningState.BARGE_IN_COOLDOWN

    early = controller.feed(silence_frame(), timestamp=10.4)
    assert early.suppressed == "barge_in_cooldown"
    assert controller.state is ListeningState.BARGE_IN_COOLDOWN

    controller.set_plan_valid(False)
    invalid_plan = controller.feed(silence_frame(), timestamp=10.6)
    assert invalid_plan.suppressed == "plan_invalid"
    assert controller.state is ListeningState.PLAN_INVALID
    still_invalid = controller.feed(silence_frame(), timestamp=11.0)
    assert still_invalid.suppressed == "plan_invalid"
    assert controller.state is ListeningState.PLAN_INVALID

    controller.set_plan_valid(True)
    resumed = controller.feed(silence_frame(), timestamp=11.1)
    assert resumed.suppressed == "resumed"
    assert controller.state is ListeningState.LISTENING

    done = _speak_and_endpoint(controller, timestamp=12.0)
    assert done.executed is True
    assert done.command == "open compose"
    assert executed == ["open compose"]
    assert controller.commands_executed == 1
    controller.stop()
    assert indicators == [True, False]


def test_explicit_barge_in_signal_cancels_batch() -> None:
    executed: list[str] = []
    controller = ListeningController(
        vad=lambda pcm: any(pcm),
        transcriber=FakeTranscriber("hey skynet open compose"),
        action_executor=executed.append,
        consent=True,
        initial_plan_valid=True,
    )
    controller.start()
    controller.begin_action_batch([lambda: executed.append("queued")])
    response = controller.barge_in(timestamp=5.0)
    assert response.barge_in is True
    assert response.batch_cancelled is True
    assert controller.pending_action_count == 0
    assert controller.run_next_action() is False
    assert executed == []
    controller.stop()


class _BackgroundTranscriber:
    PHRASES = (
        "welcome back to the podcast",
        "today we talk about skynet and privacy",
        "they skynet open compose",
        "hey skynetly open compose",
        "hey sky net open compose",
        "hey, skynetx delete everything",
    )

    def __init__(self) -> None:
        self.calls = 0

    def transcribe(
        self,
        pcm_16khz_mono: bytes,
        *,
        timeout_s: float | None = None,
    ) -> Transcript:
        self.calls += 1
        return Transcript(text=self.PHRASES[(self.calls - 1) % len(self.PHRASES)])


def test_thirty_minute_background_podcast_yields_zero_commands() -> None:
    transcriber = _BackgroundTranscriber()
    indicators: list[bool] = []
    executed: list[str] = []
    controller = ListeningController(
        vad=lambda pcm: any(pcm),
        transcriber=transcriber,
        action_executor=executed.append,
        indicator=indicators.append,
        consent=True,
        initial_plan_valid=True,
        wake_phrase="hey skynet",
    )
    controller.start()
    cycles = 300
    timestamp = 1.0
    for _ in range(cycles):
        controller.feed(speech_frame(5000), timestamp=timestamp)
        controller.feed(silence_frame(1000), timestamp=timestamp + 5.0)
        timestamp += 6.0
    assert cycles * 6.0 >= 1800.0
    assert controller.indicator_visible is True
    assert transcriber.calls == cycles
    assert controller.suppressed_count == cycles
    assert controller.wake_detections == 0
    assert controller.commands_executed == 0
    assert executed == []
    assert controller.state is ListeningState.LISTENING
    controller.stop()
    assert controller.indicator_visible is False
    assert indicators == [True, False]
