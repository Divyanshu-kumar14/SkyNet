"""Leased microphone transcription and wake-qualified emergency stop."""

from __future__ import annotations

import json
import os
import select
import shutil
import sys
import time
from typing import Any

from skynet_agent.voice.listen import route_final
from skynet_agent.voice.streaming import Decoder, Speech


def desktop_decoder(*, refine: bool) -> Decoder:
    from skynet_agent.voice.asr import Transcriber, default_voice_models_dir
    from skynet_agent.voice.streaming import (
        MAX_UTTERANCE_SECONDS,
        MODEL_ID,
        RefinedDecoder,
        ZipformerDecoder,
    )

    decoder = ZipformerDecoder(default_voice_models_dir() / MODEL_ID)
    if not refine:
        return decoder
    final = Transcriber(max_audio_seconds=MAX_UTTERANCE_SECONDS, single_pass=True)
    final.prepare()
    return RefinedDecoder(decoder, final)


def stop_requested(event: Speech) -> bool:
    if event.kind != "final":
        return False
    return any(
        intent is not None and intent.kind == "stop"
        for intent in (route_final(event, wake) for wake in ("skynet", "sky net"))
    )


def run(device: str | None) -> int:
    def emit(**event: Any) -> None:
        print(json.dumps(event), flush=True)

    try:
        from skynet_agent.voice.capture import PipeWireAudioSource, pipewire_capture_command
        from skynet_agent.voice.controller import EnergyVad
        from skynet_agent.voice.streaming import StreamingListener, Utterances

        executable = shutil.which("pw-record")
        if not executable:
            raise RuntimeError("PipeWire pw-record is unavailable")
        if device == "0" or (device and (len(device) > 256 or device.startswith("-"))):
            raise ValueError("Enter a PipeWire input node name or ID")
        emit(mic="Loading local speech model")
        command = pipewire_capture_command(executable, target=device or None, stream=True)
        decoder = desktop_decoder(refine=os.environ.get("SKYNET_DESKTOP_VOICE_REFINE") == "1")
        listener = StreamingListener(
            lambda: PipeWireAudioSource(command=command, read_timeout_s=2),
            Utterances(decoder, EnergyVad(rms_threshold=350), 400),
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
                            "listening": "Listening",
                            "recovering": "Microphone disconnected. Reconnecting",
                        }.get(state, state)
                    )
                    previous = state
                if state == "listening":
                    unavailable_since = time.monotonic()
                    _, events = listener.drain()
                    for event in events:
                        emit(
                            kind=event.kind,
                            transcript=event.text,
                            emergency_stop=stop_requested(event),
                        )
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
