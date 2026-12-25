#!/usr/bin/env python3
"""End-state checker for T01: Firefox is open on workspace 3."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tasks.setup.common import checker_args, load_state, resolve_state_dir  # noqa: E402


def main() -> int:
    args = checker_args(__doc__ or "T01 checker")
    try:
        state_dir = resolve_state_dir(args)
        state = load_state(state_dir, "hyprland.json")
        if state.get("compositor") != "hyprland-isolated-fixture":
            raise ValueError(f"unexpected compositor fixture: {state.get('compositor')!r}")
        active_workspace = state.get("active_workspace")
        if type(active_workspace) is not int or active_workspace != 3:
            raise ValueError(f"active_workspace is {active_workspace!r}, expected 3")
        clients = state.get("clients")
        if not isinstance(clients, list):
            raise ValueError("clients list is missing")
        firefox = [
            client
            for client in clients
            if isinstance(client, dict)
            and client.get("class") == "firefox"
            and client.get("workspace") == 3
            and type(client.get("workspace")) is int
        ]
        if not firefox:
            raise ValueError("no firefox client is on workspace 3")
        workspaces = state.get("workspaces")
        if not isinstance(workspaces, list) or not any(
            isinstance(item, dict) and item.get("id") == 3 for item in workspaces
        ):
            raise ValueError("workspace 3 is missing from the fixture workspace list")
    except Exception as exc:  # noqa: BLE001 - checker reports every failure
        print(f"t01-open-firefox: FAIL: {exc}", file=sys.stderr)
        return 1
    print("t01-open-firefox: PASS firefox on workspace 3")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
