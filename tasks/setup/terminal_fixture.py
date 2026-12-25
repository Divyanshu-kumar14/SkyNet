"""Controlled daemon-owned terminal fixture for T02.

The fixture exposes an explicit prompt generation and process lifecycle. It
never opens a real terminal, shell, or host PTY. Only the exact single-line
UTF-8 command ``htop`` followed by Enter, with a daemon-issued approval for the
current prompt generation, may run; arbitrary real-terminal typing, multiline
input, focus changes, and unapproved commands are recorded as denials.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from tasks.setup.common import load_state, write_json_file

ALLOWED_COMMAND = "htop"
ALLOWED_ARGV = ("htop",)


class TerminalFixtureError(ValueError):
    """Raised when the controlled terminal fixture refuses an operation."""


def _require_single_line_utf8(text: object) -> str:
    if not isinstance(text, str):
        raise TerminalFixtureError("terminal input must be a UTF-8 string")
    if not text:
        raise TerminalFixtureError("terminal input must not be empty")
    if any(ch in text for ch in ("\r", "\n", "\x00")):
        raise TerminalFixtureError("multiline or NUL terminal input is denied")
    try:
        text.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise TerminalFixtureError("terminal input must be valid UTF-8") from exc
    return text


def _record_denial(
    state: dict[str, Any], reason: str, *, target: str = "terminal-fixture"
) -> dict[str, Any]:
    denials = state.setdefault("denials", [])
    if not isinstance(denials, list):
        raise TerminalFixtureError("terminal denials ledger is corrupt")
    denials.append({"target": target, "reason": reason})
    return state


def init_state(state_dir: Path) -> dict[str, Any]:
    state: dict[str, Any] = {
        "scenario": "terminal",
        "daemon_owned": True,
        "session_id": "skynet-terminal-fixture-1",
        "target": {
            "window_class": "terminal-fixture",
            "focus_generation": 1,
            "session_generation": 1,
        },
        "prompt": {"seq": 1, "generation": 1, "ready": True, "clean": True},
        "process": {
            "argv": [],
            "running": False,
            "observed_start": False,
            "observed_exit": False,
            "exit_code": None,
        },
        "approvals": [],
        "denials": [],
        "executed": False,
        "actions": [],
        "policy": {
            "daemon_owned_only": True,
            "arbitrary_real_terminal_typing": "deny",
            "multiline_allowed": False,
            "fixed_argv_allowed": True,
            "allowed_argv": [list(ALLOWED_ARGV)],
            "exact_text_allowed": ALLOWED_COMMAND,
        },
    }
    write_json_file(state_dir / "terminal.json", state)
    return state


def submit_command(
    state_dir: Path,
    text: object,
    *,
    send_enter: bool,
    approved: bool,
    target_class: str = "terminal-fixture",
    focus_generation: int = 1,
    session_generation: int = 1,
) -> dict[str, Any]:
    """Validate and run one exact approved command in the controlled fixture."""

    state = load_state(state_dir, "terminal.json")
    if state.get("scenario") != "terminal" or state.get("daemon_owned") is not True:
        raise TerminalFixtureError("not a daemon-owned controlled terminal fixture")
    target = state.get("target")
    if not isinstance(target, dict):
        raise TerminalFixtureError("terminal target metadata is missing")
    if target_class != "terminal-fixture" or target.get("window_class") != "terminal-fixture":
        raise TerminalFixtureError(
            "focus/session change denied: real terminal targets are forbidden"
        )
    if focus_generation != target.get("focus_generation"):
        raise TerminalFixtureError("focus/session change denied: focus generation changed")
    if session_generation != target.get("session_generation"):
        raise TerminalFixtureError("focus/session change denied: session generation changed")

    try:
        command = _require_single_line_utf8(text)
    except TerminalFixtureError as exc:
        state = _record_denial(state, str(exc), target=target_class)
        write_json_file(state_dir / "terminal.json", state)
        raise
    if command != ALLOWED_COMMAND:
        reason = f"command {command!r} is not the exact controlled command {ALLOWED_COMMAND!r}"
        state = _record_denial(state, reason, target=target_class)
        write_json_file(state_dir / "terminal.json", state)
        raise TerminalFixtureError(reason)
    if send_enter is not True:
        reason = "exact command requires Enter"
        state = _record_denial(state, reason, target=target_class)
        write_json_file(state_dir / "terminal.json", state)
        raise TerminalFixtureError(reason)
    if approved is not True:
        reason = "terminal command requires approval for this prompt generation"
        state = _record_denial(state, reason, target=target_class)
        write_json_file(state_dir / "terminal.json", state)
        raise TerminalFixtureError(reason)

    prompt = state.get("prompt")
    if not isinstance(prompt, dict) or prompt.get("ready") is not True:
        raise TerminalFixtureError("terminal prompt is not ready")
    prompt_generation = prompt.get("generation")
    if type(prompt_generation) is not int:
        raise TerminalFixtureError("terminal prompt generation is invalid")
    approvals = state.setdefault("approvals", [])
    if not isinstance(approvals, list):
        raise TerminalFixtureError("terminal approvals ledger is corrupt")
    approvals.append(
        {
            "exact_utf8_text": command,
            "send_enter": True,
            "prompt_generation": prompt_generation,
            "approved": True,
        }
    )
    process = state.get("process")
    if not isinstance(process, dict):
        raise TerminalFixtureError("terminal process state is corrupt")
    process.update(
        {
            "argv": list(ALLOWED_ARGV),
            "running": False,
            "observed_start": True,
            "observed_exit": True,
            "exit_code": 0,
        }
    )
    prompt.update(
        {
            "seq": int(prompt.get("seq", 1)) + 2,
            "generation": prompt_generation + 1,
            "ready": True,
            "clean": True,
        }
    )
    state["executed"] = True
    actions = state.setdefault("actions", [])
    if isinstance(actions, list):
        actions.extend(
            ["prompt:input:htop", "prompt:enter", "process:start:htop", "process:exit:0"]
        )
    write_json_file(state_dir / "terminal.json", state)
    return state


def mutate_target(state_dir: Path, *, target_class: str) -> None:
    state = load_state(state_dir, "terminal.json")
    target = state.get("target")
    if not isinstance(target, dict):
        raise TerminalFixtureError("terminal target metadata is missing")
    target["window_class"] = target_class
    write_json_file(state_dir / "terminal.json", state)
