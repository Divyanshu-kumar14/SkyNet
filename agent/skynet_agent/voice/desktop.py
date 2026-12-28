"""Leased microphone transcription and wake-qualified emergency stop."""

from __future__ import annotations

import importlib
import json
import math
import os
import select
import shutil
import subprocess
import sys
import time
from contextlib import ExitStack
from typing import Any

import numpy as np

from skynet_agent.voice.controller import EnergyVad, VoiceActivityDetector
from skynet_agent.voice.duplex import Duplex, echo_route
from skynet_agent.voice.listen import route_final
from skynet_agent.voice.streaming import Decoder, Speech

SMALL_MODEL_ID = "faster-whisper-small.en"


def _trace(kind: str, **fields: Any) -> None:
    if "SKYNET_DESKTOP_TRACE" in os.environ:
        print(
            "skynet-voice " + json.dumps({"event": kind, "at": time.time(), **fields}),
            file=sys.stderr,
            flush=True,
        )


def desktop_decoder() -> tuple[Decoder, str | None]:
    from skynet_agent.voice.asr import Transcriber, default_voice_models_dir
    from skynet_agent.voice.streaming import (
        MAX_UTTERANCE_SECONDS,
        MODEL_ID,
        RefinedDecoder,
        ZipformerDecoder,
    )

    models_dir = default_voice_models_dir()
    decoder = ZipformerDecoder(models_dir / MODEL_ID)
    if os.environ.get("SKYNET_DESKTOP_VOICE_REFINE") == "0":
        return decoder, "Whisper disabled"

    small_model = models_dir / SMALL_MODEL_ID
    model_ids = (SMALL_MODEL_ID, None) if (small_model / "model.bin").is_file() else (None,)
    for model_id in model_ids:
        try:
            final = Transcriber(
                model_id=model_id,
                models_dir=small_model if model_id else models_dir,
                max_audio_seconds=MAX_UTTERANCE_SECONDS,
                single_pass=True,
                speech_filter=True,
                beam_size=3,
            )
            final.prepare()
        except (ImportError, OSError, RuntimeError, ValueError) as exc:
            _trace("model_fallback", model=model_id or "default", reason=type(exc).__name__)
            continue
        _trace("model_selected", model=model_id or "default")
        return RefinedDecoder(decoder, final, timeout_s=3.0), None
    return decoder, "Whisper unavailable"


class SileroVad:
    """Use the bundled Whisper VAD with independent state for the desktop stream."""

    _WINDOW = 512
    _CONTEXT = 64

    def __init__(self, *, trace_levels: bool = True) -> None:
        vad = importlib.import_module("faster_whisper.vad")
        self._session = vad.get_vad_model().session
        self._pcm = bytearray()
        self._input = np.zeros((1, self._CONTEXT + self._WINDOW), dtype=np.float32)
        self._trace_levels = trace_levels and "SKYNET_DESKTOP_TRACE" in os.environ
        self._level_samples = self._clipped = 0
        self._level_energy = self._peak = 0.0
        self.reset()

    def reset(self) -> None:
        self._pcm.clear()
        self._input.fill(0)
        self._hidden = np.zeros((1, 1, 128), dtype=np.float32)
        self._cell = np.zeros_like(self._hidden)
        self._speech = False

    def is_speech(self, pcm_16khz_mono: bytes) -> bool:
        self._pcm.extend(pcm_16khz_mono)
        window_bytes = self._WINDOW * 2
        while len(self._pcm) >= window_bytes:
            samples = np.frombuffer(self._pcm[:window_bytes], dtype="<i2")
            del self._pcm[:window_bytes]
            self._input[0, self._CONTEXT :] = samples / 32768.0
            if self._trace_levels:
                normalized = self._input[0, self._CONTEXT :]
                magnitude = np.abs(normalized)
                self._level_samples += len(samples)
                self._level_energy += float(np.dot(normalized, normalized))
                self._peak = max(self._peak, float(magnitude.max()))
                self._clipped += int(np.count_nonzero(magnitude >= 32767 / 32768))
                if self._level_samples >= 80_000:
                    _trace(
                        "input_levels",
                        rms=round(math.sqrt(self._level_energy / self._level_samples) * 32768),
                        peak=round(self._peak * 32768),
                        clipped_percent=round(100 * self._clipped / self._level_samples, 2),
                    )
                    self._level_samples = self._clipped = 0
                    self._level_energy = self._peak = 0.0
            probability, self._hidden, self._cell = self._session.run(
                None, {"input": self._input, "h": self._hidden, "c": self._cell}
            )
            self._input[0, : self._CONTEXT] = self._input[0, -self._CONTEXT :]
            self._speech = float(probability.item()) >= (0.35 if self._speech else 0.5)
        return self._speech


def desktop_vad(*, trace_levels: bool = True) -> VoiceActivityDetector:
    override = os.environ.get("SKYNET_DESKTOP_VOICE_VAD_RMS", "").strip()
    if not override:
        return SileroVad(trace_levels=trace_levels)
    try:
        threshold = float(override)
    except ValueError:
        threshold = math.nan
    if not math.isfinite(threshold) or not 0 < threshold <= 32768:
        raise ValueError("SKYNET_DESKTOP_VOICE_VAD_RMS must be greater than 0 and at most 32768")
    return EnergyVad(rms_threshold=threshold)


def stop_requested(event: Speech) -> bool:
    if event.kind != "final":
        return False
    return any(
        intent is not None and intent.kind == "stop"
        for intent in (route_final(event, wake) for wake in ("skynet", "sky net"))
    )


def desktop_event(event: Speech, *, refined: bool) -> dict[str, str | bool] | None:
    if event.kind == "rejected":
        status = {
            "transcription_deadline_exceeded": "Speech recognition timed out. Try again.",
            "model_unavailable": "Whisper unavailable. Check the local speech model.",
            "transcription_failed": "Speech recognition failed. Try again.",
            "recognizer_busy": "Speech recognizer busy. Try again.",
            "utterance_limit": "Question too long. Try a shorter question.",
        }.get(event.text, "Speech was unclear. Try again.")
        return {"mic": f"Listening · {status}", "auto_send": False}
    if event.kind == "final" and not any(char.isalnum() for char in event.text):
        return None
    stop = stop_requested(event)
    return {
        "kind": event.kind,
        "transcript": event.text,
        "emergency_stop": stop,
        "auto_send": refined and event.kind == "final" and not stop,
        **({"mic": "Listening"} if refined and event.kind in {"started", "final"} else {}),
    }


def play_reply(duplex: Duplex, command: Any, sequence: int, speech_end_at: float) -> bool:
    if not isinstance(command, dict) or command.get("sequence") != sequence or not speech_end_at:
        return False
    text = command.get("text")
    if not isinstance(text, str) or not 0 < len(text) <= 512:
        return False
    duplex.answer(text, lambda _: None, verbatim=True, speech_end_at=speech_end_at)
    return True


def run(device: str | None, *, tts: bool = False) -> int:
    def emit(**event: Any) -> None:
        print(json.dumps(event), flush=True)

    try:
        with ExitStack() as cleanup:
            return _run(device, tts, cleanup, emit)
    except BrokenPipeError:
        return 0
    except (ImportError, OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        emit(error=str(exc))
        return 1


def _run(device: str | None, tts: bool, cleanup: ExitStack, emit: Any) -> int:
    from skynet_agent.voice.capture import PipeWireAudioSource, pipewire_capture_command
    from skynet_agent.voice.streaming import StreamingListener, Utterances

    executable = shutil.which("pw-record")
    if not executable:
        raise RuntimeError("PipeWire pw-record is unavailable")
    if device == "0" or (device and (len(device) > 256 or device.startswith("-"))):
        raise ValueError("Enter a PipeWire input node name or ID")
    emit(mic="Loading local speech model")
    command = pipewire_capture_command(executable, target=device or None, stream=True)
    vad = desktop_vad()
    decoder, warning = desktop_decoder()
    duplex = None
    if tts:
        if warning is not None:
            raise RuntimeError("Spoken replies require Whisper refinement")
        if any(shutil.which(binary) is None for binary in ("pactl", "pacat", "espeak-ng")):
            raise RuntimeError("Spoken replies require pactl, pacat and espeak-ng")
        source, sink = cleanup.enter_context(echo_route(device, None))
        command = pipewire_capture_command(executable, target=source, stream=True)
        duplex = Duplex(sink, "en-us", lambda *_: None)
        cleanup.callback(duplex.close)
    _trace("model_ready", refined=warning is None)
    listening = "Listening" if warning is None else f"Listening · {warning}, manual send only"
    listener = StreamingListener(
        lambda: PipeWireAudioSource(command=command, read_timeout_s=2),
        Utterances(decoder, vad, 640),
        queue_refinement=True,
        on_voice=duplex.voice_activity if duplex else None,
        activity_vad=desktop_vad(trace_levels=False) if duplex else None,
    )
    overruns = 0
    sequence = 0
    speech_end_at = 0.0
    controls = bytearray()
    previous, unavailable_since = None, time.monotonic()
    try:
        if select.select([sys.stdin], [], [], 0)[0]:
            return 0
        listener.enable()
        while True:
            if select.select([sys.stdin], [], [], 0.025)[0]:
                data = os.read(sys.stdin.fileno(), 4096)
                if not data or duplex is None:
                    break
                controls.extend(data)
                while b"\n" in controls:
                    raw, _, remaining = controls.partition(b"\n")
                    controls = bytearray(remaining)
                    if len(raw) > 4096:
                        raise ValueError("Spoken reply command too large")
                    if play_reply(duplex, json.loads(raw), sequence, speech_end_at):
                        speech_end_at = 0.0
                if len(controls) > 4096:
                    raise ValueError("Spoken reply command too large")
            state = listener.service()
            if listener.error:
                raise RuntimeError(listener.error)
            if state != previous:
                if duplex and state != "listening":
                    duplex.silence(cancel_response=True)
                    speech_end_at = 0.0
                _trace("capture_state", state=state)
                emit(
                    mic={
                        "opening": "Opening microphone",
                        "listening": listening,
                        "recovering": "Microphone disconnected. Reconnecting",
                    }.get(state, state)
                )
                previous = state
            if state == "listening":
                unavailable_since = time.monotonic()
                if listener.overruns != overruns:
                    overruns = listener.overruns
                    if duplex:
                        duplex.silence(cancel_response=True)
                        speech_end_at = 0.0
                    _trace("audio_overrun", count=overruns)
                    emit(mic="Listening · Audio interrupted. Try again.", auto_send=False)
                _, events = listener.drain()
                for event in events:
                    if event.kind in {"started", "final", "rejected"}:
                        _trace(
                            event.kind,
                            endpoint_ms=round((event.endpoint_at - event.speech_end_at) * 1000),
                            recognition_ms=round((time.monotonic() - event.endpoint_at) * 1000)
                            if event.endpoint_at
                            else None,
                            reason=event.text if event.kind == "rejected" else None,
                        )
                    if (frame := desktop_event(event, refined=warning is None)) is not None:
                        if event.kind == "final" and not frame["emergency_stop"]:
                            if duplex and duplex.matches_playback(event.text, event.speech_end_at):
                                continue
                            sequence += 1
                            speech_end_at = event.speech_end_at
                        emit(**frame)
            elif time.monotonic() - unavailable_since >= 8:
                raise RuntimeError("Microphone unavailable. Check the device and its permissions")
    finally:
        if duplex:
            duplex.silence(cancel_response=True)
        listener.close()
        _trace("closed", overruns=listener.overruns, dropped=listener.refinements_dropped)
    return 0
