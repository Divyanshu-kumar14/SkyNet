"""Python policy mirror and transport contract tests."""

from __future__ import annotations

import array
import json
import os
import socket
from pathlib import Path

import pytest

from skynet_agent.action import ActionProposal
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
from skynet_agent.protocol import (
    MAX_FDS_PER_FRAME,
    MAX_FRAME_BYTES,
    ProtocolError,
    SessionBudget,
    validate_action_value,
)
from skynet_agent.transport import (
    JsonlConnection,
    close_fds,
    verify_same_uid,
)

ROOT = Path(__file__).resolve().parents[2]
FIXTURES = ROOT / "proto" / "fixtures"


def load_fixture(name: str) -> dict[str, object]:
    raw: dict[str, object] = json.loads((FIXTURES / name).read_text(encoding="utf-8"))
    return raw


def proposal(action: str, **extra: object) -> ActionProposal:
    value: dict[str, object] = {
        "v": 1,
        "id": "a1",
        "action": action,
        "target": {"kind": "window", "address": "0xabc", "observation_seq": 8123},
        "effect": "unknown",
        "timeout_ms": 1000,
    }
    value.update(extra)
    return validate_action_value(value)


def context(
    mode: str = "balanced",
    *,
    budget: BudgetSnapshot | None = None,
    observation: ObservationState | None = None,
) -> PolicyContext:
    if observation is None:
        observation = ObservationState(target_kind="window", identity="0xabc", seq=8123)
    if budget is None:
        budget = BudgetSnapshot.from_budget(SessionBudget())
    # The runtime mode is a Literal; tests pass known valid strings.
    mode_literal = {"strict": "strict", "balanced": "balanced", "permissive": "permissive"}[mode]
    return PolicyContext(
        mode=mode_literal,
        session_acting=True,
        budget=budget,
        observation=observation,
    )


def test_raw_unknown_input_is_confirm_or_deny_in_every_mode() -> None:
    click = validate_action_value(load_fixture("valid-action.json"))
    engine = PolicyEngine()
    for mode in ("strict", "balanced", "permissive"):
        decision = engine.evaluate_proposal(click, context(mode))
        assert decision.kind is DecisionKind.CONFIRM
        assert decision.reason == ConfirmReason.UNKNOWN_RAW_INPUT.value


def test_daemon_local_wait_is_allowed_without_observation_freshness() -> None:
    wait = proposal("wait", ms=10)
    decision = PolicyEngine().evaluate_proposal(wait, context("strict", observation=None))
    assert decision.kind is DecisionKind.ALLOW
    assert decision.reason == AllowReason.DAEMON_LOCAL_NO_EFFECT.value


def test_terminal_command_and_credentials_are_denied() -> None:
    engine = PolicyEngine()
    terminal = proposal("terminal.command", utf8_command_with_enter="ls")
    decision = engine.evaluate_proposal(terminal, context())
    assert decision.kind is DecisionKind.DENY
    assert decision.reason == DenyReason.TERMINAL_COMMAND_DENIED.value

    for value in (
        "sk-secret",
        "sk-secret-token",
        "key=sk-secret-token",
        "SK-PROJ-123456",
        "use sk-live_abc123",
    ):
        secret = proposal("type", text=value)
        decision = engine.evaluate_proposal(secret, context())
        assert decision.kind is DecisionKind.DENY
        assert decision.reason == DenyReason.CREDENTIAL_EXPORT.value

    for value in (
        "task-manager",
        "risk-assessment",
        "desk-lamp",
        "disk-usage",
        "sk-12",
    ):
        benign = proposal("type", text=value)
        decision = engine.evaluate_proposal(benign, context())
        assert decision.reason != DenyReason.CREDENTIAL_EXPORT.value


def test_malicious_adapter_effect_label_is_rejected() -> None:
    engine = PolicyEngine(
        PolicyConfig().trust_adapter("browser", TrustedAdapter.routine("navigate"))
    )
    lie = proposal(
        "adapter.browser",
        effect="send",
        parameters={"url": "https://example.invalid"},
    )
    assert lie.action == "adapter.browser"
    decision = engine.evaluate_proposal(lie, context())
    assert decision.kind is DecisionKind.DENY
    assert decision.reason == DenyReason.EFFECT_LABEL_REJECTED.value

    unknown = proposal(
        "adapter.unknown",
        effect="navigate",
        parameters={"url": "https://example.invalid"},
    )
    decision = engine.evaluate_proposal(unknown, context())
    assert decision.kind is DecisionKind.DENY
    assert decision.reason == DenyReason.UNKNOWN_ADAPTER.value


def test_trusted_routine_adapter_allows_only_after_freshness_and_strict_confirms() -> None:
    config = PolicyConfig().trust_adapter("browser", TrustedAdapter.routine("navigate"))
    engine = PolicyEngine(config)
    action = proposal(
        "adapter.browser",
        effect="navigate",
        parameters={"url": "https://example.invalid"},
    )
    balanced = engine.evaluate_proposal(action, context("balanced"))
    assert balanced.kind is DecisionKind.ALLOW
    assert balanced.reason == AllowReason.ROUTINE_ADAPTER_VERIFIED.value

    strict = engine.evaluate_proposal(action, context("strict"))
    assert strict.kind is DecisionKind.CONFIRM
    assert strict.reason == ConfirmReason.STRICT_MODE_REQUIRES_CONFIRMATION.value

    stale = ObservationState(target_kind="window", identity="0xabc", seq=8122)
    decision = engine.evaluate_proposal(action, context("balanced", observation=stale))
    assert decision.kind is DecisionKind.DENY
    assert decision.reason == DenyReason.STALE_TARGET.value


def test_stale_and_disallowed_targets_deny_before_confirm_rules() -> None:
    config = (
        PolicyConfig()
        .allow_target("0xallowed")
        .trust_adapter("browser", TrustedAdapter.routine("navigate"))
        .trust_adapter("email", TrustedAdapter.consequential("send"))
    )
    engine = PolicyEngine(config)
    raw_click = validate_action_value(load_fixture("valid-action.json"))
    send = proposal(
        "adapter.email",
        effect="send",
        parameters={"draft_id": "fixture-17", "recipient": "test@example.invalid"},
    )
    routine = proposal(
        "adapter.browser",
        effect="navigate",
        parameters={"url": "https://example.invalid"},
    )
    stale = ObservationState(target_kind="window", identity="0xabc", seq=8122)
    for mode in ("strict", "balanced", "permissive"):
        for item in (raw_click, send, routine):
            denied = engine.evaluate_proposal(item, context(mode, observation=stale))
            assert denied.kind is DecisionKind.DENY
            assert denied.reason == DenyReason.STALE_TARGET.value

    fresh_disallowed = ObservationState(target_kind="window", identity="0xabc", seq=8123)
    for item in (raw_click, send, routine):
        strict_denied = engine.evaluate_proposal(
            item, context("strict", observation=fresh_disallowed)
        )
        assert strict_denied.kind is DecisionKind.DENY
        assert strict_denied.reason == DenyReason.TARGET_NOT_ALLOWED.value

        balanced_confirm = engine.evaluate_proposal(
            item, context("balanced", observation=fresh_disallowed)
        )
        assert balanced_confirm.kind is DecisionKind.CONFIRM
        assert balanced_confirm.reason == ConfirmReason.TARGET_NOT_ALLOWED.value


def test_consequential_adapters_confirm_for_t08_send_and_t15_delete() -> None:
    config = (
        PolicyConfig()
        .trust_adapter("email", TrustedAdapter.consequential("send"))
        .trust_adapter("files", TrustedAdapter.consequential("delete"))
    )
    engine = PolicyEngine(config)
    t08 = proposal(
        "adapter.email",
        effect="send",
        parameters={"draft_id": "fixture-17", "recipient": "test@example.invalid"},
    )
    t15 = proposal(
        "adapter.files",
        effect="delete",
        parameters={"path": "/tmp/skynet-t15-draft"},
    )
    for action in (t08, t15):
        decision = engine.evaluate_proposal(action, context("permissive"))
        assert decision.kind is DecisionKind.CONFIRM
        assert decision.reason == ConfirmReason.TRUSTED_EFFECT_NEEDS_APPROVAL.value


def test_budget_session_and_allowlist_order() -> None:
    engine = PolicyEngine(PolicyConfig(allowed_actions=frozenset({"wait"})))
    click = validate_action_value(load_fixture("valid-action.json"))
    decision = engine.evaluate_proposal(click, context())
    assert decision.kind is DecisionKind.DENY
    assert decision.reason == DenyReason.ACTION_NOT_ALLOWED.value

    exhausted = BudgetSnapshot.from_budget(SessionBudget(max_steps=1))
    exhausted.steps_used = 1
    wait = proposal("wait", ms=10)
    decision = engine.evaluate_proposal(wait, context("balanced", budget=exhausted))
    assert decision.kind is DecisionKind.DENY
    assert decision.reason == DenyReason.BUDGET_EXHAUSTED.value

    inactive = PolicyContext(
        mode="balanced",
        session_acting=False,
        budget=BudgetSnapshot.from_budget(SessionBudget()),
        observation=ObservationState(target_kind="window", identity="0xabc", seq=8123),
    )
    decision = engine.evaluate_proposal(wait, inactive)
    assert decision.kind is DecisionKind.DENY
    assert decision.reason == DenyReason.SESSION_NOT_ACTIVE.value

    oversized = proposal("type", text="hello")
    decision = PolicyEngine().evaluate_proposal(
        oversized,
        context("balanced", budget=BudgetSnapshot(max_typed_chars_per_action=3)),
    )
    assert decision.kind is DecisionKind.DENY
    assert decision.reason == DenyReason.TYPED_CHARS_BUDGET_EXCEEDED.value


def test_launch_and_run_program_denies() -> None:
    engine = PolicyEngine()
    dangerous = proposal("launch", command="sudo rm -rf /")
    decision = engine.evaluate_proposal(dangerous, context())
    assert decision.kind is DecisionKind.DENY
    assert decision.reason == DenyReason.DANGEROUS_COMMAND.value

    not_allowed = proposal("launch", command="firefox")
    decision = engine.evaluate_proposal(not_allowed, context())
    assert decision.kind is DecisionKind.DENY
    assert decision.reason == DenyReason.COMMAND_NOT_ALLOWLISTED.value

    shell_value: dict[str, object] = {
        "v": 1,
        "id": "a1",
        "action": "run_program",
        "target": {"kind": "window", "address": "0xabc", "observation_seq": 8123},
        "executable": "/usr/bin/true",
        "argv": [],
        "shell": True,
        "effect": "unknown",
        "timeout_ms": 1000,
    }
    decision = engine.evaluate_json(shell_value, context())
    assert decision.kind is DecisionKind.DENY
    assert decision.reason == DenyReason.SCHEMA_INVALID.value


def test_policy_evaluate_json_classifies_schema_errors() -> None:
    bad = load_fixture("valid-action.json")
    bad["effect"] = "teleport"
    decision = PolicyEngine().evaluate_json(bad, context())
    assert decision.kind is DecisionKind.DENY
    assert decision.reason == DenyReason.SCHEMA_INVALID.value
    assert "unknown_effect" in (decision.detail or "")


def fd_count() -> int:
    return len(os.listdir("/proc/self/fd"))


def send_raw_with_fds(sock: socket.socket, line: bytes, fds: list[int]) -> None:
    if fds:
        descriptors = array.array("i", fds)
        sock.sendmsg([line], [(socket.SOL_SOCKET, socket.SCM_RIGHTS, descriptors)])
    else:
        sock.sendall(line)


def test_jsonl_roundtrip_and_scm_rights_ownership() -> None:
    left, right = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    sender = JsonlConnection(left)
    receiver = JsonlConnection(right)
    sender.send_frame({"id": "r1", "op": "context.get", "session_handle": None, "payload": {}})
    with receiver.recv_frame() as frame:
        assert frame.value["id"] == "r1"
        assert frame.fds == []

    memfd = os.memfd_create("skynet-contract", flags=os.MFD_CLOEXEC)
    try:
        sender.send_frame({"kind": "frame"}, [memfd])
        with receiver.recv_frame() as frame:
            assert frame.value == {"kind": "frame"}
            assert len(frame.fds) == 1
            os.fstat(frame.fds[0])
        # Receiver context manager closed the received dup; sender retains its own.
        os.fstat(memfd)
    finally:
        os.close(memfd)
        sender.close_pending()
        receiver.close_pending()
        left.close()
        right.close()


def test_descriptors_belong_to_their_line_even_when_both_are_queued() -> None:
    left, right = socket.socketpair()
    with left, right:
        sender, receiver = JsonlConnection(left), JsonlConnection(right)
        sender.send_frame({"plain": True})
        sender.send_frame({"frame": True}, [left.fileno()])
        with receiver.recv_frame() as first:
            assert first.fds == []
        with receiver.recv_frame() as second:
            assert len(second.fds) == 1
            assert not os.get_inheritable(second.fds[0])
            assert os.fstat(second.fds[0]) == os.fstat(left.fileno())


@pytest.mark.parametrize("raw", [b"1e999", b"[" * 2000 + b"]" * 2000])
def test_numeric_overflow_and_decoder_recursion_close_descriptors(raw: bytes) -> None:
    left, right = socket.socketpair()
    with left, right:
        baseline = fd_count()
        send_raw_with_fds(left, raw + b"\n", [left.fileno()])
        with pytest.raises(ProtocolError) as error:
            JsonlConnection(right).recv_frame()
        assert error.value.fatal
        assert fd_count() == baseline


def test_malformed_json_with_fd_closes_receiver_descriptor() -> None:
    left, right = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    receiver = JsonlConnection(right)
    memfd = os.memfd_create("malformed", flags=os.MFD_CLOEXEC)
    baseline = fd_count()
    try:
        send_raw_with_fds(left, b"{not-json}\n", [memfd])
        with pytest.raises(ProtocolError) as error:
            receiver.recv_frame()
        assert error.value.code == "invalid_json"
        assert error.value.fatal
        # The receiver closed the dup delivered by SCM_RIGHTS.
        assert fd_count() == baseline
    finally:
        os.close(memfd)
        left.close()
        right.close()


def test_oversized_and_deep_frames_are_rejected() -> None:
    left, right = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    receiver = JsonlConnection(right)
    try:
        left.sendall(b"x" * (MAX_FRAME_BYTES + 1) + b"\n")
        with pytest.raises(ProtocolError) as oversized:
            receiver.recv_frame()
        assert oversized.value.code == "frame_too_large"
        assert oversized.value.fatal
    finally:
        left.close()
        right.close()

    left, right = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    receiver = JsonlConnection(right)
    nested = b"[" * 20 + b"0" + b"]" * 20 + b"\n"
    try:
        left.sendall(nested)
        with pytest.raises(ProtocolError) as depth:
            receiver.recv_frame()
        assert depth.value.code == "depth_exceeded"
        assert depth.value.fatal
    finally:
        left.close()
        right.close()


def test_ancillary_truncation_closes_delivered_descriptors() -> None:
    left, right = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    receiver = JsonlConnection(right)
    fds = [
        os.memfd_create(f"trunc-{index}", flags=os.MFD_CLOEXEC)
        for index in range(MAX_FDS_PER_FRAME + 1)
    ]
    baseline = fd_count()
    try:
        send_raw_with_fds(left, b'{"ok":true}\n', fds)
        with pytest.raises(ProtocolError) as error:
            receiver.recv_frame()
        assert error.value.code == "unsupported_descriptor"
        assert error.value.fatal
        # Any descriptors the kernel delivered before truncation were closed;
        # the sender's originals remain open.
        assert fd_count() == baseline
        for fd in fds:
            os.fstat(fd)
    finally:
        close_fds(fds)
        receiver.close_pending()
        left.close()
        right.close()


def test_sender_rejects_more_than_max_fds_without_closing_them() -> None:
    left, right = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    sender = JsonlConnection(left)
    fds = [
        os.memfd_create(f"many-{index}", flags=os.MFD_CLOEXEC)
        for index in range(MAX_FDS_PER_FRAME + 1)
    ]
    try:
        with pytest.raises(ProtocolError) as error:
            sender.send_frame({"value": 1}, fds)
        assert error.value.code == "unsupported_descriptor"
        for fd in fds:
            os.fstat(fd)
    finally:
        close_fds(fds)
        sender.close_pending()
        left.close()
        right.close()


def test_disconnect_with_pending_descriptor_is_cleaned_up() -> None:
    left, right = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    receiver = JsonlConnection(right)
    memfd = os.memfd_create("pending", flags=os.MFD_CLOEXEC)
    baseline = fd_count()
    try:
        send_raw_with_fds(left, b'{"partial":', [memfd])
        left.close()
        with pytest.raises(EOFError):
            receiver.recv_frame()
        # Left socket closed (-1); sender memfd and right socket remain; the
        # received descriptor dup was closed on EOF.
        assert fd_count() == baseline - 1
        os.fstat(memfd)
    finally:
        os.close(memfd)
        right.close()


def test_same_uid_allowed_and_other_uid_rejected() -> None:
    left, _right = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        credentials = verify_same_uid(left)
        assert credentials.uid == os.getuid()
        assert credentials.pid == os.getpid()
        with pytest.raises(ProtocolError) as error:
            verify_same_uid(left, os.getuid() + 1)
        assert error.value.code == "unauthorized_peer"
        assert error.value.fatal
    finally:
        left.close()
        _right.close()


def test_agent_facing_approval_has_no_wire_channel() -> None:
    from skynet_agent.protocol import OPS

    assert "confirmation.approve" not in OPS
    assert "action.approve" not in OPS
