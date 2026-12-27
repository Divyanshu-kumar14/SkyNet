"""Task 14 ASR tests: pinned lock, artifact verification, CPU int8, deadline, validation."""

from __future__ import annotations

import hashlib
import json
import socket
import urllib.request
from pathlib import Path
from typing import Any

import pytest
from helpers import FakeClock, FakeSegment, FakeWhisperFactory, FakeWhisperModel

from skynet_agent.voice.asr import (
    MAX_TRANSCRIPT_CHARS,
    Transcriber,
    Transcript,
    TranscriptValidationError,
    VoiceModelError,
    load_voice_model_spec,
    resolve_voice_model_dir,
    validate_transcript_text,
    verify_voice_model_dir,
)

ROOT = Path(__file__).resolve().parents[3]
FIXTURES = ROOT / "tests" / "fixtures" / "audio"
VOICE_LOCK = ROOT / "config" / "voice.lock"


def _lock_json(
    *,
    revision: str = "a" * 40,
    license_name: str = "MIT",
    runtime: str = "ctranslate2-cpu-int8",
    files: dict[str, dict[str, Any]] | None = None,
    model_id: str = "fixture-model",
) -> dict[str, Any]:
    return {
        "version": 1,
        "default_model": model_id,
        "models": {
            model_id: {
                "repo": "local/fixture-model",
                "revision": revision,
                "license": license_name,
                "runtime": runtime,
                "files": files
                if files is not None
                else {
                    "model.bin": {"sha256": "b" * 64, "size": 3},
                },
            }
        },
    }


def _make_model_dir(tmp_path: Path, *, model_id: str = "fixture-model") -> tuple[Path, Path]:
    base = tmp_path / "models" / "voice"
    model_dir = base / model_id
    model_dir.mkdir(parents=True)
    model_bytes = b"abc"
    config_bytes = b"{}"
    (model_dir / "model.bin").write_bytes(model_bytes)
    (model_dir / "config.json").write_bytes(config_bytes)
    files = {
        "model.bin": {
            "sha256": hashlib.sha256(model_bytes).hexdigest(),
            "size": len(model_bytes),
        },
        "config.json": {
            "sha256": hashlib.sha256(config_bytes).hexdigest(),
            "size": len(config_bytes),
        },
    }
    lock_path = tmp_path / "voice.lock"
    lock_path.write_text(
        json.dumps(_lock_json(files=files, model_id=model_id)),
        encoding="utf-8",
    )
    return lock_path, base


def test_real_voice_lock_is_pinned_and_immutable() -> None:
    spec = load_voice_model_spec(VOICE_LOCK)
    assert spec.model_id == "faster-whisper-base.en"
    assert spec.repo == "Systran/faster-whisper-base.en"
    assert len(spec.revision) == 40
    assert spec.license == "MIT"
    assert spec.runtime == "ctranslate2-cpu-int8"
    assert set(spec.files) >= {"model.bin", "config.json", "tokenizer.json", "vocabulary.txt"}
    for artifact in spec.files.values():
        assert len(artifact.sha256) == 64
        assert artifact.size > 0


def test_lock_rejects_mutable_revision_bad_hash_and_path_traversal(tmp_path: Path) -> None:
    bad_cases = [
        _lock_json(revision="main"),
        _lock_json(files={"model.bin": {"sha256": "not-a-sha", "size": 3}}),
        _lock_json(files={"../escape": {"sha256": "a" * 64, "size": 3}}),
        _lock_json(license_name=""),
    ]
    for index, payload in enumerate(bad_cases):
        path = tmp_path / f"bad-{index}.lock"
        path.write_text(json.dumps(payload), encoding="utf-8")
        with pytest.raises(VoiceModelError):
            load_voice_model_spec(path)


def test_model_path_uses_locked_model_name_and_verifies_hashes(tmp_path: Path) -> None:
    lock_path, base = _make_model_dir(tmp_path)
    spec = load_voice_model_spec(lock_path)
    model_dir = resolve_voice_model_dir(spec, base)
    assert model_dir == base / spec.model_id
    assert verify_voice_model_dir(spec, model_dir)

    factory = FakeWhisperFactory(
        model=FakeWhisperModel(segments=[FakeSegment("open compose", -0.25)])
    )
    transcriber = Transcriber(
        lock_path=lock_path,
        models_dir=base,
        model_factory=factory,
        verify_models=True,
    )
    pcm = (FIXTURES / "silence_100ms_16khz_mono.pcm").read_bytes()
    result = transcriber.transcribe(pcm)
    assert isinstance(result, Transcript)
    assert result.ok
    assert result.text == "open compose"
    assert result.model_id == "fixture-model"
    assert result.language == "en"
    assert result.avg_logprob == pytest.approx(-0.25)
    assert len(factory.calls) == 1
    args, kwargs = factory.calls[0]
    assert args == (str(base / "fixture-model"),)
    assert kwargs == {"device": "cpu", "compute_type": "int8"}

    model = factory.model
    assert len(model.calls) == 1
    call = model.calls[0]
    assert call["shape"] == (1600,)
    assert call["dtype"] == "float32"
    assert call["kwargs"] == {"language": "en", "beam_size": 1, "vad_filter": False}


@pytest.mark.parametrize(
    "segments,usable",
    [([], False), ([FakeSegment("hello", -1.2)], False), ([FakeSegment("hello", -0.5)], True)],
)
def test_speech_filter_rejects_no_speech_and_low_confidence(
    tmp_path: Path, segments: list[FakeSegment], usable: bool
) -> None:
    lock_path, base = _make_model_dir(tmp_path)
    model = FakeWhisperModel(segments=segments)
    transcriber = Transcriber(
        lock_path=lock_path,
        models_dir=base,
        model_factory=FakeWhisperFactory(model=model),
        speech_filter=True,
    )
    pcm = (FIXTURES / "tone_440hz_100ms_16khz_mono.pcm").read_bytes()
    result = transcriber.transcribe(pcm)
    assert model.calls[0]["kwargs"]["vad_filter"] is True
    assert result.ok is usable


def test_default_voice_lock_resolves_model_named_directory(tmp_path: Path) -> None:
    base = tmp_path / "models" / "voice"
    named = base / "faster-whisper-base.en"
    named.mkdir(parents=True)
    (named / "model.bin").write_bytes(b"placeholder")
    factory = FakeWhisperFactory()
    transcriber = Transcriber(
        models_dir=base,
        model_factory=factory,
        verify_models=False,
    )
    result = transcriber.transcribe((FIXTURES / "tone_440hz_100ms_16khz_mono.pcm").read_bytes())
    assert result.ok
    assert factory.calls[0][0] == (str(named),)
    assert factory.calls[0][1] == {"device": "cpu", "compute_type": "int8"}


def test_verify_rejects_tamper_symlink_and_missing_artifact(tmp_path: Path) -> None:
    lock_path, base = _make_model_dir(tmp_path)
    spec = load_voice_model_spec(lock_path)
    model_dir = resolve_voice_model_dir(spec, base)
    (model_dir / "model.bin").write_bytes(b"xyz")
    with pytest.raises(VoiceModelError, match="size mismatch|sha256 mismatch"):
        verify_voice_model_dir(spec, model_dir)

    lock_path2, base2 = _make_model_dir(tmp_path / "second")
    spec2 = load_voice_model_spec(lock_path2)
    model_dir2 = resolve_voice_model_dir(spec2, base2)
    target = tmp_path / "elsewhere"
    target.mkdir()
    for file in model_dir2.iterdir():
        (target / file.name).write_bytes(file.read_bytes())
    (model_dir2 / "model.bin").unlink()
    (model_dir2 / "model.bin").symlink_to(target / "model.bin")
    with pytest.raises(VoiceModelError, match="symlink"):
        verify_voice_model_dir(spec2, model_dir2)

    lock_path3, base3 = _make_model_dir(tmp_path / "third")
    spec3 = load_voice_model_spec(lock_path3)
    (base3 / spec3.model_id / "config.json").unlink()
    with pytest.raises(VoiceModelError, match="missing"):
        verify_voice_model_dir(spec3, resolve_voice_model_dir(spec3, base3))

    symlink_dir = tmp_path / "link-dir"
    symlink_dir.symlink_to(base3 / spec3.model_id, target_is_directory=True)
    with pytest.raises(VoiceModelError, match="symlink"):
        verify_voice_model_dir(spec3, symlink_dir)


def test_transcriber_consumes_generator_with_deadline_and_closes_it(tmp_path: Path) -> None:
    lock_path, base = _make_model_dir(tmp_path / "deadline")
    clock = FakeClock()
    closed: list[bool] = []
    model = FakeWhisperModel(
        segments=[FakeSegment("first"), FakeSegment("second")],
        clock=clock,
        advance_per_segment_s=1.0,
        generator_closed=closed,
    )
    factory = FakeWhisperFactory(model=model)
    transcriber = Transcriber(
        lock_path=lock_path,
        models_dir=base,
        model_factory=factory,
        verify_models=False,
        clock=clock,
    )
    result = transcriber.transcribe(
        (FIXTURES / "silence_100ms_16khz_mono.pcm").read_bytes(),
        timeout_s=0.5,
    )
    assert not result.ok
    assert result.error is not None and "deadline" in result.error
    assert closed == [True]


def test_malformed_transcripts_and_result_shapes_are_not_usable(tmp_path: Path) -> None:
    lock_path, base = _make_model_dir(tmp_path / "malformed")
    cases: list[Any] = [
        [FakeSegment(text=None)],
        [FakeSegment(text=123)],
        [FakeSegment(text="")],
        [FakeSegment(text="open\x00browser")],
        [FakeSegment(text="open\u202ebrowser")],
        [FakeSegment(text="a" * (MAX_TRANSCRIPT_CHARS + 1))],
    ]
    pcm = (FIXTURES / "silence_100ms_16khz_mono.pcm").read_bytes()
    for segments in cases:
        factory = FakeWhisperFactory(model=FakeWhisperModel(segments=segments))
        transcriber = Transcriber(
            lock_path=lock_path,
            models_dir=base,
            model_factory=factory,
            verify_models=False,
        )
        result = transcriber.transcribe(pcm)
        assert not result.ok, f"malformed transcript accepted: {segments!r}"

    bad_shapes: list[Any] = [
        "not-a-tuple",
        (iter([FakeSegment("open")]), None, "extra"),
        None,
        ([FakeSegment("open")], None),
    ]
    for shape in bad_shapes:
        # A generator-only result is not a (segments, info) tuple.
        model = FakeWhisperModel()
        model.result_override = shape
        factory = FakeWhisperFactory(model=model)
        transcriber = Transcriber(
            lock_path=lock_path,
            models_dir=base,
            model_factory=factory,
            verify_models=False,
        )
        result = transcriber.transcribe(pcm)
        assert not result.ok


def test_generator_exception_returns_error_not_raise(tmp_path: Path) -> None:
    lock_path, base = _make_model_dir(tmp_path / "raises")

    class RaisingSegments:
        def __iter__(self) -> Any:
            raise RuntimeError("boom")

    class RaisingModel:
        def transcribe(self, audio: Any, **kwargs: Any) -> Any:
            return RaisingSegments(), None

    transcriber = Transcriber(
        lock_path=lock_path,
        models_dir=base,
        model_factory=lambda *args, **kwargs: RaisingModel(),
        verify_models=False,
    )
    result = transcriber.transcribe((FIXTURES / "silence_100ms_16khz_mono.pcm").read_bytes())
    assert not result.ok
    assert result.error is not None and "transcription_failed" in result.error


def test_input_and_timeout_validation_never_call_model(tmp_path: Path) -> None:
    lock_path, base = _make_model_dir(tmp_path / "inputs")
    factory = FakeWhisperFactory()
    transcriber = Transcriber(
        lock_path=lock_path,
        models_dir=base,
        model_factory=factory,
        verify_models=False,
        max_audio_seconds=0.01,
    )
    invalid_inputs: list[Any] = [b"", b"\x00", b"\x00\x00" * 400, "not-bytes"]
    for pcm in invalid_inputs:
        result = transcriber.transcribe(pcm)
        assert not result.ok
    for timeout in (0, -1, float("nan"), True):
        result = transcriber.transcribe(b"\x00\x00", timeout_s=timeout)
        assert not result.ok
    assert factory.calls == []


def test_model_unavailable_returns_error_and_tamper_fails_closed(tmp_path: Path) -> None:
    lock_path, base = _make_model_dir(tmp_path / "unavailable")
    factory = FakeWhisperFactory(error=RuntimeError("missing runtime"))
    transcriber = Transcriber(
        lock_path=lock_path,
        models_dir=base,
        model_factory=factory,
        verify_models=True,
    )
    result = transcriber.transcribe((FIXTURES / "silence_100ms_16khz_mono.pcm").read_bytes())
    assert not result.ok
    assert result.error is not None and "model_unavailable" in result.error

    lock_path2, base2 = _make_model_dir(tmp_path / "tamper")
    spec = load_voice_model_spec(lock_path2)
    (base2 / spec.model_id / "model.bin").write_bytes(b"bad")
    factory2 = FakeWhisperFactory()
    transcriber2 = Transcriber(
        lock_path=lock_path2,
        models_dir=base2,
        model_factory=factory2,
        verify_models=True,
    )
    result2 = transcriber2.transcribe((FIXTURES / "silence_100ms_16khz_mono.pcm").read_bytes())
    assert not result2.ok
    assert result2.error is not None and "model_unavailable" in result2.error
    assert factory2.calls == []


def test_transcript_validation_rejects_control_and_accepts_normalized_text() -> None:
    assert validate_transcript_text("  open\n\tcompose  ") == "open compose"
    for bad in ("", "  ", "a\x00b", "a\x1bb", "a\u202eb", "a\ufeffb", 123, None):
        with pytest.raises((TranscriptValidationError, TypeError)):
            validate_transcript_text(bad)


def test_transcribe_no_network_or_file_writes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lock_path, base = _make_model_dir(tmp_path)
    fixture_pcm = (FIXTURES / "tone_440hz_100ms_16khz_mono.pcm").read_bytes()
    factory = FakeWhisperFactory(model=FakeWhisperModel(segments=[FakeSegment("hello")]))
    transcriber = Transcriber(
        lock_path=lock_path,
        models_dir=base,
        model_factory=factory,
        verify_models=False,
    )

    def deny_network(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("network access is not allowed for local ASR")

    monkeypatch.setattr(socket, "create_connection", deny_network)
    monkeypatch.setattr(urllib.request, "urlopen", deny_network)
    monkeypatch.setenv("TMPDIR", str(tmp_path / "tmp"))
    (tmp_path / "tmp").mkdir()
    before = {path.relative_to(tmp_path) for path in tmp_path.rglob("*")}
    result = transcriber.transcribe(fixture_pcm)
    after = {path.relative_to(tmp_path) for path in tmp_path.rglob("*")}
    assert result.ok and result.text == "hello"
    assert after == before
