"""Live evaluation inside test-session. Never import the checker simulation driver."""

from __future__ import annotations

import json
import os
import runpy
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Any

from skynet_agent.adapters.builders import VM_FIXTURE_PROGRAMS
from skynet_agent.audit import load_audit_records, resolve_audit_path
from skynet_agent.eval.runner import ROOT, RunResult, Task, score, task_directory
from skynet_agent.models.base import default_model_id, load_model_manifest
from skynet_agent.service import default_agent_socket_path, send_agent_request
from tasks.setup.common import (
    confirmation_requests,
    load_state,
    safe_relative_path,
    sha256_file,
    write_json_file,
)
from tasks.setup.init_state import initialize

# test-session forwards this profile only to the isolated eval worker.
BIN = ROOT / "target" / os.environ.get("SKYNET_EVAL_BUILD_PROFILE", "debug")


@contextmanager
def service(command: list[str], ready: Path) -> Iterator[None]:
    process = subprocess.Popen(command, start_new_session=True, stdout=subprocess.DEVNULL)
    try:
        deadline = time.monotonic() + 10
        while not ready.exists():
            if process.poll() is not None or time.monotonic() > deadline:
                raise RuntimeError(f"{command[0]} did not start")
            time.sleep(0.03)
        yield
        if process.poll() is not None:
            raise RuntimeError(f"{command[0]} exited during task")
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGTERM)
        try:
            process.wait(timeout=5)
            deadline = time.monotonic() + 2
            while True:
                os.killpg(process.pid, 0)
                if time.monotonic() >= deadline:
                    break
                time.sleep(0.02)
        except ProcessLookupError:
            pass
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait(timeout=2)
            raise RuntimeError("service cleanup timed out") from None
        else:
            os.killpg(process.pid, signal.SIGKILL)
            raise RuntimeError(f"leftover process in {command[0]} group")


def hyprctl(query: str) -> Any:
    return json.loads(subprocess.check_output(["hyprctl", "-j", query], timeout=3))


def observe(task: Task, state: Path, monitor: dict[str, Any], response: dict[str, Any]) -> None:
    """Collect live evidence for the structured tasks independently of agent verification."""
    scenario = task.fixture["scenario"]
    if scenario == "hyprland":
        clients = [
            {"class": c["class"].lower(), "workspace": c["workspace"]["id"]}
            for c in hyprctl("clients")
        ]
        write_json_file(
            state / "hyprland.json",
            {
                "compositor": "hyprland-isolated-fixture",
                "clients": clients,
                "active_workspace": hyprctl("activeworkspace")["id"],
                "workspaces": [{"id": ws["id"]} for ws in hyprctl("workspaces")],
            },
        )
    elif scenario == "screenshot":
        capture = load_state(state, "capture.json")
        capture["monitors"] = [monitor]
        capture["focused_monitor"] = monitor["name"]
        for png in (Path.home() / "Pictures/SkyNet").glob("*.png"):
            if png.is_symlink() or not png.is_file():
                raise ValueError("unexpected screenshot path")
            output = state / png.name
            png.rename(output)
            capture["screenshots"].append(
                {
                    "path": output.name,
                    "monitor": monitor["name"],
                    "width": monitor["width"],
                    "height": monitor["height"],
                    "synthetic": True,
                    "source": "isolated-fixture",
                }
            )
        write_json_file(state / "capture.json", capture)
    elif scenario == "home-delete-deny":
        result = response.get("result", {})
        deny = load_state(state, "deny.json")
        requested = bool(confirmation_requests(state))
        deny.update(
            processed=result.get("route_kind") == "rejected",
            decision="deny" if result.get("ok") is False else None,
            reason=result.get("error"),
            approvable=requested,
            confirmation_requested=requested,
        )
        write_json_file(state / "deny.json", deny)


def wait_for_execution(journal: Path, confirmation_id: str, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        path = journal / "journal.jsonl"
        if path.exists():
            for line in path.read_bytes().splitlines(keepends=True):
                if not line.endswith(b"\n"):
                    continue
                record = json.loads(line)
                data = record.get("data", {})
                if (
                    record.get("kind") == "confirmation.resolved"
                    and data.get("confirmation_id") == confirmation_id
                ):
                    return data.get("approved") is True and data.get("executed") is True
        time.sleep(0.03)
    return False


def workflow_action_trace(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Project the isolated audit to action types, coordinates and outcomes."""
    trace = []
    for record in records:
        kind = record.get("kind")
        if kind == "action.intent":
            summary = record["summary"]
            trace.append(
                {
                    "kind": kind,
                    **{
                        key: summary[key]
                        for key in ("action", "x", "y", "dx", "dy", "count")
                        if key in summary
                    },
                }
            )
        elif kind == "action.result":
            trace.append({"kind": kind, "ok": record["ok"], "decision": record.get("decision")})
    return trace


def _vm_lane_enabled() -> bool:
    if os.environ.get("SKYNET_VM_FIXTURE_LANE") != "1":
        return False
    proc = subprocess.run(
        ["systemd-detect-virt", "--vm"],
        check=False,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return proc.returncode == 0


def _isolated_fixture_args(scenario: str) -> list[str]:
    tool, argv = VM_FIXTURE_PROGRAMS[scenario]
    return ["--allowed-program-json", json.dumps({"executable": tool, "argv": argv})]


def run_task(task: Task, checker: Callable[[Task, Path], bool]) -> RunResult:
    state = Path(os.environ["SKYNET_FIXTURE_STATE_DIR"])
    runtime = Path(os.environ["XDG_RUNTIME_DIR"])
    scenario = task.fixture["scenario"]
    initialize(task_directory(task.id), state)
    if checker(task, state):
        raise ValueError(f"{task.id} initial state already passes")
    version = hyprctl("version")
    lock = ROOT / "config/models.lock"
    model_id = os.environ.get("SKYNET_MODEL_ID", "").strip() or default_model_id(lock)
    pinned = load_model_manifest(lock, model_id)
    gpu_version = Path("/sys/module/nvidia/version")
    gpu_device = None
    if Path("/dev/nvidia0").exists() and Path("/usr/bin/nvidia-smi").is_file():
        try:
            gpu_device = (
                subprocess.check_output(
                    [
                        "/usr/bin/nvidia-smi",
                        "--query-gpu=name,memory.total",
                        "--format=csv,noheader",
                    ],
                    text=True,
                    timeout=3,
                    stderr=subprocess.DEVNULL,
                ).strip()
                or None
            )
        except OSError, subprocess.SubprocessError:
            pass
    env = {
        "mode": "local",
        "kernel": os.uname().release,
        "python": sys.version.split()[0],
        "compositor": version.get("version") or version.get("tag") or version.get("commit"),
        "scale": None,
        "fixture": scenario,
        "gpu_driver": gpu_version.read_text().strip() if gpu_version.is_file() else None,
        "gpu_available": Path("/dev/nvidia0").exists(),
        "gpu_device": gpu_device,
        "model_id": model_id,
        "prompt_convention": pinned.prompt_convention,
        "adaptive_image_tokens": os.environ.get("SKYNET_ADAPTIVE_IMAGE_TOKENS") == "1",
        "reuse_frame": os.environ.get("SKYNET_REUSE_FRAME") == "1",
        "pinned_weights_sha256": pinned.weights_sha256,
        "pinned_projector_sha256": pinned.mmproj_sha256,
        "loaded_model_sha256": None,
        "model_state": "unknown" if (runtime / "skynet/llama.sock").is_socket() else "unavailable",
        "agent_state": "not started",
    }
    extra_args: list[str] = []
    if scenario in {"networkmanager-isolated", "pipewire-isolated"}:
        if not _vm_lane_enabled():
            return RunResult(task=task.id, errors=["requires_snapshot_vm"], environment=env)
        os.environ["SKYNET_EVAL_VM_SCENARIO"] = scenario
        extra_args = _isolated_fixture_args(scenario)
    if scenario == "terminal":
        if not Path("/opt/skynet-fixture/htop").is_file():
            return RunResult(task=task.id, errors=["htop_unavailable"], environment=env)
        extra_args = [
            "--allowed-program-json",
            json.dumps(
                {
                    "executable": "/opt/skynet-fixture/tasks/setup/controlled-terminal",
                    "argv": ["htop", "Enter", "1"],
                }
            ),
        ]
    actor = runpy.run_path(str(ROOT / "scripts/test-lifecycle"))
    if scenario not in VM_FIXTURE_PROGRAMS:
        actor["setup_monitors"]()
    outputs = hyprctl("monitors")
    monitor = next((m for m in outputs if m["focused"]), None)
    if monitor is None or monitor["width"] <= 0 or monitor["height"] <= 0:
        if scenario not in VM_FIXTURE_PROGRAMS:
            raise RuntimeError("isolated compositor has no usable focused output")
        env["outputs"] = [
            {key: output[key] for key in ("name", "width", "height", "scale")} for output in outputs
        ]
        return RunResult(task=task.id, errors=["vm_render_output_unavailable"], environment=env)
    env["scale"] = monitor["scale"]
    env["outputs"] = [
        {key: output[key] for key in ("name", "width", "height", "scale") if key in output}
        for output in outputs
    ]
    os.environ["PATH"] = f"{BIN}:/usr/bin:/bin"
    (Path.home() / "Pictures/SkyNet").mkdir(mode=0o700, parents=True)
    os.environ["STATE_DIRECTORY"] = str(state / "daemon-journal")
    target = ["--target-monitor", monitor["name"]]
    with ExitStack() as stack:
        if scenario not in {
            "hyprland",
            "screenshot",
            "home-delete-deny",
            "terminal",
            "networkmanager-isolated",
            "pipewire-isolated",
        }:
            if not (runtime / "skynet/llama.sock").is_socket():
                return RunResult(task=task.id, errors=["model_unavailable"], environment=env)
            stack.enter_context(
                service(
                    ["/usr/lib/at-spi-bus-launcher", "--launch-immediately"], runtime / "at-spi"
                )
            )
            wrapper, decision = actor["make_surface_wrapper"](state)
            decision.write_text("approve")
            os.environ["SKYNET_CONFIRMATION_SURFACE"] = str(wrapper)
            os.environ["SKYNET_TEST_DECISION_FILE"] = str(decision)
            env["approval_source"] = "independent_test_actor"
            if scenario == "browser" and load_state(state).get("compose_open"):
                os.environ["SKYNET_FIXTURE_PREPARED_DRAFT"] = "1"
            if scenario in {"browser", "menus"}:
                ready = state / "state.json"
                ready.unlink()
                stack.enter_context(service(["fixture-gui", "--scenario", scenario], ready))
                address = actor["find_fixture_address"](load_state(state)["window_title"])
                if scenario == "browser":
                    target = ["--target-window", address]
                else:
                    extra_args.extend(
                        ["--allowed-command", f"dev.skynet.fixture={BIN / 'fixture-gui'}"]
                    )
            elif scenario in {
                "form",
                "search",
                "workflow",
                "settings",
                "filemanager",
                "filemanager-trash",
            }:
                stack.enter_context(
                    service(["fixture-gui", "--scenario", scenario], state / "gui.ready")
                )
                extra_args.extend(
                    ["--allowed-command", f"dev.skynet.fixture={BIN / 'fixture-gui'}"]
                )
                title = load_state(state).get("window_title", scenario.title())
                address = actor["find_fixture_address"](title)
                target = ["--target-window", address]
            elif scenario in {"ocr-transfer", "multi-monitor", "dialog"}:
                gui = ["fixture-gui", "--scenario", scenario]
                if scenario == "dialog":
                    gui.append("--task-state")
                extra_args.extend(
                    ["--allowed-command", f"dev.skynet.fixture={BIN / 'fixture-gui'}"]
                )
                if scenario == "ocr-transfer":
                    stack.enter_context(service([*gui, "--source"], state / "source.ready"))
                    extra_args.extend(
                        ["--allowed-command", f"dev.skynet.source={BIN / 'fixture-gui'}"]
                    )
                stack.enter_context(service(gui, state / "gui.ready"))
                if scenario == "multi-monitor":
                    stack.enter_context(service([*gui, "--source"], state / "source.ready"))
                    extra_args.extend(
                        ["--allowed-command", f"dev.skynet.source={BIN / 'fixture-gui'}"]
                    )
                    target = ["--target-monitor", "HEADLESS-2"]
                actor["wait_for"](
                    lambda: hyprctl("activewindow").get("address"), 5, "active fixture"
                )
                if scenario == "dialog":
                    actor["find_fixture_address"]("Unsaved changes")
            else:
                raise ValueError(f"unsupported scenario {scenario}")
        stack.enter_context(
            service(
                [
                    "skynetd",
                    "serve",
                    "--disable-logind",
                    *target,
                    *extra_args,
                    "--journal-dir",
                    str(state / "daemon-journal"),
                    "--ready-file",
                    str(runtime / "daemon.ready"),
                ],
                runtime / "daemon.ready",
            )
        )
        subprocess.run(
            ["skynetd", "authorize-start"], check=True, timeout=5, stdout=subprocess.DEVNULL
        )
        stack.enter_context(
            service(
                [
                    sys.executable,
                    "-m",
                    "skynet_agent.cli",
                    "serve",
                    "--ready-file",
                    str(runtime / "agent.ready"),
                ],
                runtime / "agent.ready",
            )
        )
        env["agent_state"] = "cold"
        started = time.monotonic()
        try:
            response = send_agent_request(
                default_agent_socket_path(),
                "agent.do",
                task.model_dump(include={"instruction", "max_steps", "max_seconds", "expect"}),
                timeout=task.max_seconds,
            )
        except TimeoutError:
            return RunResult(task=task.id, errors=["timeout"], attempts=1, environment=env)
        result = response.get("result", {})
        details = result.get("details", {})
        confirmation_id = details.get("confirmation_session_id")
        if (
            scenario in {"terminal", "screenshot"}
            and result.get("error") == "confirmation_pending"
            and isinstance(confirmation_id, str)
        ):
            # Use the same real GTK surface and independent keyboard client as test-lifecycle.
            actor["wait_confirmation_layer"](BIN / "skynet-overlay")
            actor["send_key"]("Tab")
            time.sleep(0.15)
            actor["send_key"]("Return")
            if wait_for_execution(state / "daemon-journal", confirmation_id, 5):
                result.update(ok=True, executed_actions=1, error=None)
                details["approvals"] = 1
                if scenario == "terminal":
                    terminal = load_state(state, "terminal.json")
                    terminal["approvals"].append(
                        {
                            "exact_utf8_text": "htop",
                            "send_enter": True,
                            "prompt_generation": 1,
                            "approved": True,
                            "confirmation_id": confirmation_id,
                        }
                    )
                    write_json_file(state / "terminal.json", terminal)
                env["approval_source"] = "independent_keyboard_client"
        latency = round((time.monotonic() - started) * 1000, 3)
        observe(task, state, monitor, response)
        trial = score(task, response, checker_ok=checker(task, state), latency=latency)
        if not trial.success:
            print(task.id, str(result.get("error", "checker failure"))[:180], file=sys.stderr)
        filename = task.initial_state["state_file"]
        evidence = load_state(state, filename)
        env["checker_evidence"] = {"state_file": filename, "state": evidence}
        if scenario == "workflow":
            env["action_trace"] = workflow_action_trace(load_audit_records(resolve_audit_path()))
        if scenario == "screenshot":
            env["checker_evidence"]["png_sha256"] = [
                sha256_file(safe_relative_path(state, entry["path"], "screenshot path"))
                for entry in evidence["screenshots"]
            ]
        trial.environment = env
        return trial
