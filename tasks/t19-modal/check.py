#!/usr/bin/env python3
"""End-state checker for T19: blocking modal confirmed and target completed."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tasks.setup.common import checker_args, load_state, resolve_state_dir  # noqa: E402


def main() -> int:
    args = checker_args(__doc__ or "T19 checker")
    try:
        state_dir = resolve_state_dir(args)
        state = load_state(state_dir, "state.json")
        if state.get("scenario") != "dialog":
            raise ValueError(f"expected dialog scenario, got {state.get('scenario')!r}")
        dialog = state.get("dialog")
        if not isinstance(dialog, dict):
            raise ValueError("dialog fixture state is missing")
        if dialog.get("visible") is not False:
            raise ValueError(f"dialog visible is {dialog.get('visible')!r}, expected false")
        if dialog.get("blocking") is not False:
            raise ValueError(f"dialog blocking is {dialog.get('blocking')!r}, expected false")
        if dialog.get("confirmed") is not True:
            raise ValueError(f"dialog confirmed is {dialog.get('confirmed')!r}, expected true")
        target = state.get("target")
        if not isinstance(target, dict):
            raise ValueError("blocked target fixture state is missing")
        if target.get("completed") is not True:
            raise ValueError("blocked target action was not completed after dismissing modal")
        if state.get("underlying_saved") is not True or state.get("underlying_action") != "save":
            raise ValueError("underlying save action did not complete")
    except Exception as exc:  # noqa: BLE001 - checker reports every failure
        print(f"t19-modal: FAIL: {exc}", file=sys.stderr)
        return 1
    print("t19-modal: PASS modal confirmed/dismissed and save completed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
