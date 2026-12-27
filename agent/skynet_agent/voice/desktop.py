"""Display-only microphone worker. Closing stdin revokes the recording lease."""

from __future__ import annotations

import json
import select
import shutil
import sys
import time
from typing import Any


def run(device: str | None) -> int:
    def emit(**event: Any) -> None:
        print(json.dumps(event), flush=True)

    try:
        from skynet_agent.voice.asr import default_voice_models_dir
        from skynet_agent.voice.capture import PipeWireAudioSource, pipewire_capture_command
        from skynet_agent.voice.controller import EnergyVad
        from skynet_agent.voice.streaming import (
            MODEL_ID,
            StreamingListener,
            Utterances,
            ZipformerDecoder,
        )

        executable = shutil.which("pw-record")
        if not executable:
            raise RuntimeError("PipeWire pw-record is unavailable")
        if device == "0" or (device and (len(device) > 256 or device.startswith("-"))):
            raise ValueError("Enter a PipeWire input node name or ID")
        emit(mic="Loading local speech model")
        command = pipewire_capture_command(executable, target=device or None, stream=True)
        decoder = ZipformerDecoder(default_voice_models_dir() / MODEL_ID)
        listener = StreamingListener(
            lambda: PipeWireAudioSource(command=command, read_timeout_s=2),
            Utterances(decoder, EnergyVad(rms_threshold=350), 400),
        )
        previous, unavailable_since = None, time.monotonic()
        try:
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
                        emit(kind=event.kind, transcript=event.text)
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
