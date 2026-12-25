"""VM-only gating for isolated T03/T04 NetworkManager and PipeWire fixture lanes."""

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
    assert nm_args == [
        "--allowed-executable",
        str(ROOT / "tests" / "fixtures" / "networkmanager" / "nmcli"),
    ]
    assert pw_args == [
        "--allowed-executable",
        str(ROOT / "tests" / "fixtures" / "pipewire" / "wpctl"),
    ]
    assert "/usr/bin/nmcli" not in " ".join(nm_args)
    assert "/usr/bin/wpctl" not in " ".join(pw_args)
