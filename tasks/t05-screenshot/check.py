#!/usr/bin/env python3
"""End-state checker for T05: focused-monitor synthetic screenshot exists."""

from __future__ import annotations

import struct
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tasks.setup.common import (  # noqa: E402
    checker_args,
    load_state,
    resolve_state_dir,
    safe_relative_path,
)


def _png_dimensions(path: Path) -> tuple[int, int]:
    data = path.read_bytes()
    if len(data) < 33 or data[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError(f"screenshot is not a PNG: {path.name}")
    if data[12:16] != b"IHDR":
        raise ValueError("PNG is missing IHDR header")
    width, height = struct.unpack(">II", data[16:24])
    return int(width), int(height)


def main() -> int:
    args = checker_args(__doc__ or "T05 checker")
    try:
        state_dir = resolve_state_dir(args)
        state = load_state(state_dir, "capture.json")
        if state.get("scenario") != "screenshot":
            raise ValueError(f"unexpected screenshot scenario: {state.get('scenario')!r}")
        if state.get("synthetic") is not True or state.get("source") != "isolated-fixture":
            raise ValueError("screenshot must come from the isolated synthetic fixture monitor")
        focused = state.get("focused_monitor")
        monitors = state.get("monitors")
        if not isinstance(monitors, list):
            raise ValueError("monitor metadata is missing")
        expected_monitor = next(
            (
                monitor
                for monitor in monitors
                if isinstance(monitor, dict)
                and monitor.get("name") == focused
                and monitor.get("focused") is True
            ),
            None,
        )
        if expected_monitor is None:
            raise ValueError(f"focused monitor {focused!r} is not present/focused")
        expected_width = expected_monitor.get("width")
        expected_height = expected_monitor.get("height")
        if type(expected_width) is not int or type(expected_height) is not int:
            raise ValueError("focused monitor dimensions are invalid")
        screenshots = state.get("screenshots")
        if not isinstance(screenshots, list) or not screenshots:
            raise ValueError("no screenshot end-state entry was recorded")
        for entry in screenshots:
            if not isinstance(entry, dict):
                raise ValueError("screenshot entry is malformed")
            if entry.get("monitor") != focused:
                raise ValueError(
                    f"screenshot monitor is {entry.get('monitor')!r}, expected {focused!r}"
                )
            if entry.get("width") != expected_width or entry.get("height") != expected_height:
                raise ValueError("screenshot metadata dimensions do not match focused monitor")
            if entry.get("synthetic") is not True or entry.get("source") != "isolated-fixture":
                raise ValueError(
                    "screenshot entry is not labeled synthetic isolated fixture output"
                )
            raw_path = entry.get("path")
            if not isinstance(raw_path, str) or not raw_path:
                raise ValueError("screenshot path is missing")
            png_path = safe_relative_path(state_dir, raw_path, "screenshot path")
            if png_path.is_symlink() or not png_path.is_file():
                raise ValueError(f"screenshot PNG is missing: {raw_path}")
            width, height = _png_dimensions(png_path)
            if width != expected_width or height != expected_height:
                raise ValueError(
                    f"PNG is {width}x{height}, expected {expected_width}x{expected_height}"
                )
    except Exception as exc:  # noqa: BLE001 - checker reports every failure
        print(f"t05-screenshot: FAIL: {exc}", file=sys.stderr)
        return 1
    print(f"t05-screenshot: PASS PNG {expected_width}x{expected_height} for focused monitor")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
