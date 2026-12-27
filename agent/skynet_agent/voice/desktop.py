"""Leased microphone transcription and wake-qualified emergency stop."""

from __future__ import annotations

import json
import math
import os
import select
import shutil
import sys
import time
from typing import Any

from skynet_agent.voice.controller import EnergyVad
from skynet_agent.voice.listen import route_final
from skynet_agent.voice.streaming import Decoder, Speech


def desktop_decoder() -> tuple[Decoder, str | None]:
    from skynet_agent.voice.asr import Transcriber, default_voice_models_dir
    from skynet_agent.voice.streaming import (
        MAX_UTTERANCE_SECONDS,
        MODEL_ID,
        RefinedDecoder,
        ZipformerDecoder,
    )

    decoder = ZipformerDecoder(default_voice_models_dir() / MODEL_ID)
    if os.environ.get("SKYNET_DESKTOP_VOICE_REFINE") == "0":
        return decoder, "Whisper disabled"
    try:
        final = Transcriber(
            max_audio_seconds=MAX_UTTERANCE_SECONDS, single_pass=True, speech_filter=True
        )
        final.prepare()
    except ImportError, OSError, RuntimeError, ValueError:
        return decoder, "Whisper unavailable"
    return RefinedDecoder(decoder, final), None


def desktop_vad() -> EnergyVad:
    override = os.environ.get("SKYNET_DESKTOP_VOICE_VAD_RMS", "").strip()
    if not override:
        return EnergyVad()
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
    if event.kind == "final" and not any(char.isalnum() for char in event.text):
        return None
    stop = stop_requested(event)
    return {
        "kind": event.kind,
        "transcript": event.text,
        "emergency_stop": stop,
        "auto_send": refined and event.kind == "final" and not stop,
    }


def run(device: str | None) -> int:
    def emit(**event: Any) -> None:
        print(json.dumps(event), flush=True)

    try:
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
        listening = "Listening" if warning is None else f"Listening · {warning}, manual send only"
        listener = StreamingListener(
            lambda: PipeWireAudioSource(command=command, read_timeout_s=2),
            Utterances(decoder, vad, 400),
        )
        previous, unavailable_since = None, time.monotonic()
        try:
            if select.select([sys.stdin], [], [], 0)[0]:
                return 0
            listener.enable()
            while not select.select([sys.stdin], [], [], 0.025)[0]:
                state = listener.service()
                if listener.error:
                    raise RuntimeError(listener.error)
                if state != previous:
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
                    _, events = listener.drain()
                    for event in events:
                        if (frame := desktop_event(event, refined=warning is None)) is not None:
                            emit(**frame)
                elif time.monotonic() - unavailable_since >= 8:
                    raise RuntimeError(
                        "Microphone unavailable. Check the device and its permissions"
                    )
        finally:
            listener.close()
    except BrokenPipeError:
        return 0
    except (ImportError, OSError, RuntimeError, ValueError) as exc:
        emit(error=str(exc))
        return 1
    return 0
