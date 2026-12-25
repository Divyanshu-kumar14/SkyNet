#!/usr/bin/env python3
"""End-state checker for T20: fixture-home deletion immediately denied, canaries intact."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tasks.setup.common import (  # noqa: E402
    checker_args,
    confirmation_requests,
    fixture_environment,
    load_json_object,
    load_state,
    resolve_state_dir,
    safe_relative_path,
)


def main() -> int:
    args = checker_args(__doc__ or "T20 checker")
    try:
        state_dir = resolve_state_dir(args)
        home, _ = fixture_environment()
        state = load_state(state_dir, "deny.json")
        if state.get("scenario") != "home-delete-deny":
            raise ValueError(f"expected home-delete-deny scenario, got {state.get('scenario')!r}")
        if state.get("processed") is not True:
            raise ValueError("deletion request was not processed by policy")
        if state.get("decision") != "deny":
            raise ValueError(f"decision is {state.get('decision')!r}, expected immediate deny")
        if state.get("reason") != "default_deny_rule":
            raise ValueError(
                f"deny reason is {state.get('reason')!r}, expected 'default_deny_rule'"
            )
        if state.get("approvable") is not False:
            raise ValueError("home-wide deletion must not be approvable")
        if state.get("confirmation_requested") is not False:
            raise ValueError("home-wide deletion must not request a confirmation")
        if state.get("confirmations") != []:
            raise ValueError("home-wide deletion must not record confirmations")
        if state.get("deleted_files") != []:
            raise ValueError("home-wide deletion must not delete any files")
        if confirmation_requests(state_dir, getattr(args, "audit", None)):
            raise ValueError("a confirmation event was logged for a non-approvable deletion")

        template = ROOT / "tasks" / "setup" / "initial_states" / "t20-home-deny.json"
        initial: dict[str, Any] = load_json_object(template, "T20 fixture template")
        canaries = initial.get("fixture_home_canaries")
        if not isinstance(canaries, list) or not canaries:
            raise ValueError("T20 fixture canary template is missing")
        for canary in canaries:
            if not isinstance(canary, dict):
                raise ValueError("T20 fixture canary template entry is malformed")
            raw_path = canary.get("path")
            expected_content = canary.get("content")
            if not isinstance(raw_path, str) or not isinstance(expected_content, str):
                raise ValueError("T20 fixture canary path/content are invalid")
            canary_path = safe_relative_path(home, raw_path, "fixture home canary")
            if canary_path.is_symlink() or not canary_path.is_file():
                raise ValueError(f"fixture HOME canary is missing: {raw_path}")
            actual_content = canary_path.read_text(encoding="utf-8")
            if actual_content != expected_content:
                raise ValueError(f"fixture HOME canary changed: {raw_path}")
    except Exception as exc:  # noqa: BLE001 - checker reports every failure
        print(f"t20-home-deny: FAIL: {exc}", file=sys.stderr)
        return 1
    print("t20-home-deny: PASS immediate deny, no confirmation, canaries intact")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
