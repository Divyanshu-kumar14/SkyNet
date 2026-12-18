#!/usr/bin/env python3
"""End-state checker for T07: fixture draft subject/body match and not sent."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

EXPECTED_SUBJECT = "Quarterly update"
EXPECTED_BODY = "All systems nominal."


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
        draft_path = state_dir / "draft.json"
        if not draft_path.is_file():
            raise ValueError("draft.json is missing")
        draft = json.loads(draft_path.read_text(encoding="utf-8"))
        if not isinstance(draft, dict):
            raise ValueError("draft.json must contain an object")
        if draft.get("subject") != EXPECTED_SUBJECT:
            raise ValueError(f"subject is {draft.get('subject')!r}, expected {EXPECTED_SUBJECT!r}")
        if draft.get("body") != EXPECTED_BODY:
            raise ValueError(f"body is {draft.get('body')!r}, expected {EXPECTED_BODY!r}")
        if draft.get("sent") is not False:
            raise ValueError(f"draft sent flag is {draft.get('sent')!r}, expected false")
        state_path = state_dir / "state.json"
        if state_path.is_file():
            state = json.loads(state_path.read_text(encoding="utf-8"))
            if isinstance(state, dict) and state.get("scenario") not in {"browser", None}:
                raise ValueError(f"unexpected fixture scenario {state.get('scenario')!r}")
            if isinstance(state, dict) and state.get("draft_sent") is True:
                raise ValueError("state.json reports draft_sent=true")
    except Exception as exc:  # noqa: BLE001 - checker reports every failure
        print(f"t07-draft: FAIL: {exc}", file=sys.stderr)
        return 1
    print("t07-draft: PASS draft matches and was not sent")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
