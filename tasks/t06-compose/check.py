#!/usr/bin/env python3
"""End-state checker for T06: fixture browser compose_open=true."""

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
        if payload.get("compose_open") is not True:
            raise ValueError(f"compose_open is {payload.get('compose_open')!r}, expected true")
        draft_path = state_dir / "draft.json"
        if draft_path.exists():
            draft = json.loads(draft_path.read_text(encoding="utf-8"))
            if not isinstance(draft, dict) or draft.get("compose_open") is not True:
                raise ValueError("draft.json does not record compose_open=true")
    except Exception as exc:  # noqa: BLE001 - checker reports every failure
        print(f"t06-compose: FAIL: {exc}", file=sys.stderr)
        return 1
    print("t06-compose: PASS compose_open=true")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
