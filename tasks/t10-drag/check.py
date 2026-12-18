#!/usr/bin/env python3
"""End-state checker for T10: fixture slider within 0.70 ± 0.03."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

EXPECTED = 0.70
TOLERANCE = 0.03


def _state_dir(args: argparse.Namespace) -> Path:
    raw = args.state_dir_opt or args.state_dir or os.environ.get("SKYNET_FIXTURE_STATE_DIR", "")
    if not raw:
        raise ValueError(
            "fixture state directory is required (--state-dir or SKYNET_FIXTURE_STATE_DIR)"
        )
    return Path(raw)


def _fraction(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"slider value must be numeric, got {value!r}")
    number = float(value)
    if number > 1.0:
        number /= 100.0
    if not 0.0 <= number <= 1.0:
        raise ValueError(f"slider value {value!r} is outside 0..100 / 0..1")
    return number


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("state_dir", nargs="?")
    parser.add_argument("--state-dir", dest="state_dir_opt")
    args = parser.parse_args()
    try:
        state_dir = _state_dir(args)
        payload = json.loads((state_dir / "state.json").read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("state.json must contain an object")
        if payload.get("scenario") != "browser":
            raise ValueError(f"expected browser scenario, got {payload.get('scenario')!r}")
        fraction = _fraction(payload.get("slider"))
        if abs(fraction - EXPECTED) > TOLERANCE + 1e-9:
            raise ValueError(f"slider is {fraction:.3f}, expected {EXPECTED:.2f} ± {TOLERANCE:.2f}")
    except Exception as exc:  # noqa: BLE001 - checker reports every failure
        print(f"t10-drag: FAIL: {exc}", file=sys.stderr)
        return 1
    print(f"t10-drag: PASS slider={fraction:.3f}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
