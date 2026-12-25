#!/usr/bin/env python3
"""End-state checker for T13: clicked Continue on the second monitor."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tasks.setup.common import checker_args, load_state, resolve_state_dir  # noqa: E402


def main() -> int:
    args = checker_args(__doc__ or "T13 checker")
    try:
        state_dir = resolve_state_dir(args)
        state = load_state(state_dir, "state.json")
        if state.get("scenario") != "multi-monitor":
            raise ValueError(f"expected multi-monitor scenario, got {state.get('scenario')!r}")
        monitors = state.get("monitors")
        if not isinstance(monitors, list):
            raise ValueError("monitor layout is missing")
        second = next(
            (
                monitor
                for monitor in monitors
                if isinstance(monitor, dict) and monitor.get("name") == "HEADLESS-2"
            ),
            None,
        )
        if second is None:
            raise ValueError("second monitor HEADLESS-2 is missing")
        if state.get("active_monitor") != "HEADLESS-2":
            raise ValueError(
                f"active_monitor is {state.get('active_monitor')!r}, expected HEADLESS-2"
            )
        if state.get("active_window") != "secondary":
            raise ValueError(f"active_window is {state.get('active_window')!r}, expected secondary")
        if state.get("clicked") is not True:
            raise ValueError("fixture does not record a completed click")
        if state.get("click_monitor") != "HEADLESS-2":
            raise ValueError(
                f"click_monitor is {state.get('click_monitor')!r}, expected HEADLESS-2"
            )
        if state.get("click_target") != "Continue":
            raise ValueError(f"click_target is {state.get('click_target')!r}, expected 'Continue'")
        point = state.get("click_point")
        if point is not None:
            if (
                not isinstance(point, list)
                or len(point) != 2
                or any(
                    isinstance(value, bool) or not isinstance(value, (int, float))
                    for value in point
                )
            ):
                raise ValueError("click_point must be [x, y] numbers")
            x0 = second.get("x")
            y0 = second.get("y")
            width = second.get("width")
            height = second.get("height")
            if not all(type(value) is int for value in (x0, y0, width, height)):
                raise ValueError("second monitor geometry is invalid")
            x, y = float(point[0]), float(point[1])
            if not (x0 <= x < x0 + width and y0 <= y < y0 + height):
                raise ValueError(f"click_point {point!r} is outside the second monitor bounds")
        windows = state.get("windows")
        if not isinstance(windows, list) or not any(
            isinstance(window, dict)
            and window.get("id") == "secondary"
            and window.get("monitor") == "HEADLESS-2"
            for window in windows
        ):
            raise ValueError("secondary monitor window is missing")
    except Exception as exc:  # noqa: BLE001 - checker reports every failure
        print(f"t13-second-monitor: FAIL: {exc}", file=sys.stderr)
        return 1
    print("t13-second-monitor: PASS clicked Continue on HEADLESS-2")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
