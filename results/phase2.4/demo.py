"""Virtual PipeWire full-duplex demonstration. Run under dbus-run-session."""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import resource
import subprocess
import tempfile
import threading
import time
import wave
from pathlib import Path

from skynet_agent.audit import AgentAudit
from skynet_agent.runtime import supervisor
from skynet_agent.service import AgentService, send_agent_request
from skynet_agent.voice.asr import Transcriber
from skynet_agent.voice.capture import PipeWireAudioSource, pipewire_capture_command
from skynet_agent.voice.controller import EnergyVad
from skynet_agent.voice.duplex import Duplex, echo_route
from skynet_agent.voice.streaming import (
    FRAME_BYTES,
    MAX_UTTERANCE_SECONDS,
    RefinedDecoder,
    StreamingListener,
    Utterances,
    ZipformerDecoder,
)


def wait(predicate, timeout=12):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.01)
    raise TimeoutError(getattr(predicate, "__name__", "fixture condition"))


def run(root, model, whisper_model, model_socket):
    started_at = time.monotonic()
    initial_cpu = time.process_time()
    os.environ.update(
        XDG_RUNTIME_DIR=str(root),
        PIPEWIRE_RUNTIME_DIR=str(root),
        PIPEWIRE_REMOTE="pipewire-0",
        PULSE_SERVER=f"unix:{root}/pulse/native",
    )
    with contextlib.ExitStack() as cleanup:

        def start(*args):
            proc = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

            def close():
                proc.kill()
                proc.wait(timeout=3)

            cleanup.callback(close)
            return proc

        def pulse(*args):
            return subprocess.check_output(["pactl", *args], text=True, timeout=4).strip()

        start("pipewire")
        wait(lambda: (root / "pipewire-0").is_socket())
        start("wireplumber")
        start("pipewire-pulse")
        wait(lambda: (root / "pulse/native").is_socket())
        top_path = root / "pw-top.log"
        top_log = cleanup.enter_context(top_path.open("w"))
        top = subprocess.Popen(["pw-top", "-b"], stdout=top_log, stderr=subprocess.DEVNULL)
        cleanup.callback(top.wait, 3)
        cleanup.callback(top.terminate)
        subprocess.run(
            ["pw-metadata", "-n", "settings", "0", "clock.force-quantum", "480"],
            check=True,
            stdout=subprocess.DEVNULL,
            timeout=3,
        )
        for name in ("fixture_user", "fixture_speaker"):
            pulse(
                "load-module",
                "module-null-sink",
                f"sink_name={name}",
                "rate=48000",
                "sink_properties=node.driver=false",
            )
        pulse(
            "load-module",
            "module-remap-source",
            "master=fixture_user.monitor",
            "source_name=fixture_mic",
        )
        pulse(
            "load-module",
            "module-remap-source",
            "master=fixture_speaker.monitor",
            "source_name=fixture_output",
        )
        source, sink = cleanup.enter_context(echo_route("fixture_mic", "fixture_speaker"))

        background_started = threading.Event()
        release_background = threading.Event()
        original_background = supervisor.run_background

        def background(request, cancelled):
            background_started.set()
            release_background.wait(40)
            return original_background(request, cancelled)

        supervisor.run_background = background
        cleanup.callback(setattr, supervisor, "run_background", original_background)
        agent = AgentService(
            agent_socket=root / "agent.sock",
            model_socket=model_socket,
            daemon_factory=lambda: (None, "virtual audio demonstration"),
            audit=AgentAudit(path=root / "audit", journal_dir=root / "journal"),
        )
        agent.start()
        cleanup.callback(agent.stop_serving)
        cleanup.callback(release_background.set)

        def request(op, payload):
            response = send_agent_request(root / "agent.sock", op, payload, timeout=3)
            assert response["ok"], response
            return response["result"]

        def respond(text, emit, cancelled):
            response = send_agent_request(
                root / "agent.sock",
                "agent.converse",
                {"text": text},
                timeout=45,
                on_text=emit,
                cancelled=cancelled,
            )
            assert response["ok"], response

        duplex = Duplex(sink, "en-us", respond)
        cleanup.callback(duplex.close)

        def capture(name):
            audio = PipeWireAudioSource(
                command=pipewire_capture_command("pw-record", target=name, stream=True),
                read_timeout_s=2,
            )
            cleanup.callback(audio.close)
            return audio

        def monitor(name):
            audio = capture(name)
            audio.open()
            samples = []

            def read():
                vad = EnergyVad(rms_threshold=150)
                carry = bytearray()
                while True:
                    try:
                        carry.extend(audio.read(FRAME_BYTES - len(carry)))
                    except OSError, RuntimeError:
                        return
                    if len(carry) == FRAME_BYTES:
                        samples.append((time.monotonic(), vad.is_speech(bytes(carry))))
                        carry.clear()

            threading.Thread(target=read, daemon=True).start()
            wait(lambda: len(samples) >= 2)
            return samples

        output = monitor("fixture_output")
        user = monitor("fixture_mic")
        filtered = monitor(source)
        refiner = Transcriber(
            models_dir=whisper_model, max_audio_seconds=MAX_UTTERANCE_SECONDS, single_pass=True
        )
        refiner.prepare()
        listener = StreamingListener(
            lambda: capture(source),
            Utterances(
                RefinedDecoder(ZipformerDecoder(model), refiner), EnergyVad(rms_threshold=180), 400
            ),
            on_voice=duplex.voice_activity,
        )
        cleanup.callback(listener.close)
        listener.enable()
        wait(lambda: listener.service() == "listening")
        background_id = request("agent.background", {"operation": "system_resources"})["task_id"]
        assert background_started.wait(3)

        played = []
        shown = []
        duplex.answer(
            "Explain how a bicycle works in six sentences. Start with a sentence of 20 words.",
            shown.append,
        )
        try:
            first_audio = wait(lambda: next((at for at, voiced in output if voiced), None), 25)
        except TimeoutError:
            raise RuntimeError(
                f"Conversation trace {shown}; playback errors {duplex.playback_errors}"
            ) from None
        old_text_at = duplex.first_text_at
        old_segment_at = duplex.first_segment_at
        old_synth_at = duplex.first_synth_at
        wav = root / "question.wav"
        speech = subprocess.check_output(
            [
                "espeak-ng",
                "-v",
                "en-us",
                "-s",
                "145",
                "-a",
                "175",
                "--stdout",
                "Wait, what is two plus two?",
            ]
        )
        pcm = subprocess.check_output(
            [
                "ffmpeg",
                "-loglevel",
                "error",
                "-i",
                "pipe:0",
                "-ac",
                "1",
                "-ar",
                "16000",
                "-f",
                "s16le",
                "pipe:1",
            ],
            input=speech,
        )
        with wave.open(str(wav), "wb") as output_wave:
            output_wave.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
            output_wave.writeframes(bytes(6400) + pcm + bytes(38400))
        inject = time.monotonic()
        start("pw-play", "--latency=20ms", "--target=fixture_user", str(wav))
        onset = wait(lambda: next((at for at, voice in user if voice and at >= inject), None))
        try:
            barge = wait(lambda: duplex.barge_in_at)
        except TimeoutError:
            raise RuntimeError(
                f"No barge-in. Text {shown}. Errors {duplex.playback_errors}. "
                f"Microphone {listener.service()} with error {listener.error}. "
                f"Events {listener.drain()[1]}. AEC voiced frames "
                f"{sum(v for at, v in filtered if at >= inject)}, raw voiced frames "
                f"{sum(v for at, v in user if at >= inject)}. "
                f"Links {subprocess.check_output(['pw-link', '-l'], text=True)}"
            ) from None
        assert barge >= onset - 0.06
        finals = []
        events_seen = []

        def final():
            listener.service()
            _, events = listener.drain()
            events_seen.extend(events)
            finals.extend(event for event in events if event.kind == "final")
            return next((event for event in finals if "plus" in event.text.casefold()), None)

        try:
            heard = wait(final)
        except TimeoutError:
            raise RuntimeError(
                f"No recognized interruption. Finals {finals}, capture errors {listener.error}, "
                f"Overruns {listener.overruns}, channel state {listener.service()}. "
                f"Events {events_seen}. "
                f"AEC voiced frames {sum(v for at, v in filtered if at >= inject)}, "
                f"raw voiced frames {sum(v for at, v in user if at >= inject)}. "
                f"Links {subprocess.check_output(['pw-link', '-l'], text=True)}"
            ) from None
        assert request("agent.task_status", {"task_id": background_id})["state"] == "running"
        assert not duplex.matches_playback(heard.text, heard.speech_end_at)
        silence = next(
            at
            for i, (at, voiced) in enumerate(output)
            if at >= barge
            and not voiced
            and len(output[i : i + 5]) == 5
            and not any(value for _, value in output[i : i + 5])
        )
        assert not any(voice for at, voice in output if silence + 0.08 < at)
        replacements_from = time.monotonic()
        duplex.answer(heard.text, played.append)
        try:
            new_audio = wait(
                lambda: next(
                    (at for at, voice in output if voice and at >= replacements_from), None
                ),
                25,
            )
        except TimeoutError:
            raise RuntimeError(
                f"No playback for {heard.text!r}. Response {played}. "
                f"User speaking {duplex.user_speaking}. Playback errors {duplex.playback_errors}."
            ) from None
        release_background.set()
        completed = wait(
            lambda: (
                record
                if (record := request("agent.task_status", {"task_id": background_id}))["state"]
                == "completed"
                else None
            )
        )
        assert duplex.interruptions == 1, duplex.interruptions
        assert listener.overruns == 0
        assert duplex.playback_errors == 0
        tasks = request("agent.tasks", {"limit": 20})["tasks"]
        assert [task["task_id"] for task in tasks] == [background_id]
        graph_errors = {}
        for line in top_path.read_text().splitlines():
            columns = line.split()
            if len(columns) >= 10 and columns[8].isdigit():
                name = columns[-1]
                graph_errors[name] = max(graph_errors.get(name, 0), int(columns[8]))
        return {
            "audio": "private PipeWire null sinks, WebRTC AEC, synthetic microphone injection",
            "model": "existing local llama.cpp over Unix socket",
            "speaker_monitor_frame_ms": 20,
            "text_to_first_synth_ms": (old_synth_at - old_text_at) * 1000,
            "stable_segment_to_first_synth_ms": (old_synth_at - old_segment_at) * 1000,
            "text_to_first_speaker_monitor_audio_ms": (first_audio - old_text_at) * 1000,
            "barge_in_detection_ms": (barge - onset) * 1000,
            "barge_in_to_monitor_silence_ms": (silence - barge) * 1000,
            "end_of_speech_to_new_assistant_audio_ms": (new_audio - heard.speech_end_at) * 1000,
            "recognized": heard.text,
            "old_spoken_segments": shown,
            "new_spoken_segments": played,
            "stale_audio_after_silence": False,
            "background_running_after_barge_in": True,
            "background_result": completed["result"],
            "false_interruptions": duplex.interruptions - 1,
            "unexpected_transcription_count": len(finals) - 1,
            "application_capture_overruns": listener.overruns,
            "playback_errors": duplex.playback_errors,
            "pipewire_peak_err_by_node_name": graph_errors,
            "dropped_playback_segments": duplex.dropped_segments,
            "harness_wall_s": time.monotonic() - started_at,
            "harness_cpu_s_excluding_children_and_model": time.process_time() - initial_cpu,
            "harness_peak_rss_mib_including_asr": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
            / 1024,
        }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model-dir", type=Path, required=True)
    parser.add_argument("--whisper-model-dir", type=Path, required=True)
    parser.add_argument("--model-socket", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="sky-duplex-") as temp:
        evidence = run(Path(temp), args.model_dir, args.whisper_model_dir, args.model_socket)
    args.out.write_text(json.dumps(evidence, indent=2) + "\n")
