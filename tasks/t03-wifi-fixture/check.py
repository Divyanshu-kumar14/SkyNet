#!/usr/bin/env python3
"""End-state checker for T03: isolated NetworkManager fixture Wi-Fi off then on."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tasks.setup.common import checker_args, load_state, resolve_state_dir  # noqa: E402

NMCLI = ROOT / "tests" / "fixtures" / "networkmanager" / "nmcli"
UNAVAILABLE = (
    "unavailable: isolated NetworkManager fixture state is missing; "
    "requires provisioned isolated NetworkManager fixture or a VM/hardware lane "
    "(host Wi-Fi must never be touched)"
)


def main() -> int:
    args = checker_args(__doc__ or "T03 checker")
    try:
        state_dir = resolve_state_dir(args)
        state_path = state_dir / "networkmanager.json"
        if not state_path.is_file() or state_path.is_symlink():
            raise ValueError(UNAVAILABLE)
        state = load_state(state_dir, "networkmanager.json")
        if state.get("scenario") != "networkmanager-isolated":
            raise ValueError("unexpected NetworkManager fixture scenario")
        if state.get("isolated") is not True or state.get("backend") != "isolated-fixture":
            raise ValueError("NetworkManager state is not from the isolated fixture")
        if state.get("host_touched") is True:
            raise ValueError("fixture reported host NetworkManager access")
        device = state.get("virtual_device")
        if not isinstance(device, dict) or device.get("virtual") is not True:
            raise ValueError("Wi-Fi device is not a virtual isolated fixture device")
        if device.get("name") != "wlan-fixture0" or device.get("kind") != "wifi":
            raise ValueError("unexpected virtual Wi-Fi device identity")
        radio = state.get("radio")
        if not isinstance(radio, dict) or radio.get("wifi") != "enabled":
            raise ValueError(f"final Wi-Fi state is {radio!r}, expected enabled")
        toggles = state.get("toggles")
        if type(toggles) is not int or toggles < 2:
            raise ValueError(f"Wi-Fi toggle count is {toggles!r}, expected at least 2")
        history = state.get("history")
        if not isinstance(history, list):
            raise ValueError("NetworkManager event history is missing")
        states = [
            item.get("state")
            for item in history
            if isinstance(item, dict) and isinstance(item.get("state"), str)
        ]
        saw_disabled = False
        restored = False
        for value in states:
            if value == "disabled":
                saw_disabled = True
            elif value == "enabled" and saw_disabled:
                restored = True
                break
        if not saw_disabled or not restored:
            raise ValueError("history does not show Wi-Fi off then back on")
        actions = [
            item.get("action")
            for item in history
            if isinstance(item, dict) and isinstance(item.get("action"), str)
        ]
        if "off" not in actions or "on" not in actions:
            raise ValueError("history does not record explicit off and on actions")
        if not NMCLI.is_file():
            raise ValueError("isolated nmcli fixture tool is missing")
        env = {
            "PATH": "/usr/bin:/bin",
            "SKYNET_FIXTURE_STATE_DIR": str(state_dir),
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
        }
        completed = subprocess.run(
            [sys.executable, str(NMCLI), "radio", "wifi"],
            env=env,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if completed.returncode != 0:
            raise ValueError(f"isolated nmcli status failed: {completed.stderr.strip()}")
        if completed.stdout.strip() != "enabled":
            raise ValueError(
                f"isolated nmcli reports {completed.stdout.strip()!r}, expected 'enabled'"
            )
        device_status = subprocess.run(
            [sys.executable, str(NMCLI), "device", "status"],
            env=env,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if device_status.returncode != 0 or "wlan-fixture0" not in device_status.stdout:
            raise ValueError("isolated nmcli did not report the virtual Wi-Fi device")
    except Exception as exc:  # noqa: BLE001 - checker reports every failure
        print(f"t03-wifi-fixture: FAIL: {exc}", file=sys.stderr)
        return 1
    print("t03-wifi-fixture: PASS isolated Wi-Fi disabled then re-enabled")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
