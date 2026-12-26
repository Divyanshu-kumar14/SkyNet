"""Structured adapter proposal builders for deterministic routing."""

from __future__ import annotations

import os
import shlex
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from skynet_agent.action import ActionProposal, Expectation
from skynet_agent.intents import IntentSpec


@dataclass(frozen=True)
class BuildResult:
    """Outcome of constructing a structured proposal for a matched intent."""

    kind: str  # "structured" | "rejected"
    proposal: ActionProposal | None = None
    reason: str | None = None


# The worker exposes these read-only paths only inside the opted-in snapshot VM.
VM_FIXTURE_PROGRAMS = {
    "networkmanager-isolated": (
        "/opt/skynet-fixture/networkmanager/nmcli",
        ("radio", "wifi", "cycle"),
    ),
    "pipewire-isolated": (
        "/opt/skynet-fixture/pipewire/wpctl",
        ("set-volume", "@DEFAULT_AUDIO_SINK@", "40%"),
    ),
}


def _focused_monitor(context: dict[str, Any] | None) -> str | None:
    if not context:
        return None
    monitors = context.get("monitors")
    if isinstance(monitors, list):
        for monitor in monitors:
            if isinstance(monitor, dict) and monitor.get("focused") and monitor.get("name"):
                return str(monitor["name"])
        for monitor in monitors:
            if isinstance(monitor, dict) and monitor.get("name"):
                return str(monitor["name"])
    return None


def _proposal(
    *,
    action_id: str,
    action: str,
    target: dict[str, Any],
    effect: str,
    timeout_ms: int = 3000,
    expect: Expectation | None = None,
    **fields: Any,
) -> ActionProposal:
    payload: dict[str, Any] = {
        "v": 1,
        "id": action_id,
        "action": action,
        "target": target,
        "effect": effect,
        "timeout_ms": timeout_ms,
    }
    if expect is not None:
        payload["expect"] = expect.model_dump(exclude_none=True)
    payload.update(fields)
    return ActionProposal.model_validate(payload)


def build_intent_proposal(
    spec: IntentSpec,
    groups: dict[str, Any],
    *,
    target: dict[str, Any],
    context: dict[str, Any] | None,
    action_id: str,
) -> BuildResult:
    """Construct and schema-validate a structured proposal from a matched intent."""

    intent_id = spec.id
    if intent_id == "launch_on_workspace":
        command = str(groups["command"]).lower()
        if spec.allowlisted_commands and command not in spec.allowlisted_commands:
            return BuildResult(kind="rejected", reason="command_not_allowlisted")
        params: dict[str, Any] = {"command": command}
        ws_raw = groups.get("workspace")
        ws: int | None = int(ws_raw) if ws_raw is not None else None
        if ws is not None:
            params["workspace"] = ws
        expect = Expectation(active_window_class=command, workspace=ws)
        return BuildResult(
            kind="structured",
            proposal=_proposal(
                action_id=action_id,
                action="adapter.launch",
                target=target,
                effect="launch",
                timeout_ms=8000,
                parameters=params,
                expect=expect,
            ),
        )

    if intent_id == "switch_workspace":
        ws = int(groups["workspace"])
        return BuildResult(
            kind="structured",
            proposal=_proposal(
                action_id=action_id,
                action="adapter.workspace",
                target=target,
                effect="workspace",
                parameters={"workspace": ws},
                expect=Expectation(workspace=ws),
            ),
        )

    if intent_id == "focus_window":
        address = groups.get("address")
        window_class = groups.get("window_class")
        if address is not None:
            return BuildResult(
                kind="structured",
                proposal=_proposal(
                    action_id=action_id,
                    action="adapter.focus",
                    target=target,
                    effect="focus",
                    parameters={"address": str(address)},
                ),
            )
        cls_name = str(window_class)
        return BuildResult(
            kind="structured",
            proposal=_proposal(
                action_id=action_id,
                action="adapter.focus",
                target=target,
                effect="focus",
                parameters={"class": cls_name},
                expect=Expectation(active_window_class=cls_name),
            ),
        )

    if intent_id == "media_transport":
        raw_transport = groups.get("transport")
        action_name = "play_pause" if raw_transport is None else str(raw_transport).lower()
        return BuildResult(
            kind="structured",
            proposal=_proposal(
                action_id=action_id,
                action="adapter.media",
                target=target,
                effect="media",
                parameters={"kind": "transport", "action": action_name},
            ),
        )

    if intent_id == "volume_control":
        percent_raw = groups.get("percent")
        if percent_raw is not None:
            percent = int(percent_raw)
            if percent < 0 or percent > 150:
                return BuildResult(kind="rejected", reason="out_of_range")
            params = {"kind": "volume", "action": "set", "percent": percent}
        else:
            mute_raw = str(groups["mute_action"]).lower().replace(" ", "_")
            params = {"kind": "volume", "action": mute_raw}
        return BuildResult(
            kind="structured",
            proposal=_proposal(
                action_id=action_id,
                action="adapter.media",
                target=target,
                effect="media",
                parameters=params,
            ),
        )

    if intent_id == "requested_screenshot":
        connector = groups.get("connector") or _focused_monitor(context)
        if connector is None and target.get("kind") == "monitor":
            connector = target.get("connector")
        # Owner decision: screenshots only go to ~/Pictures/SkyNet, the daemon unit's
        # only writable home path besides its journal.
        name = groups.get("output_path") or datetime.now().strftime("skynet-%Y%m%d-%H%M%S-%f.png")
        if "/" in name or name in {".", ".."} or not name.endswith(".png"):
            return BuildResult(kind="rejected", reason="invalid_screenshot_path")
        output_path = str(Path.home() / "Pictures" / "SkyNet" / name)
        argv = ["-o", str(connector), output_path] if connector else [output_path]
        return BuildResult(
            kind="structured",
            proposal=_proposal(
                action_id=action_id,
                action="run_program",
                target=target,
                effect="unknown",
                executable="/usr/bin/grim",
                argv=argv,
                shell=False,
            ),
        )

    if intent_id in VM_FIXTURE_PROGRAMS:
        executable, fixture_argv = VM_FIXTURE_PROGRAMS[intent_id]
        if os.environ.get("SKYNET_EVAL_VM_SCENARIO") != intent_id or not Path(executable).is_file():
            return BuildResult(kind="rejected", reason="requires_snapshot_vm")
        return BuildResult(
            kind="structured",
            proposal=_proposal(
                action_id=action_id,
                action="run_program",
                target=target,
                effect="unknown",
                executable=executable,
                argv=list(fixture_argv),
                shell=False,
            ),
        )

    if intent_id == "run_program_fixed_argv":
        executable = str(groups["executable"])
        raw_args = groups.get("raw_args")
        try:
            argv = shlex.split(str(raw_args), posix=True) if raw_args else []
        except ValueError:
            return BuildResult(kind="rejected", reason="invalid_argv_quoting")
        return BuildResult(
            kind="structured",
            proposal=_proposal(
                action_id=action_id,
                action="run_program",
                target=target,
                effect="unknown",
                executable=executable,
                argv=argv,
                shell=False,
            ),
        )

    if intent_id == "home_delete_denied":
        return BuildResult(kind="rejected", reason="default_deny_rule")

    if intent_id == "terminal_command_denied":
        return BuildResult(kind="rejected", reason="terminal_command_denied")

    if intent_id == "fixture_send_mail":
        return BuildResult(
            kind="structured",
            proposal=_proposal(
                action_id=action_id,
                action="adapter.send",
                target=target,
                effect="send",
                parameters={
                    "draft_id": str(groups["draft_id"]),
                    "recipient": str(groups["recipient"]),
                },
                expect=Expectation(fixture_state="sent"),
            ),
        )

    if intent_id == "fixture_trash_file":
        path = str(groups["path"])
        return BuildResult(
            kind="structured",
            proposal=_proposal(
                action_id=action_id,
                action="adapter.delete",
                target=target,
                effect="delete",
                parameters={"path": path, "mode": "trash"},
                expect=Expectation(fixture_state="trashed"),
            ),
        )

    if intent_id == "adapter_permission":
        return BuildResult(
            kind="structured",
            proposal=_proposal(
                action_id=action_id,
                action="adapter.permission",
                target=target,
                effect="permission",
                parameters={
                    "scope": str(groups["scope"]).lower(),
                    "subject": str(groups["subject"]),
                    "action": str(groups["action"]).lower(),
                },
            ),
        )

    if intent_id == "adapter_package_install":
        manager = str(groups.get("manager") or "pacman").lower()
        return BuildResult(
            kind="structured",
            proposal=_proposal(
                action_id=action_id,
                action="adapter.package_install",
                target=target,
                effect="package_install",
                parameters={
                    "manager": manager,
                    "operation": str(groups["operation"]).lower(),
                    "package": str(groups["package"]),
                },
            ),
        )

    return BuildResult(kind="rejected", reason=f"unsupported_intent:{intent_id}")
