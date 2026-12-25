"""Durable agent audit log and daemon-journal replay tests."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path
from typing import Any

import pytest

from skynet_agent.audit import (
    AgentAudit,
    AuditError,
    InDoubtError,
    load_daemon_records,
    redact_text,
    redact_value,
    resolve_audit_path,
    resolve_journal_dir,
)

SECRET_TEXT = "sk-live-fixture-secret-0123456789"
PRIVATE_KEY_TEXT = "-----BEGIN PRIVATE KEY-----\nfixture-key-material\n-----END PRIVATE KEY-----"


def _write_lines(path: Path, lines: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.write_text(
        "".join(json.dumps(line, sort_keys=True) + "\n" for line in lines),
        encoding="utf-8",
    )
    path.chmod(0o600)


def _journal_record(
    *,
    epoch: str,
    seq: int,
    kind: str,
    session_id: str | None = "sess_" + "a" * 32,
    data: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "v": 1,
        "daemon_boot_epoch": epoch,
        "session_id": session_id,
        "seq": seq,
        "monotonic_ms": seq * 10,
        "ts_ms": 1_766_000_000_000 + seq,
        "kind": kind,
        "data": data or {},
    }


def _audit_records(audit: AgentAudit) -> list[dict[str, Any]]:
    return [
        json.loads(line)
        for line in audit.path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def test_resolve_paths_default_and_overridden_state_home(tmp_path: Path) -> None:
    home = tmp_path / "home"
    xdg = tmp_path / "xdg-state"
    assert resolve_audit_path(home=home) == home / ".local" / "state" / "skynet" / "audit.jsonl"
    assert resolve_audit_path(home=home, xdg_state_home=xdg) == (xdg / "skynet" / "audit.jsonl")
    assert resolve_journal_dir(home=home) == (
        home / ".local" / "state" / "skynet" / "daemon-journal"
    )
    assert resolve_journal_dir(xdg_state_home=xdg, home=home) == (xdg / "skynet" / "daemon-journal")

    state_dir = tmp_path / "systemd-state" / "skynet" / "daemon-journal"
    resolved = resolve_journal_dir(state_directory=state_dir, xdg_state_home=xdg, home=home)
    assert resolved == state_dir
    assert resolved.is_relative_to(state_dir)


def test_audit_paths_permissions_are_private(tmp_path: Path) -> None:
    path = tmp_path / "home" / ".local" / "state" / "skynet" / "audit.jsonl"
    audit = AgentAudit(path=path, journal_dir=tmp_path / "journal")
    audit.before_propose(
        session_id="sess_" + "b" * 32,
        action_id="a1",
        action={"action": "wait", "effect": "unknown"},
        target={"kind": "window", "address": "0xabc", "observation_seq": 1},
    )
    assert audit.path == path
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_before_propose_durably_appends_redacted_record_before_next_action(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fsync_calls: list[int] = []
    real_fsync = os.fsync

    def tracking_fsync(fd: int) -> None:
        fsync_calls.append(fd)
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", tracking_fsync)
    audit = AgentAudit(path=tmp_path / "audit.jsonl", journal_dir=tmp_path / "journal")
    record = audit.before_propose(
        session_id="sess_" + "c" * 32,
        action_id="a-secret",
        action={
            "action": "type",
            "effect": "unknown",
            "text": SECRET_TEXT,
            "parameters": {"command": PRIVATE_KEY_TEXT, "recipient": "user@example.invalid"},
        },
        target={"kind": "window", "address": "0xabc", "observation_seq": 7},
        daemon_boot_epoch="boot_" + "1" * 32,
        daemon_seq=4,
    )
    assert fsync_calls, "before_propose must fsync the audit record"
    raw = (tmp_path / "audit.jsonl").read_text(encoding="utf-8")
    assert SECRET_TEXT not in raw
    assert PRIVATE_KEY_TEXT not in raw
    assert "fixture-key-material" not in raw
    assert "user@example.invalid" not in raw
    assert record["kind"] == "action.intent"
    assert record["action_id"] == "a-secret"
    assert record["summary"]["text"]["type"] == "redacted"
    assert record["summary"]["text"]["chars"] == len(SECRET_TEXT)
    assert record["summary"]["text"]["sha256_prefix"] == redact_text(SECRET_TEXT)["sha256_prefix"]
    assert record["daemon_boot_epoch"] == "boot_" + "1" * 32
    assert record["daemon_seq"] == 4
    # The record is readable immediately after the call returns.
    lines = _audit_records(audit)
    assert len(lines) == 1 and lines[0]["action_id"] == "a-secret"


def test_redaction_helpers_never_return_secret_content() -> None:
    text = redact_text(SECRET_TEXT)
    assert text["type"] == "redacted"
    assert text["chars"] == len(SECRET_TEXT)
    assert len(text["sha256_prefix"]) >= 8
    value = redact_value(
        {
            "action": "type",
            "text": SECRET_TEXT,
            "nested": {"command": PRIVATE_KEY_TEXT, "ok": True},
            "numbers": [1, 2],
        }
    )
    dumped = json.dumps(value, sort_keys=True)
    assert SECRET_TEXT not in dumped
    assert "fixture-key-material" not in dumped
    assert value["action"] == "type"
    assert value["text"]["type"] == "redacted"
    assert value["numbers"] == [1, 2]


def test_append_event_redacts_secrets_and_after_result_is_safe(tmp_path: Path) -> None:
    audit = AgentAudit(path=tmp_path / "audit.jsonl", journal_dir=tmp_path / "journal")
    audit.append_event(
        "error",
        session_id="sess_" + "d" * 32,
        error_code="schema_invalid",
        text=SECRET_TEXT,
        action_id="a2",
    )
    audit.after_result(
        session_id="sess_" + "d" * 32,
        action_id="a2",
        ok=False,
        decision="deny",
        error_code="policy_denied",
    )
    raw = (tmp_path / "audit.jsonl").read_text(encoding="utf-8")
    assert SECRET_TEXT not in raw
    assert PRIVATE_KEY_TEXT not in raw
    records = _audit_records(audit)
    assert records[0]["kind"] == "error"
    assert records[0]["text"]["type"] == "redacted"
    assert records[1]["kind"] == "action.result"
    assert records[1]["ok"] is False


def test_replay_detects_sequence_gap_records_in_doubt_and_blocks_actions(
    tmp_path: Path,
) -> None:
    journal_dir = tmp_path / "journal"
    epoch = "boot_" + "2" * 32
    _write_lines(
        journal_dir / "journal.jsonl",
        [
            _journal_record(epoch=epoch, seq=1, kind="daemon.started", session_id=None),
            _journal_record(
                epoch=epoch,
                seq=2,
                kind="action.dispatch",
                data={
                    "action_id": "a-gap",
                    "target": {"kind": "window", "address": "0xabc", "observation_seq": 7},
                },
            ),
            # seq 3 is missing: an unrecoverable gap.
            _journal_record(
                epoch=epoch,
                seq=4,
                kind="action.result",
                data={
                    "action_id": "a-gap",
                    "ok": True,
                    "target": {"kind": "window", "address": "0xabc", "observation_seq": 7},
                },
            ),
        ],
    )
    audit = AgentAudit(path=tmp_path / "audit.jsonl", journal_dir=journal_dir)
    outcome = audit.replay()
    assert outcome.blocked is True
    assert outcome.records_read == 3
    assert outcome.last_seq_by_epoch[epoch] == 4
    assert len(outcome.in_doubt) == 1
    doubt = outcome.in_doubt[0]
    assert doubt.reason == "sequence_gap"
    assert doubt.action_id == "a-gap"
    assert doubt.daemon_boot_epoch == epoch
    assert audit.is_blocked is True

    records = _audit_records(audit)
    in_doubt = [record for record in records if record["kind"] == "in_doubt"]
    assert len(in_doubt) == 1
    assert in_doubt[0]["status"] == "in_doubt"
    assert in_doubt[0]["action_id"] == "a-gap"
    assert in_doubt[0]["target"]["address"] == "0xabc"
    assert in_doubt[0].get("ok") is not True

    # Blocked pending user review; no new action intent may be written.
    with pytest.raises(InDoubtError):
        audit.before_propose(
            session_id="sess_" + "e" * 32,
            action_id="a-blocked",
            action={"action": "wait", "effect": "unknown"},
            target={"kind": "window", "address": "0xabc", "observation_seq": 7},
        )
    assert not [r for r in _audit_records(audit) if r.get("action_id") == "a-blocked"]

    # Explicit user review clears the block.
    audit.resolve_in_doubt("user reviewed the gap")
    assert audit.is_blocked is False
    audit.before_propose(
        session_id="sess_" + "e" * 32,
        action_id="a-after-review",
        action={"action": "wait", "effect": "unknown"},
        target={"kind": "window", "address": "0xabc", "observation_seq": 7},
    )


def test_forced_kill_replay_records_unresolved_dispatch_in_doubt_across_epochs(
    tmp_path: Path,
) -> None:
    journal_dir = tmp_path / "journal"
    old_epoch = "boot_" + "3" * 32
    new_epoch = "boot_" + "4" * 32
    _write_lines(
        journal_dir / "journal.jsonl.1",
        [
            _journal_record(epoch=old_epoch, seq=1, kind="daemon.started", session_id=None),
            _journal_record(
                epoch=old_epoch,
                seq=2,
                kind="action.dispatch",
                data={
                    "action_id": "a-killed",
                    "action": "click",
                    "target": {"kind": "window", "address": "0xdead", "observation_seq": 9},
                },
            ),
            # The daemon was SIGKILLed after dispatch but before action.result.
        ],
    )
    _write_lines(
        journal_dir / "journal.jsonl",
        [
            _journal_record(epoch=new_epoch, seq=1, kind="daemon.started", session_id=None),
            _journal_record(
                epoch=new_epoch,
                seq=2,
                kind="action.in_doubt",
                data={
                    "action_id": "a-killed",
                    "previous_boot_epoch": old_epoch,
                    "target": {"kind": "window", "address": "0xdead", "observation_seq": 9},
                    "reason": "unknown_outcome",
                },
            ),
        ],
    )
    audit = AgentAudit(path=tmp_path / "audit.jsonl", journal_dir=journal_dir)
    outcome = audit.replay()
    assert outcome.blocked is True
    assert outcome.epochs_seen == (old_epoch, new_epoch)
    assert outcome.last_seq_by_epoch == {old_epoch: 2, new_epoch: 2}
    reasons = {(item.daemon_boot_epoch, item.action_id, item.reason) for item in outcome.in_doubt}
    assert (old_epoch, "a-killed", "unknown_outcome") in reasons
    records = [r for r in _audit_records(audit) if r["kind"] == "in_doubt"]
    assert len(records) == 1
    assert records[0]["daemon_boot_epoch"] == old_epoch
    assert records[0]["action_id"] == "a-killed"
    assert records[0]["target"] == {
        "kind": "window",
        "address": "0xdead",
        "observation_seq": 9,
    }
    assert records[0]["status"] == "in_doubt"
    assert records[0].get("presented_as_success") is not True
    # Replaying again is idempotent and still blocked.
    second = audit.replay()
    assert second.blocked is True
    assert len([r for r in _audit_records(audit) if r["kind"] == "in_doubt"]) == 1


def test_replay_accepts_contiguous_journal_and_tracks_repeated_restarts(
    tmp_path: Path,
) -> None:
    journal_dir = tmp_path / "journal"
    epochs = ["boot_" + str(i) * 32 for i in range(1, 4)]
    records: list[dict[str, Any]] = []
    for epoch in epochs:
        records.extend(
            [
                _journal_record(epoch=epoch, seq=1, kind="daemon.started", session_id=None),
                _journal_record(epoch=epoch, seq=2, kind="session.started"),
                _journal_record(
                    epoch=epoch,
                    seq=3,
                    kind="action.dispatch",
                    data={
                        "action_id": f"a-{epoch[-1]}",
                        "target": {
                            "kind": "monitor",
                            "connector": "HEADLESS-1",
                            "observation_seq": 2,
                        },
                    },
                ),
                _journal_record(
                    epoch=epoch,
                    seq=4,
                    kind="action.result",
                    data={
                        "action_id": f"a-{epoch[-1]}",
                        "target": {
                            "kind": "monitor",
                            "connector": "HEADLESS-1",
                            "observation_seq": 2,
                        },
                        "ok": True,
                    },
                ),
            ]
        )
    _write_lines(journal_dir / "journal.jsonl", records)
    audit = AgentAudit(path=tmp_path / "audit.jsonl", journal_dir=journal_dir)
    outcome = audit.replay()
    assert outcome.blocked is False
    assert outcome.epochs_seen == tuple(epochs)
    assert outcome.last_seq_by_epoch == {epoch: 4 for epoch in epochs}
    assert outcome.records_read == 12
    assert audit.is_blocked is False
    replay_records = [r for r in _audit_records(audit) if r["kind"] == "daemon.replayed"]
    assert len(replay_records) == 1
    assert replay_records[0]["epochs_seen"] == epochs
    # A later replay with no new journal records remains unblocked and does not
    # duplicate the replay marker.
    again = audit.replay()
    assert again.blocked is False
    assert len([r for r in _audit_records(audit) if r["kind"] == "daemon.replayed"]) == 1


def test_resolved_in_doubt_stays_unblocked_across_replay_and_restart(tmp_path: Path) -> None:
    journal_dir = tmp_path / "journal"
    epoch = "boot_" + "6" * 32
    _write_lines(
        journal_dir / "journal.jsonl",
        [
            _journal_record(epoch=epoch, seq=1, kind="daemon.started", session_id=None),
            _journal_record(
                epoch=epoch,
                seq=2,
                kind="action.dispatch",
                data={
                    "action_id": "a-resolve",
                    "target": {"kind": "window", "address": "0xabc", "observation_seq": 7},
                },
            ),
        ],
    )
    path = tmp_path / "audit.jsonl"
    audit = AgentAudit(path=path, journal_dir=journal_dir)
    assert audit.is_blocked is True
    outcome = audit.replay()
    assert outcome.blocked is True
    assert [item.action_id for item in outcome.in_doubt] == ["a-resolve"]
    audit.resolve_in_doubt("user reviewed the unknown outcome")
    assert audit.is_blocked is False
    after_resolve = audit.replay()
    assert after_resolve.blocked is False
    assert after_resolve.in_doubt == ()
    # A fresh agent instance replaying the same journal remains unblocked and
    # does not duplicate in_doubt records after explicit review.
    restarted = AgentAudit(path=path, journal_dir=journal_dir)
    assert restarted.is_blocked is False
    restarted_outcome = restarted.replay()
    assert restarted_outcome.blocked is False
    assert restarted_outcome.in_doubt == ()
    records = _audit_records(restarted)
    assert len([r for r in records if r["kind"] == "in_doubt"]) == 1
    assert len([r for r in records if r["kind"] == "in_doubt.resolved"]) == 1


def test_load_daemon_records_reads_rotated_and_current_files_in_order(tmp_path: Path) -> None:
    journal_dir = tmp_path / "journal"
    epoch = "boot_" + "5" * 32
    _write_lines(
        journal_dir / "journal.jsonl.1",
        [
            _journal_record(epoch=epoch, seq=1, kind="daemon.started", session_id=None),
            _journal_record(epoch=epoch, seq=2, kind="session.started"),
        ],
    )
    _write_lines(
        journal_dir / "journal.jsonl",
        [
            _journal_record(epoch=epoch, seq=3, kind="session.ended"),
            # A crash-truncated final line is ignored rather than parsed as a record.
            {"v": 1, "daemon_boot_epoch": epoch, "seq": 4},
        ],
    )
    with (journal_dir / "journal.jsonl").open("a", encoding="utf-8") as handle:
        handle.write('{"v":1,"truncated":')
    records = load_daemon_records(journal_dir)
    assert [record["seq"] for record in records] == [1, 2, 3]


def test_masked_daemon_journal_preserves_agent_intent_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    journal = tmp_path / "daemon-journal"
    read_text = Path.read_text

    def confined_read(path: Path, *args: Any, **kwargs: Any) -> str:
        if path.parent == journal:
            raise PermissionError(path)
        return read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", confined_read)
    path = tmp_path / "audit.jsonl"
    audit = AgentAudit(path, journal)
    assert not audit.is_blocked
    audit.before_propose(
        session_id="sess_" + "a" * 32,
        action_id="unacknowledged",
        action={"action": "type", "text": "hello"},
        target={"kind": "window", "address": "0xabc", "observation_seq": 1},
    )
    restarted = AgentAudit(path, journal)
    assert restarted.is_blocked
    assert any(
        entry["kind"] == "in_doubt" and entry["action_id"] == "unacknowledged"
        for entry in _audit_records(restarted)
    )

    journal.mkdir()
    with pytest.raises(PermissionError):
        restarted.replay()


def test_masked_daemon_journal_ignores_prior_daemon_cursor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    journal = tmp_path / "daemon-journal"
    _write_lines(
        journal / "journal.jsonl",
        [
            _journal_record(epoch="boot_" + "a" * 32, seq=1, kind="daemon.started"),
            _journal_record(epoch="boot_" + "a" * 32, seq=2, kind="stop"),
            _journal_record(epoch="boot_" + "a" * 32, seq=3, kind="daemon.stopping"),
        ],
    )
    path = tmp_path / "audit.jsonl"
    # Initial unmasked replay records daemon.replayed cursor (like pre-b2949b8 installs).
    initial = AgentAudit(path, journal)
    assert not initial.is_blocked

    # Now simulate systemd InaccessiblePaths masking the daemon journal.
    masked = tmp_path / "masked-daemon-journal"
    read_text = Path.read_text

    def confined_read(target: Path, *args: Any, **kwargs: Any) -> str:
        if target.parent == masked:
            raise PermissionError(target)
        return read_text(target, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", confined_read)
    restarted = AgentAudit(path, masked)
    assert not restarted.is_blocked
    assert restarted.replay().in_doubt == ()


def test_resolve_journal_dir_handles_systemd_skynet_state_directory(tmp_path: Path) -> None:
    import unittest.mock

    skynet_dir = tmp_path / "systemd-state" / "skynet"
    daemon_journal = skynet_dir / "daemon-journal"

    resolved_root = resolve_journal_dir(state_directory=skynet_dir)
    assert resolved_root == daemon_journal
    assert resolved_root.is_relative_to(skynet_dir)

    resolved_direct = resolve_journal_dir(state_directory=daemon_journal)
    assert resolved_direct == daemon_journal

    with unittest.mock.patch.dict(
        "os.environ",
        {"STATE_DIRECTORY": f"{skynet_dir}:{daemon_journal}"},
        clear=True,
    ):
        assert resolve_journal_dir() == daemon_journal


def test_replay_sequence_gaps_and_dispatches_preserve_distinct_seq_keys(tmp_path: Path) -> None:
    journal_dir = tmp_path / "daemon-journal"
    journal_dir.mkdir(parents=True)
    journal_path = journal_dir / "journal.jsonl"
    audit = AgentAudit(tmp_path / "audit.jsonl")

    initial_records = [
        {
            "v": 1,
            "daemon_boot_epoch": "boot-gap",
            "session_id": None,
            "seq": 1,
            "monotonic_ms": 1,
            "ts_ms": 1,
            "kind": "daemon.start",
            "data": {},
        },
        {
            "v": 1,
            "daemon_boot_epoch": "boot-gap",
            "session_id": None,
            "seq": 3,
            "monotonic_ms": 2,
            "ts_ms": 2,
            "kind": "session.start",
            "data": {},
        },
    ]
    journal_path.write_text(
        "\n".join(json.dumps(item) for item in initial_records) + "\n",
        encoding="utf-8",
    )

    first = audit.replay(journal_dir)
    assert first.blocked is True
    gap_doubts = [item for item in first.in_doubt if item.reason == "sequence_gap"]
    assert len(gap_doubts) == 1
    first_gap_seq = gap_doubts[0].seq
    assert first_gap_seq is not None

    resolved = audit.resolve_in_doubt("reviewed first gap")
    assert resolved["resolves"][0]["daemon_seq"] == first_gap_seq
    assert audit.replay(journal_dir).blocked is False

    later_record = {
        "v": 1,
        "daemon_boot_epoch": "boot-gap",
        "session_id": "sess-1",
        "seq": 5,
        "monotonic_ms": 3,
        "ts_ms": 3,
        "kind": "action.dispatch",
        "data": {"action_id": "act-1"},
    }
    with journal_path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(later_record) + "\n")

    second = audit.replay(journal_dir)
    assert second.blocked is True
    second_gaps = [item for item in second.in_doubt if item.reason == "sequence_gap"]
    assert len(second_gaps) == 1
    assert second_gaps[0].seq is not None
    assert second_gaps[0].seq != first_gap_seq
    unknowns = [item for item in second.in_doubt if item.reason == "unknown_outcome"]
    assert len(unknowns) == 1
    assert unknowns[0].seq == 5


def test_replay_rotated_journal_starts_expected_at_first_retained_seq(tmp_path: Path) -> None:
    journal_dir = tmp_path / "rotated-journal"
    epoch_ok = "boot_" + "a" * 32
    epoch_gap = "boot_" + "b" * 32
    _write_lines(
        journal_dir / "journal.jsonl",
        [
            _journal_record(epoch=epoch_ok, seq=5000, kind="daemon.started", session_id=None),
            _journal_record(epoch=epoch_ok, seq=5001, kind="session.start", session_id="sess-1"),
        ],
    )
    audit = AgentAudit(path=tmp_path / "audit-ok.jsonl", journal_dir=journal_dir)
    ok_outcome = audit.replay()
    assert ok_outcome.blocked is False
    assert ok_outcome.in_doubt == ()
    assert ok_outcome.last_seq_by_epoch[epoch_ok] == 5001

    _write_lines(
        journal_dir / "journal.jsonl",
        [
            _journal_record(epoch=epoch_gap, seq=5000, kind="daemon.started", session_id=None),
            _journal_record(epoch=epoch_gap, seq=5002, kind="session.start", session_id="sess-2"),
        ],
    )
    audit_gap = AgentAudit(path=tmp_path / "audit-gap.jsonl", journal_dir=journal_dir)
    gap_outcome = audit_gap.replay()
    assert gap_outcome.blocked is True
    assert len(gap_outcome.in_doubt) == 1
    assert gap_outcome.in_doubt[0].reason == "sequence_gap"
    assert gap_outcome.in_doubt[0].seq == 5002


def test_rotation_retains_only_private_redacted_events(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from skynet_agent import audit as module

    monkeypatch.setattr(module, "MAX_AUDIT_BYTES", 1024)
    path = tmp_path / "audit.jsonl"
    audit = AgentAudit(path, tmp_path / "journal")
    for _ in range(8):
        audit.append_event(
            "fixture",
            session_id="ghp_fixture-session",
            password="fixture-passphrase",
            parameters={"input": "fixture-private-value"},
            message='token = "fixture secret"',
            text="-----BEGIN PRIVATE KEY-----\nfixture-key",
        )
    for generation in (path, path.with_name("audit.jsonl.1")):
        assert stat.S_IMODE(generation.stat().st_mode) == 0o600
        assert 0 < generation.stat().st_size <= 1024
        for line in generation.read_text().splitlines():
            assert json.loads(line)["password"]["type"] == "redacted"
            for marker in (
                "ghp_fixture-session",
                "fixture-passphrase",
                "fixture-private-value",
                "fixture secret",
                "fixture-key",
            ):
                assert marker not in line


def test_live_agent_blocks_new_dispatch_after_rotation_and_restart(tmp_path: Path) -> None:
    journal = tmp_path / "daemon-journal"
    path = tmp_path / "audit.jsonl"
    audit = AgentAudit(path, journal)
    audit.before_propose(
        session_id="one", action_id="a", action={"label": "private label"}, target={}
    )
    assert "private label" not in path.read_text()
    with path.open("ab") as stream:
        stream.write(b'{"torn":')
    doubt = _journal_record(
        epoch="boot-b",
        seq=2,
        kind="action.in_doubt",
        session_id="one",
        data={
            "action_id": "a",
            "previous_boot_epoch": "boot-a",
            "dispatch_seq": 12,
            "target": {"address": "0xabc"},
        },
    )
    _write_lines(
        journal / "journal.jsonl",
        [
            _journal_record(
                epoch="boot-c",
                seq=54,
                kind="journal.checkpoint",
                session_id=None,
                data={"session": None, "pending": [], "doubts": [doubt]},
            )
        ],
    )
    with pytest.raises(InDoubtError):
        audit.before_propose(session_id="two", action_id="b", action={}, target={})
    recovered = _audit_records(audit)[-1]
    assert recovered["kind"] == "in_doubt"
    assert recovered["daemon_boot_epoch"] == "boot-a"
    assert recovered["daemon_seq"] == 12
    assert recovered["target"] == {"address": "0xabc"}
    restarted = AgentAudit(path, journal)
    assert restarted.is_blocked
    restarted.resolve_in_doubt("reviewed")
    assert not AgentAudit(path, journal).is_blocked


@pytest.mark.parametrize("dispatch_seq", [None, 999])
def test_result_cannot_clear_unrelated_dispatch(tmp_path: Path, dispatch_seq: int | None) -> None:
    journal = tmp_path / "daemon-journal"
    _write_lines(
        journal / "journal.jsonl",
        [
            _journal_record(epoch="a", seq=1, kind="action.dispatch", data={"action_id": "a"}),
            _journal_record(
                epoch="a",
                seq=2,
                kind="action.result",
                data={"action_id": "a", "dispatch_seq": dispatch_seq, "ok": True},
            ),
        ],
    )
    audit = AgentAudit(tmp_path / "audit.jsonl", journal)
    assert audit.is_blocked
    assert audit.replay().in_doubt[0].seq == 1


@pytest.mark.parametrize(
    "epochs", [[("a", 4)], [("b", 1)], [("a", 1), ("b", 1), ("a", 2)], [("a", 1), ("b", 3)], []]
)
def test_replay_detects_lost_or_reordered_epochs(
    tmp_path: Path, epochs: list[tuple[str, int]]
) -> None:
    journal = tmp_path / "daemon-journal"
    path = journal / "journal.jsonl"
    _write_lines(path, [_journal_record(epoch="a", seq=1, kind="daemon.started")])
    audit = AgentAudit(tmp_path / "audit.jsonl", journal)
    assert not audit.is_blocked
    _write_lines(
        path,
        [_journal_record(epoch=epoch, seq=seq, kind="daemon.started") for epoch, seq in epochs],
    )
    with pytest.raises(InDoubtError):
        audit.before_propose(session_id="one", action_id="blocked", action={}, target={})
    assert audit.replay().in_doubt[0].reason in {"epoch_gap", "sequence_gap"}


@pytest.mark.parametrize("received", [False, True])
def test_lost_reply_requires_a_fresh_matched_dispatch(tmp_path: Path, received: bool) -> None:
    journal = tmp_path / "journal"
    path = tmp_path / "audit.jsonl"
    records = [_journal_record(epoch="boot", seq=1, kind="daemon.started")]

    def complete(seq: int) -> None:
        records.extend(
            [
                _journal_record(
                    epoch="boot",
                    seq=seq,
                    kind="action.dispatch",
                    session_id="s",
                    data={"action_id": "same"},
                ),
                _journal_record(
                    epoch="boot",
                    seq=seq + 1,
                    kind="action.result",
                    session_id="s",
                    data={"action_id": "same", "dispatch_seq": seq, "ok": True},
                ),
            ]
        )
        _write_lines(journal / "journal.jsonl", records)

    complete(2)
    audit = AgentAudit(path, journal)
    audit.before_propose(session_id="s", action_id="same", action={}, target={"kind": "window"})
    if received:
        complete(4)
    restarted = AgentAudit(path, journal)
    assert restarted.is_blocked is not received
    assert AgentAudit(path, journal).is_blocked is not received
    if received:
        outcomes = [item for item in _audit_records(audit) if item["kind"] == "action.result"]
        assert len(outcomes) == 1 and outcomes[0]["daemon_seq"] == 5 and outcomes[0]["ok"]
    else:
        assert _audit_records(audit)[-1]["reason"] == "missing_receipt"
        restarted.resolve_in_doubt("reviewed")
        assert not AgentAudit(path, journal).is_blocked


@pytest.mark.parametrize("source", ["journal.jsonl", "audit.jsonl"])
def test_corrupt_committed_record_blocks_replay(tmp_path: Path, source: str) -> None:
    (tmp_path / source).write_bytes(b'{"invalid":\n')
    with pytest.raises(AuditError):
        AgentAudit(tmp_path / "audit.jsonl", tmp_path)


def test_desktop_resolve_in_doubt_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from skynet_agent.cli import main

    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    monkeypatch.delenv("STATE_DIRECTORY", raising=False)
    audit = AgentAudit()
    audit.append_event("in_doubt", reason="unknown_outcome", action_id="lost")
    assert audit.replay().blocked
    for args in [[], ["--note", "  "]]:
        with pytest.raises(SystemExit) as exc:
            main(["resolve-in-doubt", *args])
        assert exc.value.code == 2
        assert audit.replay().blocked
    note = "Checked the workspace manually"
    assert main(["resolve-in-doubt", "--note", note]) == 0
    output = capsys.readouterr().out
    assert note not in output
    receipt = json.loads(output)
    assert receipt == _audit_records(audit)[-1]
    assert receipt["kind"] == "in_doubt.resolved"
    assert receipt["note"] == redact_text(note)
    assert not audit.replay().blocked
