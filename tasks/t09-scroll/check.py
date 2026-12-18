#!/usr/bin/env python3
"""End-state checker for T09: fixture browser selected=item-7."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path


def _state_dir(args: argparse.Namespace) -> Path:
    raw = args.state_dir_opt or args.state_dir or os.environ.get("SKYNET_FIXTURE_STATE_DIR", "")
    if not raw:
        raise ValueError(
            "fixture state directory is required (--state-dir or SKYNET_FIXTURE_STATE_DIR)"
        )
    return Path(raw)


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
        if payload.get("selected") != "item-7":
            raise ValueError(f"selected is {payload.get('selected')!r}, expected 'item-7'")
        actions = payload.get("actions")
        if isinstance(actions, list) and not any(
            isinstance(item, str) and "item-7" in item for item in actions
        ):
            raise ValueError("actions do not record selection of item-7")
    except Exception as exc:  # noqa: BLE001 - checker reports every failure
        print(f"t09-scroll: FAIL: {exc}", file=sys.stderr)
        return 1
    print("t09-scroll: PASS selected=item-7")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
