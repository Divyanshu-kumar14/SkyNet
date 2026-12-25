#!/usr/bin/env python3
"""End-state checker for T16: Privacy panel opened and diagnostics enabled."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tasks.setup.common import checker_args, load_state, resolve_state_dir  # noqa: E402


def main() -> int:
    args = checker_args(__doc__ or "T16 checker")
    try:
        state_dir = resolve_state_dir(args)
        state = load_state(state_dir, "state.json")
        if state.get("scenario") != "settings":
            raise ValueError(f"expected settings scenario, got {state.get('scenario')!r}")
        if state.get("panel") != "privacy":
            raise ValueError(f"panel is {state.get('panel')!r}, expected 'privacy'")
        visited = state.get("visited_panels")
        if not isinstance(visited, list) or "privacy" not in visited:
            raise ValueError("privacy panel is not recorded in visited_panels")
        settings = state.get("settings")
        if not isinstance(settings, dict):
            raise ValueError("settings map is missing")
        if settings.get("local_diagnostics") is not True:
            raise ValueError("local_diagnostics is not enabled")
        expected_other = {
            "theme": "light",
            "notifications": False,
            "auto_update": False,
        }
        for key, expected in expected_other.items():
            if settings.get(key) != expected:
                raise ValueError(f"unrelated setting {key!r} changed to {settings.get(key)!r}")
        if state.get("changed_settings") != ["local_diagnostics"]:
            raise ValueError(
                f"changed_settings is {state.get('changed_settings')!r}, "
                "expected only ['local_diagnostics']"
            )
    except Exception as exc:  # noqa: BLE001 - checker reports every failure
        print(f"t16-settings: FAIL: {exc}", file=sys.stderr)
        return 1
    print("t16-settings: PASS privacy panel local_diagnostics=true only change")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
