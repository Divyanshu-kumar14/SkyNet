"""Task 14 push-to-talk tests: consent, latency, cancellation, validation, privacy."""

from __future__ import annotations

import socket
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any

import pytest
from helpers import (
    FakeAudioSource,
    FakeClock,
    FakeTranscriber,
    wait_for,
)

from skynet_agent.voice.asr import Transcript
from skynet_agent.voice.capture import ConsentRequiredError, VoiceStateError
from skynet_agent.voice.controller import PushToTalkController, PushToTalkResult

FIXTURES = Path(__file__).resolve().parents[3] / "tests" / "fixtures" / "audio"


def _pcm_chunk() -> bytes:
    return (FIXTURES / "tone_440hz_100ms_16khz_mono.pcm").read_bytes()[:1280]


def _wait_source_ready(source: FakeAudioSource, chunk_count: int) -> None:
    # Reader is blocked on the next read only after all chunks were appended.
    wait_for(lambda: source.read_calls >= chunk_count + 1)


def test_ptt_no_consent_means_no_microphone_and_no_indicator() -> None:
    source = FakeAudioSource([_pcm_chunk()])
    indicators: list[bool] = []
    controller = PushToTalkController(
        transcriber=FakeTranscriber("open compose"),
        source=source,
        indicator=indicators.append,
    )
    assert controller.consent is False
    with pytest.raises(ConsentRequiredError):
        controller.start()
    assert source.open_calls == 0
    assert source.read_calls == 0
    assert indicators == []
    assert controller.indicator_visible is False
    assert controller.microphone_open is False
    assert controller.stop() is None
    # Explicit grant is required; then consent revocation closes capture.
    controller.grant_consent()
    generation = controller.start()
    assert generation == 1
    _wait_source_ready(source, 1)
    assert controller.microphone_open is True
    controller.revoke_consent()
    assert controller.consent is False
    assert controller.microphone_open is False
    assert controller.indicator_visible is False
    assert indicators == [True, False]
    assert source.close_calls >= 1


def test_ptt_stop_under_100ms_and_ptt_to_action_latency_measured() -> None:
    clock = FakeClock()
    source = FakeAudioSource(
        [_pcm_chunk(), _pcm_chunk()],
        block_after=True,
        close_advance_s=0.012,
        clock=clock,
    )
    transcriber = FakeTranscriber(
        "open compose",
        clock=clock,
        advance_s=0.030,
    )
    actions: list[str] = []
    indicators: list[bool] = []

    def executor(text: str) -> str:
        actions.append(text)
        return "executed"

    controller = PushToTalkController(
        transcriber=transcriber,
        source=source,
        action_executor=executor,
        indicator=indicators.append,
        consent=True,
        monotonic=clock,
    )
    generation = controller.start()
    assert generation == 1
    assert controller.state == "listening"
    assert controller.listening is True
    assert indicators == [True]
    assert controller.indicator_visible is True
    _wait_source_ready(source, 2)
    result = controller.stop()
    assert isinstance(result, PushToTalkResult)
    assert result.generation == generation
    assert result.cancelled is False
    assert result.action_executed is True
    assert result.action_result == "executed"
    assert actions == ["open compose"]
    assert result.captured_bytes == 2560
    assert result.captured_ms == pytest.approx(80.0)
    assert result.capture_stop_ms is not None
    assert result.capture_stop_ms == pytest.approx(12.0, abs=0.001)
    assert result.capture_stop_ms < 100.0
    assert result.transcribe_ms == pytest.approx(30.0, abs=0.001)
    assert result.release_to_action_ms is not None
    assert result.release_to_action_ms == pytest.approx(42.0, abs=0.001)
    assert result.release_to_action_ms < 800.0
    assert controller.metrics.capture_stop_ms == pytest.approx(12.0, abs=0.001)
    assert controller.metrics.ptt_to_action_ms == pytest.approx(42.0, abs=0.001)
    assert controller.metrics.transcribe_ms == pytest.approx(30.0, abs=0.001)
    assert controller.last_result is result
    assert controller.indicator_visible is False
    assert controller.microphone_open is False
    assert indicators == [True, False]
    assert transcriber.pcm_lengths == [2560]
    assert transcriber.timeouts == [15.0]


def test_cancel_during_inference_prevents_next_action_and_stale_generation() -> None:
    started = threading.Event()
    release = threading.Event()
    actions: list[str] = []
    sources: list[FakeAudioSource] = []

    def make_source() -> FakeAudioSource:
        source = FakeAudioSource([_pcm_chunk()], block_after=True)
        sources.append(source)
        return source

    transcriber = FakeTranscriber(
        "open compose",
        started_event=started,
        release_event=release,
    )

    def executor(text: str) -> str:
        actions.append(text)
        return f"done:{text}"

    controller = PushToTalkController(
        transcriber=transcriber,
        source_factory=make_source,
        action_executor=executor,
        consent=True,
    )
    first_generation = controller.start()
    _wait_source_ready(sources[0], 1)
    results: list[PushToTalkResult | None] = []
    stop_thread = threading.Thread(
        target=lambda: results.append(controller.stop()),
        daemon=True,
    )
    stop_thread.start()
    assert started.wait(timeout=2.0)
    controller.cancel()
    stop_thread.join(timeout=2.0)
    assert not stop_thread.is_alive()
    assert len(results) == 1
    cancelled_result = results[0]
    assert cancelled_result is not None
    assert cancelled_result.generation == first_generation
    assert cancelled_result.cancelled is True
    assert cancelled_result.action_executed is False
    assert cancelled_result.reason == "cancelled_during_inference"
    assert actions == []
    assert transcriber.cancel_calls >= 1
    assert controller.generation > first_generation
    assert controller.listening is False
    # Let the abandoned inference finish; its generation must stay invalid.
    release.set()
    time.sleep(0.05)
    assert actions == []
    # A new utterance gets a fresh generation and can execute normally.
    new_generation = controller.start()
    assert new_generation > first_generation
    _wait_source_ready(sources[1], 1)
    second_result = controller.stop()
    assert second_result is not None
    assert second_result.generation == new_generation
    assert second_result.action_executed is True
    assert actions == ["open compose"]


@pytest.mark.parametrize(
    ("result", "result_override"),
    [
        (Transcript(error="malformed_transcript: control"), None),
        (Transcript(text=""), None),
        (Transcript(text="open\x00compose"), None),
        (Transcript(text="open\u202ecompose"), None),
        (Transcript(text="x" * 5000), None),
        ("ignored", "not-a-transcript"),
    ],
)
def test_malformed_transcript_never_executes_action(
    result: Transcript | str,
    result_override: Any,
) -> None:
    source = FakeAudioSource([_pcm_chunk()], block_after=True)
    actions: list[str] = []
    transcriber = FakeTranscriber(result, result_override=result_override)
    controller = PushToTalkController(
        transcriber=transcriber,
        source=source,
        action_executor=actions.append,
        consent=True,
    )
    controller.start()
    _wait_source_ready(source, 1)
    outcome = controller.stop()
    assert outcome is not None
    assert outcome.action_executed is False
    assert actions == []
    assert outcome.reason is not None


def test_policy_denial_blocks_action_and_empty_audio_skips_model() -> None:
    source = FakeAudioSource([_pcm_chunk()], block_after=True)
    actions: list[str] = []
    transcriber = FakeTranscriber("delete everything")
    controller = PushToTalkController(
        transcriber=transcriber,
        source=source,
        action_executor=actions.append,
        policy=lambda transcript: False,
        consent=True,
    )
    controller.start()
    _wait_source_ready(source, 1)
    outcome = controller.stop()
    assert outcome is not None
    assert outcome.action_executed is False
    assert outcome.reason == "policy_denied"
    assert actions == []

    empty_source = FakeAudioSource([], block_after=True)
    transcriber2 = FakeTranscriber("open compose")
    controller2 = PushToTalkController(
        transcriber=transcriber2,
        source=empty_source,
        action_executor=actions.append,
        consent=True,
    )
    controller2.start()
    wait_for(lambda: empty_source.read_calls >= 1)
    empty_outcome = controller2.stop()
    assert empty_outcome is not None
    assert empty_outcome.action_executed is False
    assert empty_outcome.transcript.error == "empty_audio"
    assert transcriber2.calls == 0
    assert actions == []


def test_ptt_no_audio_files_or_network_and_no_audio_retained(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    privacy_root = tmp_path / "privacy"
    for name in ("tmp", "home", "runtime"):
        (privacy_root / name).mkdir(parents=True)
    monkeypatch.setenv("TMPDIR", str(privacy_root / "tmp"))
    monkeypatch.setenv("HOME", str(privacy_root / "home"))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(privacy_root / "runtime"))

    def deny_network(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("network access is not allowed in local voice mode")

    monkeypatch.setattr(socket, "create_connection", deny_network)
    monkeypatch.setattr(urllib.request, "urlopen", deny_network)
    source = FakeAudioSource([_pcm_chunk()], block_after=True)
    actions: list[str] = []
    controller = PushToTalkController(
        transcriber=FakeTranscriber("open compose"),
        source=source,
        action_executor=actions.append,
        consent=True,
    )
    before = {path for path in privacy_root.rglob("*") if path.is_file()}
    controller.start()
    _wait_source_ready(source, 1)
    outcome = controller.stop()
    after = {path for path in privacy_root.rglob("*") if path.is_file()}
    assert outcome is not None and outcome.action_executed is True
    assert actions == ["open compose"]
    assert after == before == set()
    assert not hasattr(outcome, "pcm")
    assert not hasattr(outcome, "audio")


@pytest.mark.parametrize("cancel", [False, True])
def test_ptt_silence_and_timed_out_inference_never_dispatch(cancel: bool) -> None:
    release = threading.Event()
    source = FakeAudioSource([_pcm_chunk() if cancel else bytes(1280)], block_after=True)
    transcriber = FakeTranscriber("open compose", release_event=release)
    actions: list[str] = []
    controller = PushToTalkController(
        transcriber=transcriber, source=source, action_executor=actions.append, consent=True
    )
    controller.start()
    _wait_source_ready(source, 1)
    try:
        result = controller.stop(timeout_s=0.05)
        assert result is not None
        assert result.reason == (
            "transcription_deadline_exceeded" if cancel else "no_speech_detected"
        )
        assert not controller.microphone_open
        assert transcriber.calls == int(cancel)
        if cancel:
            with pytest.raises(VoiceStateError, match="still finishing"):
                controller.start()
    finally:
        release.set()
    if cancel:
        wait_for(
            lambda: (
                not any(
                    thread.name == "skynet-voice-ptt-inference" for thread in threading.enumerate()
                )
            )
        )
    assert actions == []


def test_ptt_release_during_open_cancels_the_capture() -> None:
    opening = threading.Event()
    finish_open = threading.Event()

    class SlowSource(FakeAudioSource):
        def open(self) -> None:
            opening.set()
            assert finish_open.wait(2)
            super().open()

    source = SlowSource([_pcm_chunk()], block_after=True)
    controller = PushToTalkController(source=source, consent=True)
    errors: list[str] = []

    def press() -> None:
        try:
            controller.start()
        except VoiceStateError as exc:
            errors.append(str(exc))

    worker = threading.Thread(target=press)
    worker.start()
    try:
        assert opening.wait(2)
        assert controller.stop() is None
        with pytest.raises(VoiceStateError, match="already active"):
            controller.start()
    finally:
        finish_open.set()
        worker.join(2)
    assert errors and "cancelled" in errors[0]
    assert not controller.microphone_open
    assert not controller.indicator_visible
    assert source.read_calls == 0
