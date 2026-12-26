"""Task 14 capture tests: consent, bounded PCM, indicator, latency, PipeWire adapter."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import pytest
from helpers import FakeAudioSource, FakeClock, frame, silence_frame, wait_for

from skynet_agent.voice.capture import (
    BoundedPcmBuffer,
    CaptureSession,
    CaptureUnavailableError,
    ConsentRequiredError,
    PipeWireAudioSource,
    default_pipewire_command,
    pipewire_capture_command,
)


def test_bounded_buffer_keeps_recent_audio_and_bounds_memory() -> None:
    buffer = BoundedPcmBuffer(max_bytes=8)
    buffer.append(b"abcdef")
    buffer.append(b"ghijkl")
    assert buffer.byte_count == 8
    assert buffer.dropped_bytes == 4
    assert buffer.snapshot() == b"efghijkl"
    assert buffer.duration_ms == 8 * 1000.0 / (16_000 * 2)
    assert buffer.drain() == b"efghijkl"
    assert buffer.byte_count == 0
    with pytest.raises(ValueError):
        BoundedPcmBuffer(max_bytes=0)
    with pytest.raises(TypeError):
        buffer.append("not-bytes")  # type: ignore[arg-type]


def test_no_consent_never_opens_source_or_indicator() -> None:
    source = FakeAudioSource([silence_frame()])
    indicator_events: list[bool] = []
    session = CaptureSession(
        source,
        consent=False,
        indicator=indicator_events.append,
    )
    with pytest.raises(ConsentRequiredError):
        session.start()
    assert source.open_calls == 0
    assert source.read_calls == 0
    assert source.close_calls == 0
    assert indicator_events == []
    assert not session.active
    assert not session.indicator_visible
    assert session.stop() == b""
    assert indicator_events == []


def test_capture_bounds_buffer_indicator_and_measures_stop_latency() -> None:
    clock = FakeClock()
    # 0.01 s at 16 kHz * 2 bytes = 320 byte bound.
    source = FakeAudioSource(
        [frame(20, value=100) for _ in range(4)],
        block_after=True,
        close_advance_s=0.012,
        clock=clock,
    )
    indicator_events: list[bool] = []
    session = CaptureSession(
        source,
        consent=True,
        indicator=indicator_events.append,
        max_buffer_seconds=0.01,
        monotonic=clock,
        join_timeout_s=0.2,
    )
    session.start()
    assert session.active
    assert session.indicator_visible
    assert indicator_events == [True]
    wait_for(lambda: source.all_read.is_set() and session.buffered_bytes > 0)
    started = time.monotonic()
    pcm = session.stop()
    real_elapsed_ms = (time.monotonic() - started) * 1000.0
    assert not session.active
    assert not session.indicator_visible
    assert indicator_events == [True, False]
    assert len(pcm) == 320
    assert session.buffer.dropped_bytes > 0
    assert session.buffer.byte_count == 0
    assert session.last_stop_ms is not None
    assert session.last_stop_ms == pytest.approx(12.0, abs=0.001)
    assert session.last_stop_ms < 100.0
    assert real_elapsed_ms < 100.0
    assert source.close_calls == 1


def test_cancel_discards_audio_and_closes_source() -> None:
    source = FakeAudioSource([frame(20, value=100)], block_after=True)
    indicator_events: list[bool] = []
    session = CaptureSession(source, consent=True, indicator=indicator_events.append)
    session.start()
    wait_for(lambda: session.buffered_bytes > 0)
    session.cancel()
    assert not session.active
    assert session.buffered_bytes == 0
    assert session.stop() == b""
    assert source.close_calls >= 1
    assert indicator_events[-1] is False


def test_streaming_mode_calls_callback_without_retaining_buffer() -> None:
    chunks = [frame(20, value=100), frame(20, value=200)]
    source = FakeAudioSource(chunks, block_after=True)
    received: list[bytes] = []
    session = CaptureSession(source, consent=True, on_chunk=received.append)
    session.start()
    wait_for(lambda: len(received) == 2)
    assert session.buffered_bytes == 0
    session.cancel()
    assert b"".join(received) == b"".join(chunks)
    assert source.close_calls >= 1


def test_pipewire_commands_stream_pcm_to_stdout_without_files() -> None:
    pw = pipewire_capture_command("pw-record")
    assert pw[:2] == ["pw-record", "--rate"]
    assert pw[-1] == "-"
    assert "--raw" in pw
    assert not any(part.endswith((".wav", ".pcm", ".raw", ".ogg", ".flac")) for part in pw)
    assert all("--format" in part or not part.startswith("--file") for part in pw)
    parec = pipewire_capture_command("/usr/bin/parec")
    assert "--raw" in parec
    assert "--format=s16le" in parec
    assert "--rate=16000" in parec
    assert "--channels=1" in parec
    assert "." not in "".join(p for p in parec if p.endswith(".pcm"))
    with pytest.raises(CaptureUnavailableError):
        pipewire_capture_command("arecord")


def test_default_pipewire_command_uses_available_adapter(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_which(name: str) -> str | None:
        return "/usr/bin/pw-record" if name == "pw-record" else None

    monkeypatch.setattr("skynet_agent.voice.capture.shutil.which", fake_which)
    command = default_pipewire_command()
    assert command[0] == "/usr/bin/pw-record"
    assert command[-1] == "-"


class _FakeStdout:
    def __init__(self, data: bytes) -> None:
        self._data = bytearray(data)
        self.closed = False

    def read(self, max_bytes: int) -> bytes:
        if not self._data:
            return b""
        chunk = bytes(self._data[:max_bytes])
        del self._data[:max_bytes]
        return chunk

    def close(self) -> None:
        self.closed = True


class _FakeProcess:
    def __init__(self, args: list[str], stdout: _FakeStdout) -> None:
        self.args = args
        self.stdout = stdout
        self.terminated = False
        self.killed = False
        self.returncode: int | None = None

    def poll(self) -> int | None:
        return self.returncode

    def terminate(self) -> None:
        self.terminated = True
        self.returncode = 0

    def wait(self, timeout: float | None = None) -> int:
        return self.returncode if self.returncode is not None else 0

    def kill(self) -> None:
        self.killed = True
        self.returncode = -9


def test_pipewire_source_uses_injected_process_and_streams_bounded_reads() -> None:
    fixture = Path(__file__).resolve().parents[3] / "tests" / "fixtures" / "audio"
    pcm = (fixture / "silence_100ms_16khz_mono.pcm").read_bytes()
    stdout = _FakeStdout(pcm)
    process = _FakeProcess([], stdout)
    seen_commands: list[list[str]] = []

    def factory(args: list[str]) -> Any:
        seen_commands.append(args)
        process.args = args
        return process

    command = ["pw-record", "--rate", "16000", "--channels", "1", "--format", "s16", "--raw", "-"]
    source = PipeWireAudioSource(command=command, popen_factory=factory)
    source.open()
    assert source.active
    chunks: list[bytes] = []
    for _ in range(len(pcm) // 640):
        chunks.append(source.read(640))
    with pytest.raises(CaptureUnavailableError, match="microphone stream ended"):
        source.read(640)
    source.close()
    assert not source.active
    assert seen_commands == [command]
    assert b"".join(chunks) == pcm
    assert stdout.closed is True
    assert process.terminated is True
    assert all(len(chunk) <= 640 for chunk in chunks)
