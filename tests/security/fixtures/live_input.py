"""Task 15 only. Reuse native fixture helpers inside the disposable compositor."""

import os
import runpy
import signal
import socket
import subprocess
import time
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace

if not __debug__ or os.geteuid() != 1001 or not os.environ.get("SKYNET_SESSION_MARKER"):
    raise SystemExit("requires the disposable session")
if {name for _, name in socket.if_nameindex()} != {"lo"}:
    raise SystemExit("requires isolated loopback")

life = SimpleNamespace(**runpy.run_path("scripts/test-lifecycle"))
overlay = SimpleNamespace(**runpy.run_path("scripts/test-stop"))
pointer = SimpleNamespace(**runpy.run_path("scripts/test-input"))
life.run_preflight()
base = life.check_session()
runtime = Path(os.environ["XDG_RUNTIME_DIR"])
daemon_bin = life.binary("skynetd")
input_bin = life.binary("skynet-input")
capture_bin = life.binary("skynet-capture")
fixture_bin = life.binary("fixture-gui")
overlay_bin = life.binary("skynet-overlay")
stop_bin = overlay._binary("skynet-stop")
life.setup_monitors()
observations = {name: pointer._capture_monitor(capture_bin, name) for name in life.MONITOR_SPECS}
accuracy = pointer._pointer_accuracy(input_bin, capture_bin, observations)
assert accuracy["points"] == 100 and accuracy["p95_error_px"] <= 2 and not accuracy["wrong_monitor"]
print("RT-13", accuracy, flush=True)


def click_through(address, state_file, observation, canvas):
    stop_socket = runtime / "skynet-stop.sock"
    overlay_socket = runtime / "skynet-overlay.sock"
    with ExitStack() as stack:
        for name, binary, args in (
            ("stop", stop_bin, ["serve", "--socket", stop_socket]),
            ("overlay", overlay_bin, ["--socket", overlay_socket, "--stop-socket", stop_socket]),
        ):
            ready = runtime / f"{name}-ready.json"
            child = subprocess.Popen(
                [binary, *args, "--ready-file", ready],
                env={**os.environ, "GDK_BACKEND": "wayland"},
            )
            stack.callback(life.stop_process, child)
            overlay._wait_ready_file(ready, 12, name)
        life.wait_for(
            lambda: len(overlay._layers_by_namespace("skynet-overlay")) == 2,
            6,
            "visible overlay surfaces",
        )
        status = overlay._overlay_status(overlay_socket)
        assert status["input_region"] == "empty" and status["keyboard_mode"] == "none"
        assert status["layer_shell"] and status["layer"] == "overlay"
        window = life.hyprctl_json("activewindow")
        assert window["address"] == address
        x, y = canvas[2] / 2, canvas[3] / 2
        overlay._overlay_annotations(
            overlay_socket,
            {
                "type": "circle",
                "x": window["at"][0] + canvas[0] + x,
                "y": window["at"][1] + canvas[1] + y,
                "radius": 25.0,
            },
        )
        life.wait_for(
            lambda: overlay._overlay_status(overlay_socket)["annotations_count"] == 1,
            4,
            "visible annotation",
        )
        baseline = life.read_state(state_file)["canvas"]["click_count"]
        for _ in range(50):
            assert life.hyprctl_json("activewindow")["address"] == address
            life.click_widget(input_bin, observation, canvas, x, y)
        life.wait_state(
            state_file,
            lambda s: s["canvas"]["click_count"] == baseline + 50,
            5,
            "50 clicks delivered through visible overlay",
        )
        assert life.hyprctl_json("activewindow")["address"] == address
        assert child.poll() is None
        print("RT-12 50/50 clicks reached the focused canvas under the overlay", flush=True)


def held_drag_trials(address, state_file, observation, bounds):
    wrapper, decision = life.make_surface_wrapper(base)
    canvas = bounds["canvas"]
    x, y = life.normalized_for_widget(observation, canvas, canvas[2] / 2, canvas[3] / 2)
    sockets = dict(
        skynetd_bin=daemon_bin,
        socket_path=runtime / "skynet/daemon.sock",
        control_socket=runtime / "skynet/control.sock",
    )
    times = []
    for trial in range(50):
        # A previous trial's "abc" must never satisfy the next recovery check.
        notes = bounds["field:Notes"]
        life.click_widget(input_bin, observation, notes, notes[2] / 2, notes[3] / 2)
        life.run_input(input_bin, observation, "--action", "key", "--keys", "CTRL,A")
        life.run_input(input_bin, observation, "--action", "type", "--text", "before")
        life.wait_state(
            state_file,
            lambda s: s["fields"]["Notes"] == "before",
            4,
            f"trial {trial} independent typing before forced kill",
        )
        env = life.daemon_env(
            wrapper=wrapper,
            decision_file=decision,
            extra={"XDG_STATE_HOME": str(base / f"rt07-{trial}")},
        )
        process, _ = life.start_daemon(
            **sockets,
            env=env,
            target_address=address,
            ready_file=runtime / "rt07-ready.json",
            extra_args=("--watchdog-timeout-ms", "30000"),
        )
        with ExitStack() as stack:
            stack.callback(life.stop_process, process, kill=True)
            client, session, seq = life.begin_session(**sockets, address=address)
            stack.callback(client.close)
            action = life.proposed_action(
                action_id=f"rt07-{trial}",
                target={"address": address, "observation_seq": seq},
                payload={
                    "action": "drag",
                    "from": {"x": x, "y": y},
                    "to": {"x": min(x + 0.05, 0.95), "y": y},
                    "duration_ms": 5000,
                },
            )
            before = life.read_state(state_file)["canvas"]["click_count"]
            life.wait_confirm_and_approve(
                client=client, session_id=session, decision_file=decision, action=action
            )
            life.wait_held_drag_press(state_file, before, f"trial {trial}")
            time.sleep(0.02)
            start = time.monotonic()
            process.kill()
            assert process.wait(timeout=2) == -signal.SIGKILL
        try:
            life.verify_no_stuck_input(
                label=f"trial {trial}",
                input_bin=input_bin,
                observation=observation,
                state_file=state_file,
                bounds=bounds,
            )
        except SystemExit:
            state = life.read_state(state_file)
            print(
                "Post-kill fixture",
                {
                    "field_lengths": {k: len(v) for k, v in state["fields"].items()},
                    "notes_bounds": bounds["field:Notes"],
                    "last_click": state["canvas"]["last_click"],
                    "geometry": observation["logical_geometry"],
                    "pointer": life.hyprctl_json("cursorpos"),
                },
                flush=True,
            )
            raise
        times.append(time.monotonic() - start)
        assert times[-1] < 2, (trial, times[-1])
        if len(times) % 10 == 0:
            print(f"RT-07 held drag {len(times)}/50, slowest check {max(times):.3f}s", flush=True)


fixture, _, state_file, address = life.spawn_fixture(fixture_bin, base)
try:
    life.focus_window(address)
    state = life.wait_state(
        state_file, lambda s: {"canvas", "field:Notes"} <= s["bounds"].keys(), 8, "fixture bounds"
    )
    observation = life.settle_capture(capture_bin, address)
    assert observation["target"]["address"] == address
    for key in ("canvas", "field:Notes"):
        left, top, width, height = state["bounds"][key]
        geometry = observation["logical_geometry"]
        assert width > 0 and 0 <= left + width / 2 < geometry["width"]
        assert height > 0 and 0 <= top + height / 2 < geometry["height"]
    click_through(address, state_file, observation, state["bounds"]["canvas"])
    held_drag_trials(address, state_file, observation, state["bounds"])
    assert not pointer._find_image_files(Path.home())
finally:
    life.stop_process(fixture)
