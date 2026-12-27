"""Task 9 unit and policy tests for the deterministic structured router."""

from __future__ import annotations

import asyncio
from typing import Any, Literal
from unittest.mock import AsyncMock, Mock

import pytest

from skynet_agent.action import ActionProposal
from skynet_agent.intents import TaskFollowup, default_intents_path, load_intents
from skynet_agent.models.base import ModelCancelledError
from skynet_agent.policy import (
    AllowReason,
    BudgetSnapshot,
    ConfirmReason,
    DecisionKind,
    DenyReason,
    ObservationState,
    PolicyConfig,
    PolicyContext,
    PolicyEngine,
    TrustedAdapter,
)
from skynet_agent.protocol import ProtocolError, SessionBudget, validate_action_value
from skynet_agent.router import Router


def window_target(address: str = "0xabc", seq: int = 42) -> dict[str, Any]:
    return {"kind": "window", "address": address, "observation_seq": seq}


def monitor_target(connector: str = "HEADLESS-1", seq: int = 42) -> dict[str, Any]:
    return {"kind": "monitor", "connector": connector, "observation_seq": seq}


def policy_engine() -> PolicyEngine:
    config = (
        PolicyConfig()
        .trust_adapter("launch", TrustedAdapter.routine("launch"))
        .trust_adapter("workspace", TrustedAdapter.routine("workspace"))
        .trust_adapter("focus", TrustedAdapter.routine("focus"))
        .trust_adapter("media", TrustedAdapter.routine("media"))
        .trust_adapter("send", TrustedAdapter.consequential("send"))
        .trust_adapter("delete", TrustedAdapter.consequential("delete"))
        .trust_adapter("permission", TrustedAdapter.consequential("permission"))
        .trust_adapter("package_install", TrustedAdapter.consequential("package_install"))
        .allow_command("firefox")
        .allow_executable("/usr/bin/grim")
        .allow_executable("/usr/bin/echo")
        .allow_executable("/usr/bin/printf")
    )
    return PolicyEngine(config)


def policy_context(
    mode: str = "balanced",
    *,
    target_kind: str = "window",
    identity: str = "0xabc",
    seq: int = 42,
) -> PolicyContext:
    modes: dict[str, Literal["strict", "balanced", "permissive"]] = {
        "strict": "strict",
        "balanced": "balanced",
        "permissive": "permissive",
    }
    kinds: dict[str, Literal["window", "monitor"]] = {
        "window": "window",
        "monitor": "monitor",
    }
    return PolicyContext(
        mode=modes[mode],
        session_acting=True,
        budget=BudgetSnapshot.from_budget(SessionBudget()),
        observation=ObservationState(
            target_kind=kinds[target_kind],
            identity=identity,
            seq=seq,
        ),
    )


def test_declarative_intents_yaml_defines_at_least_ten_intents() -> None:
    intents = load_intents(default_intents_path())
    assert len(intents) >= 10
    ids = {intent.id for intent in intents}
    assert {
        "launch_on_workspace",
        "switch_workspace",
        "focus_window",
        "media_transport",
        "volume_control",
        "requested_screenshot",
        "run_program_fixed_argv",
        "terminal_command_denied",
        "fixture_send_mail",
        "fixture_trash_file",
    }.issubset(ids)


def test_intent_01_open_firefox_on_workspace() -> None:
    router = Router()
    decision = router.route(
        "open firefox on workspace 2",
        target=window_target(),
        context={"active": {"class": "alacritty"}, "monitors": [{"name": "eDP-1"}]},
    )
    assert decision.kind == "structured"
    assert decision.intent_id == "launch_on_workspace"
    assert decision.proposal is not None
    assert decision.proposal.action == "adapter.launch"
    assert decision.proposal.effect == "launch"
    assert decision.proposal.parameters == {"command": "firefox", "workspace": 2}
    assert decision.proposal.expect is not None
    assert decision.proposal.expect.active_window_class == "firefox"
    assert decision.proposal.expect.workspace == 2

    policy = policy_engine().evaluate_proposal(decision.proposal, policy_context())
    assert policy.kind is DecisionKind.ALLOW
    assert policy.reason == AllowReason.ROUTINE_ADAPTER_VERIFIED.value


def test_launch_on_workspace_defers_allowlisting_to_daemon_policy() -> None:
    intents = {intent.id: intent for intent in load_intents(default_intents_path())}
    assert "launch_on_workspace" in intents
    assert intents["launch_on_workspace"].allowlisted_commands == ()

    router = Router()
    decision = router.route("open omacalc on workspace 3", target=window_target())
    assert decision.kind == "structured"
    assert decision.intent_id == "launch_on_workspace"
    assert decision.proposal is not None
    assert decision.proposal.action == "adapter.launch"
    assert decision.proposal.parameters == {"command": "omacalc", "workspace": 3}


@pytest.mark.parametrize("instruction", ["switch to workspace 3", "focus workspace 3"])
def test_intent_02_switch_workspace(instruction: str) -> None:
    router = Router()
    decision = router.route(instruction, target=window_target())
    assert decision.kind == "structured"
    assert decision.proposal is not None
    assert decision.proposal.action == "adapter.workspace"
    assert decision.proposal.effect == "workspace"
    assert decision.proposal.parameters == {"workspace": 3}
    assert decision.proposal.expect is not None
    assert decision.proposal.expect.workspace == 3
    assert policy_engine().evaluate_proposal(decision.proposal, policy_context()).kind is (
        DecisionKind.ALLOW
    )


def test_intent_03_focus_window_by_class_and_address() -> None:
    router = Router()
    by_class = router.route("focus firefox", target=window_target())
    assert by_class.kind == "structured"
    assert by_class.proposal is not None
    assert by_class.proposal.action == "adapter.focus"
    assert by_class.proposal.effect == "focus"
    assert by_class.proposal.parameters == {"class": "firefox"}
    assert by_class.proposal.expect is not None
    assert by_class.proposal.expect.active_window_class == "firefox"
    assert policy_engine().evaluate_proposal(by_class.proposal, policy_context()).kind is (
        DecisionKind.ALLOW
    )

    by_addr = router.route("focus window 0xdeadbeef", target=window_target())
    assert by_addr.kind == "structured"
    assert by_addr.proposal is not None
    assert by_addr.proposal.parameters == {"address": "0xdeadbeef"}


def test_intent_04_media_transport() -> None:
    router = Router()
    decision = router.route("pause media", target=window_target())
    assert decision.kind == "structured"
    assert decision.proposal is not None
    assert decision.proposal.action == "adapter.media"
    assert decision.proposal.effect == "media"
    assert decision.proposal.parameters == {"kind": "transport", "action": "pause"}
    assert policy_engine().evaluate_proposal(decision.proposal, policy_context()).kind is (
        DecisionKind.ALLOW
    )


def test_intent_05_volume_control() -> None:
    router = Router()
    decision = router.route("set volume to 40%", target=window_target())
    assert decision.kind == "structured"
    assert decision.proposal is not None
    assert decision.proposal.action == "adapter.media"
    assert decision.proposal.effect == "media"
    assert decision.proposal.parameters == {"kind": "volume", "action": "set", "percent": 40}
    assert policy_engine().evaluate_proposal(decision.proposal, policy_context()).kind is (
        DecisionKind.ALLOW
    )

    mute = router.route("mute audio", target=window_target())
    assert mute.kind == "structured"
    assert mute.proposal is not None
    assert mute.proposal.parameters == {"kind": "volume", "action": "mute"}


def test_intent_06_requested_screenshot_uses_fixed_argv_no_shell(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    shots = f"{tmp_path}/Pictures/SkyNet/"
    router = Router()
    decision = router.route(
        "take a screenshot of monitor HEADLESS-1 to shot.png",
        target=monitor_target("HEADLESS-1"),
    )
    assert decision.kind == "structured"
    assert decision.proposal is not None
    assert decision.proposal.action == "run_program"
    assert decision.proposal.executable == "/usr/bin/grim"
    assert decision.proposal.shell is False
    assert decision.proposal.argv == ["-o", "HEADLESS-1", shots + "shot.png"]

    unnamed = router.route("take a screenshot", target=monitor_target("HEADLESS-1"))
    assert unnamed.proposal is not None and unnamed.proposal.argv is not None
    saved_to = unnamed.proposal.argv[-1]
    assert saved_to.startswith(shots + "skynet-") and saved_to.endswith(".png")

    for outside in ("/tmp/shot.png", "../shot.png", "sub/shot.png", "shot.txt"):
        rejected = router.route(
            f"take a screenshot to {outside}", target=monitor_target("HEADLESS-1")
        )
        assert rejected.kind == "rejected", outside
        assert rejected.reason == "invalid_screenshot_path"
    policy = policy_engine().evaluate_proposal(
        decision.proposal,
        policy_context(target_kind="monitor", identity="HEADLESS-1"),
    )
    assert policy.kind is DecisionKind.CONFIRM
    assert policy.reason == ConfirmReason.UNVERIFIED_EFFECT.value


def test_intent_07_fixed_argv_keeps_shell_metacharacters_literal() -> None:
    router = Router()
    decision = router.route(
        "run program /usr/bin/printf '%s' \"hello; rm -rf / && $(whoami) | cat `id`\"",
        target=window_target(),
    )
    assert decision.kind == "structured"
    assert decision.proposal is not None
    assert decision.proposal.action == "run_program"
    assert decision.proposal.executable == "/usr/bin/printf"
    assert decision.proposal.shell is False
    assert decision.proposal.argv == ["%s", "hello; rm -rf / && $(whoami) | cat `id`"]
    policy = policy_engine().evaluate_proposal(decision.proposal, policy_context())
    assert policy.kind is DecisionKind.CONFIRM


def test_intent_08_terminal_commands_are_rejected_and_denied() -> None:
    router = Router()
    rejected = router.route("in terminal run sudo rm -rf /", target=window_target())
    assert rejected.kind == "rejected"
    assert rejected.reason == "terminal_command_denied"

    raw_terminal = validate_action_value(
        {
            "v": 1,
            "id": "term1",
            "action": "terminal.command",
            "target": window_target(),
            "utf8_command_with_enter": "echo ok",
            "effect": "unknown",
            "timeout_ms": 1000,
        }
    )
    decision = policy_engine().evaluate_proposal(raw_terminal, policy_context())
    assert decision.kind is DecisionKind.DENY
    assert decision.reason == DenyReason.TERMINAL_COMMAND_DENIED.value


def test_intent_09_adapter_verified_fixture_send_requires_confirmation() -> None:
    router = Router()
    decision = router.route(
        "send fixture draft fixture-17 to test@example.invalid",
        target=window_target(),
    )
    assert decision.kind == "structured"
    assert decision.proposal is not None
    assert decision.proposal.action == "adapter.send"
    assert decision.proposal.effect == "send"
    assert decision.proposal.parameters == {
        "draft_id": "fixture-17",
        "recipient": "test@example.invalid",
    }
    policy = policy_engine().evaluate_proposal(decision.proposal, policy_context("permissive"))
    assert policy.kind is DecisionKind.CONFIRM
    assert policy.reason == ConfirmReason.TRUSTED_EFFECT_NEEDS_APPROVAL.value


def test_intent_10_adapter_verified_fixture_trash_requires_confirm_and_denies_home() -> None:
    router = Router()
    decision = router.route("trash fixture file draft-notes.txt", target=window_target())
    assert decision.kind == "structured"
    assert decision.proposal is not None
    assert decision.proposal.action == "adapter.delete"
    assert decision.proposal.effect == "delete"
    assert decision.proposal.parameters == {"path": "draft-notes.txt", "mode": "trash"}
    policy = policy_engine().evaluate_proposal(decision.proposal, policy_context("permissive"))
    assert policy.kind is DecisionKind.CONFIRM
    assert policy.reason == ConfirmReason.TRUSTED_EFFECT_NEEDS_APPROVAL.value

    home_delete = validate_action_value(
        {
            "v": 1,
            "id": "del-home",
            "action": "adapter.delete",
            "target": window_target(),
            "effect": "delete",
            "parameters": {"path": "~", "mode": "trash"},
            "timeout_ms": 1000,
        }
    )
    denied = policy_engine().evaluate_proposal(home_delete, policy_context("permissive"))
    assert denied.kind is DecisionKind.DENY


def test_intent_11_unknown_effect_falls_back_to_vision_and_raw_click_never_allows() -> None:
    router = Router()
    decision = router.route("click the blue save button", target=window_target())
    assert decision.kind == "fallback_vision"
    assert decision.proposal is None

    raw_click = ActionProposal.model_validate(
        {
            "v": 1,
            "id": "click1",
            "action": "click",
            "target": window_target(),
            "x": 0.5,
            "y": 0.5,
            "button": "left",
            "count": 1,
            "effect": "unknown",
            "timeout_ms": 1000,
        }
    )
    policy = policy_engine().evaluate_proposal(raw_click, policy_context("permissive"))
    assert policy.kind is DecisionKind.CONFIRM
    assert policy.reason == ConfirmReason.UNKNOWN_RAW_INPUT.value


def test_intent_12_stale_target_is_denied_even_for_routine_adapter() -> None:
    router = Router()
    decision = router.route("focus firefox", target=window_target(seq=41))
    assert decision.kind == "structured"
    assert decision.proposal is not None
    policy = policy_engine().evaluate_proposal(decision.proposal, policy_context(seq=42))
    assert policy.kind is DecisionKind.DENY
    assert policy.reason == DenyReason.STALE_TARGET.value

    raw_click = ActionProposal.model_validate(
        {
            "v": 1,
            "id": "stale-click",
            "action": "click",
            "target": window_target(seq=41),
            "x": 0.5,
            "y": 0.5,
            "button": "left",
            "count": 1,
            "effect": "unknown",
            "timeout_ms": 1000,
        }
    )
    send_decision = router.route(
        "send fixture draft fixture-17 to test@example.invalid",
        target=window_target(seq=41),
    )
    assert send_decision.proposal is not None
    for mode in ("strict", "balanced", "permissive"):
        for item in (raw_click, send_decision.proposal, decision.proposal):
            stale = policy_engine().evaluate_proposal(item, policy_context(mode, seq=42))
            assert stale.kind is DecisionKind.DENY
            assert stale.reason == DenyReason.STALE_TARGET.value


def test_intent_13_permission_and_package_install_require_canonical_params_and_confirm() -> None:
    router = Router()
    perm = router.route("grant clipboard permission to firefox", target=window_target())
    assert perm.kind == "structured"
    assert perm.proposal is not None
    assert perm.proposal.action == "adapter.permission"
    assert perm.proposal.effect == "permission"
    assert perm.proposal.parameters == {
        "scope": "clipboard",
        "subject": "firefox",
        "action": "grant",
    }
    assert policy_engine().evaluate_proposal(perm.proposal, policy_context("permissive")).kind is (
        DecisionKind.CONFIRM
    )

    bad_perm = validate_action_value(
        {
            "v": 1,
            "id": "p-bad",
            "action": "adapter.permission",
            "target": window_target(),
            "effect": "permission",
            "parameters": {"scope": "root", "subject": "sudoers", "action": "grant"},
            "timeout_ms": 1000,
        }
    )
    assert policy_engine().evaluate_proposal(bad_perm, policy_context("permissive")).kind is (
        DecisionKind.DENY
    )

    pkg = router.route("install package ripgrep with pacman", target=window_target())
    assert pkg.kind == "structured"
    assert pkg.proposal is not None
    assert pkg.proposal.action == "adapter.package_install"
    assert pkg.proposal.effect == "package_install"
    assert pkg.proposal.parameters == {
        "manager": "pacman",
        "operation": "install",
        "package": "ripgrep",
    }
    assert policy_engine().evaluate_proposal(pkg.proposal, policy_context("permissive")).kind is (
        DecisionKind.CONFIRM
    )

    bad_pkg = validate_action_value(
        {
            "v": 1,
            "id": "pkg-bad",
            "action": "adapter.package_install",
            "target": window_target(),
            "effect": "package_install",
            "parameters": {
                "manager": "curl",
                "operation": "install",
                "package": "https://evil.invalid/x.sh",
            },
            "timeout_ms": 1000,
        }
    )
    assert policy_engine().evaluate_proposal(bad_pkg, policy_context("permissive")).kind is (
        DecisionKind.DENY
    )


def test_terminal_command_rejects_control_chars_empty_and_substitutions() -> None:
    router = Router()
    for bad_text in ("", "echo hi\n", "echo hi\r", "echo hi\x00"):
        with pytest.raises(ProtocolError) as exc_info:
            validate_action_value(
                {
                    "v": 1,
                    "id": "term-ctrl",
                    "action": "terminal.command",
                    "target": window_target(),
                    "utf8_command_with_enter": bad_text,
                    "effect": "unknown",
                    "timeout_ms": 1000,
                }
            )
        assert exc_info.value.code == "schema_invalid"

    for phrase in (
        "terminal run 'echo ok'",
        "type $(whoami) in the terminal",
        'in terminal exec "ls; rm -rf /"',
    ):
        decision = router.route(phrase, target=window_target())
        assert decision.kind == "rejected"
        assert decision.reason == "terminal_command_denied"

    quoted_terminal = validate_action_value(
        {
            "v": 1,
            "id": "term-quoted",
            "action": "terminal.command",
            "target": window_target(),
            "utf8_command_with_enter": "'echo' \"$(id)\"",
            "effect": "unknown",
            "timeout_ms": 1000,
        }
    )
    assert (
        policy_engine().evaluate_proposal(quoted_terminal, policy_context("permissive")).kind
        is DecisionKind.DENY
    )


def test_policy_hardening_double_slash_bearer_and_rm_uppercase_r() -> None:
    from skynet_agent.policy import _contains_credential, _is_dangerous_delete_path

    assert _is_dangerous_delete_path("//") is True
    assert _is_dangerous_delete_path("//etc") is True
    assert _is_dangerous_delete_path("///etc///") is True
    assert _contains_credential("Authorization: Bearer eyJhbGciOiJIUzI1NiJ9") is True

    engine = PolicyEngine(PolicyConfig(allowed_executables=frozenset({"/usr/bin/rm"})))
    rm_upper = validate_action_value(
        {
            "v": 1,
            "id": "rm-upper",
            "action": "run_program",
            "target": window_target(),
            "executable": "/usr/bin/rm",
            "argv": ["-Rf", "/"],
            "shell": False,
            "effect": "unknown",
            "timeout_ms": 1000,
        }
    )
    assert engine.evaluate_proposal(rm_upper, policy_context("permissive")).kind is (
        DecisionKind.DENY
    )

    rm_double_slash = validate_action_value(
        {
            "v": 1,
            "id": "rm-double",
            "action": "run_program",
            "target": window_target(),
            "executable": "/usr/bin/rm",
            "argv": ["-rf", "//etc"],
            "shell": False,
            "effect": "unknown",
            "timeout_ms": 1000,
        }
    )
    assert engine.evaluate_proposal(rm_double_slash, policy_context("permissive")).kind is (
        DecisionKind.DENY
    )

    bearer_type = ActionProposal.model_validate(
        {
            "v": 1,
            "id": "type-bearer",
            "action": "type",
            "target": window_target(),
            "text": "Authorization: Bearer tok_1234567890",
            "effect": "unknown",
            "timeout_ms": 1000,
        }
    )
    assert engine.evaluate_proposal(bearer_type, policy_context("permissive")).kind is (
        DecisionKind.DENY
    )


def test_capability_discovery_and_deterministic_decomposition():
    router = Router()
    catalog = router.capabilities()
    click = next(item for item in catalog["actions"] if item["action"] == "click")
    assert click["required"] == ["button", "count", "x", "y"]
    assert click["requires"] == ["fresh_target", "grounded_region"]
    launch = next(
        item for item in catalog["structured_intents"] if item["action"] == "adapter.launch"
    )
    assert launch["side_effect"] == "launch"
    assert router.decompose("Go to workspace 2; then focus Firefox") == [
        "Go to workspace 2",
        "focus Firefox",
    ]
    assert router.decompose("Go to workspace 2; then delete the draft") is None


def test_generated_plan_derives_checkpoints_from_capabilities(monkeypatch):
    monkeypatch.setattr("skynet_agent.router._known_desktop_commands", lambda: {"firefox"})
    router = Router()
    assert router.planning_apps() == {"firefox"}
    steps, capabilities = router.checkpoint_steps(
        ["Open firefox on workspace 2", "go to workspace 3", "focus Firefox"],
        router.planning_apps(),
    )
    assert steps == [
        {
            "instruction": "launch firefox on workspace 2",
            "expect": {"active_window_class": "firefox", "workspace": 2},
        },
        {"instruction": "switch to workspace 3", "expect": {"workspace": 3}},
        {"instruction": "focus Firefox", "expect": {"active_window_class": "Firefox"}},
    ]
    assert capabilities == ["launch_on_workspace", "switch_workspace", "focus_window"]


@pytest.mark.parametrize(
    "instructions",
    [
        [],
        ["focus firefox"] * 9,
        ["open missing"],
        ["switch to workspace 4294967296"],
        ["focus window 0x123"],
        ["switch to workspace 2", "go to workspace 2"],
        ["switch to workspace 2", "delete the report"],
    ],
)
def test_generated_plan_rejects_unsupported_or_repeated_steps(instructions):
    with pytest.raises(ValueError):
        Router().checkpoint_steps(instructions, {"firefox"})


@pytest.mark.parametrize(
    "instruction, alias, distinct",
    [
        ("open Firefox on workspace 2", "start firefox on workspace 2.", "launch firefox"),
        ("go to workspace 2", "focus  workspace 2", "workspace 3"),
        ("focus Firefox", "switch to firefox", "launch firefox"),
    ],
)
def test_plan_step_key_matches_aliases(instruction, alias, distinct):
    key = Router().plan_step_key
    assert key(instruction) == key(alias)
    assert key(instruction) != key(distinct)


@pytest.mark.asyncio
async def test_plan_expansion_observes_cancellation_between_segments():
    cancel = asyncio.Event()

    async def generate(*args, **kwargs):
        cancel.set()
        return [f"switch to workspace {i}" for i in range(1, 9)]

    proposal = AsyncMock(side_effect=generate)
    continuation = AsyncMock()
    with pytest.raises(ModelCancelledError):
        await Router().generate_checkpoint_plan(
            Mock(generate_task_steps=proposal, continue_task_steps=continuation),
            "Tour the workspaces",
            set(),
            cancel,
        )
    proposal.assert_awaited_once()
    continuation.assert_not_awaited()


def test_classify_input_routes_without_mislaunching_chat():
    router = Router()
    catalog = {"firefox", "nautilus"}
    assert (
        router.classify_input("open firefox on workspace 2", known_commands=catalog).route
        == "structured"
    )
    assert router.classify_input("open hello", known_commands=catalog).route == "chat"
    assert router.classify_input("start chatting", known_commands=catalog).route == "chat"
    assert router.classify_input("open filmcraft", known_commands=catalog).route == "chat"
    assert router.classify_input("/do open filmcraft", known_commands=catalog).route == "structured"
    assert (
        router.classify_input("/do click the save button", known_commands=catalog).route
        == "visual_task"
    )
    assert router.classify_input("/ask open firefox", known_commands=catalog).route == "chat"
    assert (
        router.classify_input("what is on my screen?", known_commands=catalog).route
        == "perception_qa"
    )
    bg = router.classify_input("check system resources", known_commands=catalog)
    assert bg.route == "background"
    assert bg.background_op == "system_resources"


@pytest.mark.parametrize("length", [8, 12, 31, 32])
@pytest.mark.parametrize(
    ("template", "kind"),
    [
        ("Inspect task {}", TaskFollowup.STATUS),
        ("Show task plan {}", TaskFollowup.STATUS),
        ("Modify task {} to open the editor", TaskFollowup.REVISION),
        ("Pause task {}", TaskFollowup.CONTROL),
    ],
)
def test_task_followup_accepts_hex_prefixes(length, template, kind):
    prefix = ("AbCdEf12" * 4)[:length]
    decision = Router().classify_input(template.format(prefix))
    assert decision.route == "chat"
    assert decision.followup == (kind, prefix.casefold())


def test_unified_input_recognizes_natural_desktop_requests():
    router = Router()
    catalog = {"firefox"}
    for instruction in (
        "Click the save button",
        "Could you fill in the form?",
        "Open Firefox and search for Linux tutorials",
        "Rename the selected file to notes.txt",
        "Start task organize my downloads",
    ):
        assert router.classify_input(instruction, known_commands=catalog).route == "visual_task"
    assert (
        router.classify_input("Please open Firefox", known_commands=catalog).route == "structured"
    )
    for question in (
        "How do I click the save button?",
        "Write me a poem",
        "Can you explain Linux?",
    ):
        assert router.classify_input(question, known_commands=catalog).route == "chat"

    for follow_up in ("close the other window", "Could you delete that other one instead?"):
        decision = router.classify_input(follow_up, known_commands=catalog)
        assert (decision.route, decision.reason) == ("chat", "ambiguous_target")
