"""Run with scripts/test-session -- ./scripts/test-agent-service --phase25-demo."""

import asyncio
import json
import os
import runpy
import statistics
import subprocess
import threading
import time
from contextlib import ExitStack
from pathlib import Path

from skynet_agent.audit import AgentAudit
from skynet_agent.observe import DaemonObserver, ImageBuffer
from skynet_agent.service import AgentService, send_agent_request
from skynet_agent.session import AgentSession, SocketDaemonPeer
from skynet_agent.voice.listen import route_final
from skynet_agent.voice.streaming import Speech


def distribution(samples):
    return {
        "n": len(samples),
        "p50": round(statistics.median(samples), 2),
        "max": round(max(samples), 2),
    }


def process_cpu(pids):
    total = 0
    for pid in pids:
        record = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        total += int(record[11]) + int(record[12])
    return total / os.sysconf("SC_CLK_TCK")


async def describe(model, image):
    return await model.describe_screen(image, region=False, cancel=asyncio.Event())


def run(root, temp, monitor, env, start_pair, terminate, wait_file, wait_capture):
    assert env.get("SKYNET_SESSION_MARKER"), "disposable session required"
    runtime = Path(env["XDG_RUNTIME_DIR"]) / "skynet"
    model_socket = runtime / "llama.sock"
    assert model_socket.is_socket(), "load the existing local model before running this demo"
    config = Path(env["HOME"]) / ".config/skynet/config.yaml"
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text("capture:\n  max_fps: 30\n")
    life = runpy.run_path(str(root / "scripts/test-lifecycle"))
    focus = life["focus_window"]
    windows = []
    with ExitStack() as cleanup:
        for scenario in ("basic", "dialog", "menus"):
            state = temp / f"p25-{scenario}"
            state.mkdir(mode=0o700)
            fixture = subprocess.Popen(
                [str(root / "target/debug/fixture-gui"), "--scenario", scenario, "--non-unique"],
                env={**env, "SKYNET_FIXTURE_STATE_DIR": str(state), "GDK_BACKEND": "wayland"},
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            cleanup.callback(terminate, fixture)
            state_file = state / "state.json"
            wait_file(state_file)
            fixture_state = json.loads(state_file.read_text())
            title = "Fixture Dialog" if scenario == "dialog" else fixture_state["window_title"]
            address = life["find_fixture_address"](title)
            windows.append(address)

        focus(windows[0])
        wait_capture(monitor, env)
        paths, daemon, agent = start_pair(
            temp / "phase25", mode="balanced", monitor=monitor, env=env
        )
        cleanup.callback(terminate, daemon)
        cleanup.callback(terminate, agent)
        audit = AgentAudit(temp / "phase25" / "baseline.jsonl", paths["journal_dir"])
        model = AgentService(
            agent_socket=paths["agent_sock"], model_socket=model_socket, audit=audit
        )
        client = model._make_vlm_client()
        peer = SocketDaemonPeer(paths["daemon_sock"])
        session_id = peer.connect_and_start()
        heartbeat_done = threading.Event()

        def heartbeat():
            while not heartbeat_done.wait(0.5):
                peer.heartbeat()

        heartbeat_thread = threading.Thread(target=heartbeat, daemon=True)
        heartbeat_thread.start()
        baseline = AgentSession(daemon=peer, audit=audit, session_id=session_id)
        observer = DaemonObserver(peer)
        queries = 3
        question = "what is currently visible"
        capture_ms, baseline_ms, baseline_actions = [], [], []
        pids = daemon.pid, agent.pid, os.getpid()

        def measure_cpu(work):
            cpu = process_cpu(pids)
            start = time.monotonic()
            work()
            elapsed = time.monotonic() - start
            return (process_cpu(pids) - cpu) / elapsed * 100, elapsed

        def move_focus():
            for index in range(18):
                focus(windows[index % len(windows)])
                time.sleep(0.12)

        baseline_described = baseline_grounded = baseline_stale = 0
        try:
            for index, address in enumerate(windows):
                focus(address)
                previous = None
                for _ in range(queries):
                    start = time.monotonic()
                    packet = (
                        observer.capture(question, [])
                        if previous is None
                        else observer.fresh(previous)
                    )
                    capture_ms.append((time.monotonic() - start) * 1000)
                    assert isinstance(packet.image, ImageBuffer)
                    answer = asyncio.run(describe(client, packet.image))
                    baseline_described += bool(answer.strip())
                    baseline_ms.append((time.monotonic() - start) * 1000)
                    previous = packet
                target = index + 2
                focus(windows[(index + 2) % len(windows)])
                start = time.monotonic()
                result = baseline.run_instruction(f"switch to workspace {target}")
                while (
                    not result.ok
                    and str(result.error).startswith("stale_target:")
                    and time.monotonic() - start < 1.5
                ):
                    assert not result.executed_actions
                    baseline_stale += 1
                    time.sleep(0.1)
                    result = baseline.run_instruction(f"switch to workspace {target}")
                assert result.ok, result
                baseline_actions.append((time.monotonic() - start) * 1000)
                baseline_grounded += life["hyprctl_json"]("activeworkspace")["id"] == target
            focus(windows[0])
            baseline_idle_cpu, _ = measure_cpu(lambda: time.sleep(4))
            baseline_active_cpu, _ = measure_cpu(move_focus)
        finally:
            heartbeat_done.set()
            heartbeat_thread.join()
            peer.close(end_session=True)

        terminate(agent)
        terminate(daemon)
        paths, daemon, agent = start_pair(
            temp / "phase25-continuous", mode="balanced", monitor=monitor, env=env
        )
        cleanup.callback(terminate, daemon)
        cleanup.callback(terminate, agent)
        pids = daemon.pid, agent.pid, os.getpid()

        def request(op, payload):
            reply = send_agent_request(paths["agent_sock"], op, payload, timeout=22)
            assert reply["ok"], reply
            return reply["result"]

        def control(mode, **payload):
            return request("agent.perception", {"mode": mode, **payload})

        assert control("status")["mode"] == "disabled"
        control("enable", idle_fps=1, active_fps=30, model_interval_s=1)
        voice = route_final(Speech("final", "Hey SkyNet, what is currently visible?"), "hey skynet")
        assert voice is not None and voice.kind == "visible"
        measured = {key: [] for key in ("capture_ms", "transfer_ms", "processing_ms", "age_ms")}
        query_ms, action_ms, workflow_ms, baseline_workflow = [], [], [], []
        grounded = described = dialog_surfaces = 0

        for index, address in enumerate(windows):
            focus(address)
            for _ in range(queries):
                start = time.monotonic()
                view = request("agent.visible", {})
                assert view["fresh"] and view["focused_window"]["address"] == address, view
                query_ms.append((time.monotonic() - start) * 1000)
                for key in measured:
                    measured[key].append(view[key])
                described += bool(view.get("untrusted_visual_description"))
                if index == 1:
                    dialog_surfaces += bool(view["untrusted_dialogs"]) or (
                        "dialog" in str(view.get("untrusted_visual_description", "")).lower()
                    )
            target = index + 2
            # Change focus after the question, then verify the requested workspace.
            focus(windows[(index + 2) % len(windows)])
            start = time.monotonic()
            result = request("agent.do", {"instruction": f"switch to workspace {target}"})
            assert result["ok"] and result["route_kind"] == "structured", result
            action_ms.append((time.monotonic() - start) * 1000)
            workflow_ms.append(query_ms[-1] + action_ms[-1])
            baseline_workflow.append(
                baseline_ms[(index + 1) * queries - 1] + baseline_actions[index]
            )
            grounded += life["hyprctl_json"]("activeworkspace")["id"] == target
        metrics = control("status")["counts"]

        focus(windows[0])
        time.sleep(1.0)
        frames_before = control("status")["counts"]["frames"]
        idle_cpu, elapsed = measure_cpu(lambda: time.sleep(4))
        idle_fps = (control("status")["counts"]["frames"] - frames_before) / elapsed

        frames_before = control("status")["counts"]["frames"]
        active_cpu, elapsed = measure_cpu(move_focus)
        active_fps = (control("status")["counts"]["frames"] - frames_before) / elapsed
        assert control("pause")["fresh"] is False
        assert control("resume")["mode"] == "enabled"
        assert control("disable")["mode"] == "disabled"
        assert baseline_grounded == grounded == len(windows)
        return {
            "evidence": "nested Wayland / sealed memfd / existing local VLM / injected ASR final",
            "windows": len(windows),
            "baseline": {
                "query_capture_ms": distribution(capture_ms),
                "query_end_to_end_ms": distribution(baseline_ms),
                "last_query_plus_action_ms": distribution(baseline_workflow),
                "action_ms": distribution(baseline_actions),
                "correct_workspace_actions": baseline_grounded,
                "safe_stale_rejections": baseline_stale,
                "model_requests": client.usage_snapshot().requests,
                "nonempty_descriptions": baseline_described,
                "idle_cpu_pct_of_single_core": round(baseline_idle_cpu, 2),
                "active_cpu_pct_of_single_core": round(baseline_active_cpu, 2),
            },
            "continuous": {
                **{key: distribution(value) for key, value in measured.items()},
                "query_end_to_end_ms": distribution(query_ms),
                "last_query_plus_action_ms": distribution(workflow_ms),
                "action_ms": distribution(action_ms),
                "correct_workspace_actions": grounded,
                "focus_matches": len(query_ms),
                "model_requests": metrics["model_requests"],
                "nonempty_descriptions": described,
                "dialog_recognition": {"seen": dialog_surfaces, "queries": queries},
                "idle_cpu_pct_of_single_core": round(idle_cpu, 2),
                "active_cpu_pct_of_single_core": round(active_cpu, 2),
                "idle_fps": round(idle_fps, 2),
                "active_fps": round(active_fps, 2),
                "counts": metrics,
            },
        }
