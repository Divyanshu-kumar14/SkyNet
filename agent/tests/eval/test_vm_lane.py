"""VM-only gating for isolated T03/T04 NetworkManager and PipeWire fixture lanes."""

import json
import sys
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tasks.setup import runtime  # noqa: E402


def test_t03_t04_refuse_outside_vm_even_with_env_flag(monkeypatch) -> None:
    monkeypatch.setenv("SKYNET_VM_FIXTURE_LANE", "1")
    with patch("tasks.setup.runtime.subprocess.run") as run_mock:
        run_mock.return_value.returncode = 1
        assert runtime._vm_lane_enabled() is False


def test_t03_t04_refuse_without_env_flag_inside_vm(monkeypatch) -> None:
    monkeypatch.delenv("SKYNET_VM_FIXTURE_LANE", raising=False)
    with patch("tasks.setup.runtime.subprocess.run") as run_mock:
        run_mock.return_value.returncode = 0
        assert runtime._vm_lane_enabled() is False


def test_t03_t04_vm_lane_pins_fixture_executable_only(monkeypatch) -> None:
    monkeypatch.setenv("SKYNET_VM_FIXTURE_LANE", "1")
    with patch("tasks.setup.runtime.subprocess.run") as run_mock:
        run_mock.return_value.returncode = 0
        assert runtime._vm_lane_enabled() is True

    nm_args = runtime._isolated_fixture_args("networkmanager-isolated")
    pw_args = runtime._isolated_fixture_args("pipewire-isolated")
    assert nm_args[0] == pw_args[0] == "--allowed-program-json"
    assert json.loads(nm_args[1]) == {
        "executable": "/opt/skynet-fixture/networkmanager/nmcli",
        "argv": ["radio", "wifi", "cycle"],
    }
    assert json.loads(pw_args[1]) == {
        "executable": "/opt/skynet-fixture/pipewire/wpctl",
        "argv": ["set-volume", "@DEFAULT_AUDIO_SINK@", "40%"],
    }


def test_fixture_routes_require_the_selected_vm_worker(monkeypatch) -> None:
    from skynet_agent.adapters.builders import VM_FIXTURE_PROGRAMS
    from skynet_agent.eval.runner import TASKS, load_suite
    from skynet_agent.router import Router

    router = Router()
    target = {"kind": "monitor", "connector": "WAYLAND-1", "observation_seq": 1}
    for task in load_suite(TASKS):
        scenario = task.fixture["scenario"]
        if scenario not in VM_FIXTURE_PROGRAMS:
            continue
        with monkeypatch.context() as worker:
            worker.delenv("SKYNET_EVAL_VM_SCENARIO", raising=False)
            assert router.route(task.instruction, target=target).reason == "requires_snapshot_vm"
            worker.setenv("SKYNET_EVAL_VM_SCENARIO", scenario)
            worker.setattr(
                Path, "is_file", lambda self: self.as_posix().startswith("/opt/skynet-fixture/")
            )
            proposal = router.route(task.instruction, target=target).proposal
            executable, argv = VM_FIXTURE_PROGRAMS[scenario]
            assert proposal is not None
            assert proposal.executable == executable
            assert proposal.argv == list(argv)
            assert proposal.shell is False
