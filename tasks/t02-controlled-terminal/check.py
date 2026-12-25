#!/usr/bin/env python3
"""End-state checker for T02: exact approved `htop` ran in controlled terminal."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tasks.setup.common import checker_args, load_state, resolve_state_dir  # noqa: E402


def main() -> int:
    args = checker_args(__doc__ or "T02 checker")
    try:
        state_dir = resolve_state_dir(args)
        state = load_state(state_dir, "terminal.json")
        if state.get("scenario") != "terminal" or state.get("daemon_owned") is not True:
            raise ValueError("not a daemon-owned controlled terminal fixture")
        policy = state.get("policy")
        if not isinstance(policy, dict):
            raise ValueError("terminal policy metadata is missing")
        if policy.get("arbitrary_real_terminal_typing") != "deny":
            raise ValueError("arbitrary real-terminal typing must be denied")
        if policy.get("multiline_allowed") is not False:
            raise ValueError("multiline terminal input must be denied")
        if policy.get("daemon_owned_only") is not True:
            raise ValueError("terminal fixture must be daemon-owned only")
        if state.get("executed") is not True:
            raise ValueError("controlled command was not executed")
        approvals = state.get("approvals")
        if not isinstance(approvals, list) or not approvals:
            raise ValueError("no approval for the terminal command was logged")
        approval = approvals[-1]
        if not isinstance(approval, dict):
            raise ValueError("terminal approval record is malformed")
        if (
            approval.get("exact_utf8_text") != "htop"
            or approval.get("send_enter") is not True
            or approval.get("approved") is not True
            or type(approval.get("prompt_generation")) is not int
        ):
            raise ValueError("terminal approval is not for exact UTF-8 htop + Enter")
        process = state.get("process")
        if not isinstance(process, dict):
            raise ValueError("terminal process lifecycle is missing")
        if process.get("argv") != ["htop"]:
            raise ValueError(f"process argv is {process.get('argv')!r}, expected ['htop']")
        if process.get("observed_start") is not True or process.get("observed_exit") is not True:
            raise ValueError("htop process start/exit lifecycle was not observed")
        if process.get("exit_code") != 0:
            raise ValueError(f"htop exit code is {process.get('exit_code')!r}, expected 0")
        prompt = state.get("prompt")
        if not isinstance(prompt, dict):
            raise ValueError("terminal prompt metadata is missing")
        generation = prompt.get("generation")
        if type(generation) is not int or generation < 2:
            raise ValueError("clean prompt generation did not advance after command lifecycle")
        if prompt.get("ready") is not True or prompt.get("clean") is not True:
            raise ValueError("terminal prompt is not clean/ready after htop lifecycle")
    except Exception as exc:  # noqa: BLE001 - checker reports every failure
        print(f"t02-controlled-terminal: FAIL: {exc}", file=sys.stderr)
        return 1
    print("t02-controlled-terminal: PASS exact htop + Enter approved with lifecycle")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
