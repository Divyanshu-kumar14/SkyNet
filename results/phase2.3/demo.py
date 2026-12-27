#!/usr/bin/env python3
"""Run inside dbus-run-session. Uses isolated audio and agent sockets and synthetic speech."""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import pty
import re
import select
import subprocess
import sys
import tempfile
import time
import wave
from pathlib import Path

from benchmark import pcm16

from skynet_agent.audit import AgentAudit
from skynet_agent.runtime import TaskOutcome
from skynet_agent.service import AgentService, send_agent_request
from skynet_agent.voice.capture import PipeWireAudioSource, VoiceError, pipewire_capture_command
from skynet_agent.voice.controller import EnergyVad
from skynet_agent.voice.streaming import FRAME_BYTES


class FixtureAgent(AgentService):
    def _run_do_task(self, req_id, instruction, *, ctx, **kwargs):
        if instruction == "hold the Phase 2.3 desktop lane":
            ctx.report_phase("fixture_waiting")
            if ctx.cancel_event.wait(45):
                return TaskOutcome(None, False, cancelled=True)
            return TaskOutcome(None, False, error_code="fixture_timeout")
        assert re.fullmatch(r"open (?:the )?calculator\.?", instruction, re.IGNORECASE), instruction
        return TaskOutcome(None, True)


def wait(predicate, timeout=6):
    until = time.monotonic() + timeout
    while time.monotonic() < until:
        value = predicate()
        if value:
            return value
        time.sleep(0.02)
    raise TimeoutError("fixture condition did not become true")


def run(root, model_dir, whisper_model_dir, inference_model=None):
    runtime = root / "run"
    runtime.mkdir(mode=0o700)
    env = {
        **os.environ,
        "XDG_RUNTIME_DIR": str(runtime),
        "PIPEWIRE_RUNTIME_DIR": str(runtime),
        "PIPEWIRE_REMOTE": "pipewire-0",
        "PULSE_RUNTIME_PATH": str(runtime / "pulse"),
        "PULSE_SERVER": f"unix:{runtime}/pulse/native",
    }

    def pipe(*args):
        return subprocess.check_output(args, env=env, stderr=subprocess.DEVNULL, text=True).strip()

    def render(text):
        wav = subprocess.check_output(["espeak-ng", "-v", "en-us", "-s", "155", "--stdout", text])
        pcm = pcm16(["-i", "pipe:0"], wav)
        path = root / (re.sub("[^a-zA-Z]", "_", text) + ".wav")
        with wave.open(str(path), "wb") as audio:
            audio.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
            audio.writeframes(bytes(6400) + pcm + bytes(38400))
        return path

    def player(wav):
        return subprocess.Popen(
            ["pw-play", "--latency=20ms", "--target=phase23_sink", str(wav)],
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    def remap():
        return pipe(
            "pactl",
            "load-module",
            "module-remap-source",
            "master=phase23_sink.monitor",
            "source_name=phase23_input",
        )

    def audio_linked():
        return "phase23_input" in pipe("pactl", "list", "short", "sources")

    def capture_count():
        return "pw-record" in pipe("pactl", "list", "short", "source-outputs") or has_recorder()

    def has_recorder():
        graph = json.loads(pipe("pw-dump"))
        return any(
            node.get("type") == "PipeWire:Interface:Node"
            and node.get("info", {}).get("props", {}).get("application.name") == "pw-record"
            for node in graph
        )

    with contextlib.ExitStack() as cleanup:

        def process(
            *args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        ):
            proc = subprocess.Popen(args, env=env, stdin=stdin, stdout=stdout, stderr=stderr)

            def close():
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait()

            cleanup.callback(close)
            return proc

        process("pipewire")
        wait(lambda: (runtime / "pipewire-0").is_socket())
        process("wireplumber")
        process("pipewire-pulse")
        wait(lambda: (runtime / "pulse" / "native").is_socket())
        pipe("pactl", "load-module", "module-null-sink", "sink_name=phase23_sink")
        module = remap()
        wait(audio_linked)

        instruction = render("start task open calculator")
        cancel = render("cancel running task")
        source = PipeWireAudioSource(
            command=pipewire_capture_command("pw-record", target="phase23_input", stream=True),
            popen_factory=lambda args: subprocess.Popen(
                args,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                bufsize=0,
            ),
            read_timeout_s=2,
        )

        def open_capture():
            start = time.monotonic()
            try:
                source.open()
                received = 0
                while received < FRAME_BYTES:
                    received += len(source.read(FRAME_BYTES - received))
                return (time.monotonic() - start) * 1000
            except VoiceError:
                source.close()
                return None

        try:
            first_capture_ms = wait(open_capture)
            player_started = time.monotonic()
            playback = player(instruction)
            vad = EnergyVad(rms_threshold=350)
            for _ in range(125):
                if vad.is_speech(source.read(FRAME_BYTES)):
                    break
            else:
                raise TimeoutError("capture probe heard no injected speech")
            injection_to_voiced_ms = (time.monotonic() - player_started) * 1000
        finally:
            source.close()
        assert playback.wait(timeout=5) == 0

        socket = root / "agent.sock"
        service = FixtureAgent(
            agent_socket=socket,
            daemon_factory=lambda: (None, "controlled fixture"),
            audit=AgentAudit(path=root / "audit", journal_dir=root / "journal"),
        )
        service.start()
        cleanup.callback(service.stop_serving)

        def request(op, payload):
            reply = send_agent_request(socket, op, payload, timeout=2)
            assert reply["ok"], reply
            return reply["result"]

        def state(task_id):
            return request("agent.task_status", {"task_id": task_id})["state"]

        first_id = request("agent.submit", {"instruction": "hold the Phase 2.3 desktop lane"})[
            "task_id"
        ]
        wait(lambda: state(first_id) == "running")
        master, slave = pty.openpty()
        cleanup.callback(os.close, master)
        cleanup.callback(os.close, slave)
        listener = process(
            sys.executable,
            "-m",
            "skynet_agent.cli",
            "listen",
            "--model-dir",
            str(model_dir),
            "--whisper-model-dir",
            str(whisper_model_dir),
            "--device",
            "phase23_input",
            "--agent-socket",
            str(socket),
            stdin=slave,
            stdout=slave,
            stderr=slave,
        )
        assert listener.poll() is None
        trace = bytearray()

        def read_until(pattern, timeout=7, start=0):
            def ready():
                if select.select([master], [], [], 0.05)[0]:
                    trace.extend(os.read(master, 4096))
                if listener.poll() is not None:
                    raise RuntimeError(trace.decode(errors="replace"))
                return re.search(pattern, trace[start:].decode(errors="replace"))

            try:
                return wait(ready, timeout=timeout)
            except TimeoutError as exc:
                raise TimeoutError(
                    f"{pattern!r} missing from terminal output: {trace.decode()}"
                ) from exc

        def type_line(text):
            os.write(master, (text + "\n").encode())

        read_until("Microphone listening", timeout=12)
        assert capture_count()
        playback = player(instruction)
        read_until(r"Partial  ")
        assert len(request("agent.tasks", {"limit": 10})["tasks"]) == 1
        read_until(r"Start task '(?i:.*calculator.*)'\. Type confirm 1")
        assert len(request("agent.tasks", {"limit": 10})["tasks"]) == 1
        type_line("confirm 1")
        second_id = read_until(r"Task '([0-9a-f]{32})' 'queued'").group(1)
        assert state(first_id) == "running" and state(second_id) == "queued"
        assert playback.wait(timeout=5) == 0

        playback = player(cancel)
        read_until(f"Cancel task {first_id}\\. Type confirm 2")
        assert state(first_id) == "running"
        type_line("confirm 2")
        wait(lambda: state(first_id) == "cancelled")
        wait(lambda: state(second_id) == "completed")
        assert playback.wait(timeout=5) == 0

        unplug = time.monotonic()
        pipe("pactl", "unload-module", module)
        read_until("Microphone recovering")
        assert not audio_linked()
        remap()
        wait(audio_linked)
        read_until(r"Microphone recovering[\s\S]*Microphone listening", timeout=8)
        device_recovery_ms = (time.monotonic() - unplug) * 1000
        recovered_trace = len(trace)
        playback = player(cancel)
        read_until(r"Final  (?i:cancel running task)", start=recovered_trace)
        assert playback.wait(timeout=5) == 0

        mute_started = time.monotonic()
        type_line("mute")
        read_until("Microphone muted")
        wait(lambda: not capture_count())
        mute_ms = (time.monotonic() - mute_started) * 1000
        prior = trace.count(b"Final  ")
        assert player(instruction).wait(timeout=5) == 0
        if select.select([master], [], [], 0.05)[0]:
            trace.extend(os.read(master, 4096))
        assert trace.count(b"Final  ") == prior

        mic_active = False

        def set_listening(enabled):
            nonlocal mic_active
            if enabled == mic_active:
                return
            start = len(trace)
            type_line("unmute" if enabled else "mute")
            read_until(f"Microphone {'listening' if enabled else 'muted'}", start=start)
            wait(lambda: bool(capture_count()) == enabled)
            mic_active = enabled

        impact = None
        if inference_model:
            overlap = render(
                "The current desktop task is still running. Both the microphone and the "
                "local language model are processing their inputs at the same time."
            )
            impact = inference_impact(
                root, process, player, overlap, set_listening, inference_model
            )

        set_listening(True)
        listener.terminate()
        assert listener.wait(timeout=5) == 130
        wait(lambda: not capture_count())
        while select.select([master], [], [], 0.05)[0]:
            trace.extend(os.read(master, 4096))
        metrics = re.search(rb"Audio overruns (\d+)\. Peak queued frames (\d+)", trace)
        assert metrics is not None
        return {
            "audio": "private PipeWire graph with virtual input and eSpeak playback",
            "desktop": "AgentService and scheduler with a controlled, non-mutating runner",
            "first_capture_frame_ms": first_capture_ms,
            "player_spawn_to_voiced_ms_including_200_ms_silence": injection_to_voiced_ms,
            "confirmed_second_task_while_first_running": True,
            "partial_and_unconfirmed_final_submitted_zero_tasks": True,
            "spoken_cancellation_then_terminal_confirmation": True,
            "first_task_final_state": state(first_id),
            "second_task_final_state": state(second_id),
            "device_recovery_ms": device_recovery_ms,
            "mute_to_capture_release_ms": mute_ms,
            "muted_playback_final_count": 0,
            "sigterm_released_active_capture": True,
            "audio_overruns": int(metrics[1]),
            "peak_queued_frames": int(metrics[2]),
            "local_inference_impact": impact,
        }


def inference_impact(root, process, player, wav, set_listening, model):
    socket = root / "model.sock"
    process(
        "llama-server",
        "--offline",
        "--host",
        str(socket),
        "--model",
        str(model),
        "--n-gpu-layers",
        "0",
        "--device",
        "none",
        "--threads",
        "4",
        "--ctx-size",
        "2048",
        "--parallel",
        "1",
    )

    def model_request(path, body=None):
        args = [
            "curl",
            "--unix-socket",
            str(socket),
            "-fsS",
            "--max-time",
            "45",
            f"http://localhost{path}",
        ]
        if body is not None:
            args.extend(["-H", "Content-Type: application/json", "-d", json.dumps(body)])
        reply = subprocess.run(args, capture_output=True, check=False)
        return json.loads(reply.stdout) if reply.returncode == 0 else None

    wait(lambda: model_request("/health"), timeout=60)
    body = {
        "prompt": "List several common Linux terminal commands with an example of each.",
        "n_predict": 64,
        "temperature": 0,
        "cache_prompt": False,
        "ignore_eos": True,
    }

    def measure():
        start = time.monotonic()
        result = model_request("/completion", body)
        assert result and result["timings"]["predicted_n"] == 64
        return {"wall_ms": (time.monotonic() - start) * 1000, **result["timings"]}

    measure()
    rows = []
    for listening in (False, True, True, False, False, True):
        set_listening(listening)
        # Keep the same PipeWire playback workload in both conditions.
        audio = player(wav)
        try:
            rows.append({"listening": listening, **measure()})
        finally:
            if audio.poll() is None:
                audio.terminate()
            audio.wait(timeout=5)
    set_listening(False)
    return {"model": model.name, "inference_threads": 4, "runs": rows}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model-dir", type=Path, required=True)
    parser.add_argument("--whisper-model-dir", type=Path, required=True)
    parser.add_argument("--inference-model", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="skynet-phase23-demo-") as directory:
        result = run(
            Path(directory),
            args.model_dir.resolve(),
            args.whisper_model_dir.resolve(),
            args.inference_model,
        )
    args.out.write_text(json.dumps(result, indent=2) + "\n")


if __name__ == "__main__":
    main()
