"""Agent-owned durable audit log and daemon journal replay.

This module is the Python agent's sole audit writer. The daemon writes only a
small redacted recovery journal; the agent appends its audit record before
proposing the next action and reconciles the daemon journal after restarts.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .redact import SecretDetector

AUDIT_VERSION = 1
MAX_AUDIT_BYTES = 4 * 1024 * 1024
JOURNAL_FILES = ("journal.jsonl.1", "journal.jsonl")
SENSITIVE_KEYS = frozenset(
    {
        "audio",
        "api_key",
        "authorization",
        "argv",
        "instruction",
        "history",
        "image_base64",
        "frame",
        "pixels",
        "label",
        "recovery_token_hash",
        "prompt",
        "command",
        "credentials",
        "private_key",
        "parameters",
        "password",
        "recovery_token",
        "secret",
        "secrets",
        "text",
        "title",
        "token",
        "transcript",
        "typed_text",
        "utf8_command_with_enter",
    }
)
_SECRET_MARKERS = (
    "sk-",
    "ghp_",
    "-----begin",
    "password=",
    "api_key=",
    "bearer ",
)
_SAFE_TARGET_KEYS = ("kind", "address", "connector", "observation_seq")
_ANSI_OR_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


class AuditError(Exception):
    """Base error for audit persistence and replay failures."""


class InDoubtError(AuditError):
    """Raised when an unresolved journal gap blocks further agent action."""


@dataclass(frozen=True)
class InDoubt:
    daemon_boot_epoch: str | None
    session_id: str | None
    seq: int | None
    action_id: str | None
    target: Mapping[str, Any] | None
    reason: str
    intent_ts: str | None = None


@dataclass(frozen=True)
class ReplayOutcome:
    blocked: bool
    in_doubt: tuple[InDoubt, ...]
    epochs_seen: tuple[str, ...]
    last_seq_by_epoch: Mapping[str, int]
    records_read: int


def _env_path(name: str) -> Path | None:
    value = os.environ.get(name, "").strip()
    if not value:
        return None
    return Path(value)


def resolve_audit_path(
    *,
    home: Path | None = None,
    xdg_state_home: Path | None = None,
) -> Path:
    """Resolve ``audit.jsonl`` under the state home.

    Explicit arguments override the environment. With no arguments the
    environment's ``XDG_STATE_HOME`` (or ``$HOME/.local/state``) is used.
    """

    if xdg_state_home is None and home is None:
        xdg_state_home = _env_path("XDG_STATE_HOME")
        home = _env_path("HOME")
    if home is None:
        home = Path.home()
    base = xdg_state_home if xdg_state_home is not None else home / ".local" / "state"
    return base / "skynet" / "audit.jsonl"


def _normalize_state_directory(state_directory: Path) -> Path:
    if (
        state_directory.name == "daemon-journal"
        or (state_directory / "journal.jsonl").exists()
        or (state_directory / "journal.jsonl.1").exists()
    ):
        return state_directory
    if state_directory.name == "skynet" or (state_directory / "daemon-journal").is_dir():
        return state_directory / "daemon-journal"
    if (state_directory / "skynet" / "daemon-journal").is_dir():
        return state_directory / "skynet" / "daemon-journal"
    return state_directory


def resolve_journal_dir(
    *,
    state_directory: Path | None = None,
    xdg_state_home: Path | None = None,
    home: Path | None = None,
) -> Path:
    """Resolve the daemon's recovery journal directory.

    Mirrors the Rust daemon: an explicit/systemd ``STATE_DIRECTORY`` is used
    directly (preferring a ``daemon-journal`` entry when multiple are listed,
    and normalizing the ``skynet`` state root to ``skynet/daemon-journal``),
    otherwise ``$XDG_STATE_HOME/skynet/daemon-journal`` or
    ``$HOME/.local/state/skynet/daemon-journal``.
    """

    if state_directory is None and xdg_state_home is None and home is None:
        raw_state_dir = os.environ.get("STATE_DIRECTORY", "").strip()
        if raw_state_dir:
            parts = [Path(part.strip()) for part in raw_state_dir.split(":") if part.strip()]
            if parts:
                preferred = next((part for part in parts if part.name == "daemon-journal"), None)
                state_directory = preferred if preferred is not None else parts[0]
        if state_directory is None:
            xdg_state_home = _env_path("XDG_STATE_HOME")
            home = _env_path("HOME")
    if state_directory is not None:
        return _normalize_state_directory(state_directory)
    if home is None and xdg_state_home is None:
        home = Path.home()
    if xdg_state_home is not None:
        base = xdg_state_home
    else:
        assert home is not None
        base = home / ".local" / "state"
    return base / "skynet" / "daemon-journal"


def redact_text(text: str) -> dict[str, Any]:
    """Return the only log-safe representation of typed or free-form text."""

    encoded = text.encode("utf-8", errors="replace")
    return {
        "type": "redacted",
        "chars": len(text),
        "sha256_prefix": hashlib.sha256(encoded).hexdigest()[:16],
    }


def _looks_secret(value: str) -> bool:
    normalized = value.lower()
    return (
        any(marker in normalized for marker in _SECRET_MARKERS)
        or SecretDetector().classify(value) == "deny"
    )


def _redact_mapping(value: Mapping[str, Any]) -> dict[str, Any]:
    redacted: dict[str, Any] = {}
    for key, entry in value.items():
        key_text = str(key)
        if _looks_secret(key_text):
            continue
        if key_text.lower() in SENSITIVE_KEYS:
            if isinstance(entry, str):
                redacted[key_text] = redact_text(entry)
            elif isinstance(entry, Mapping):
                redacted[key_text] = {
                    "type": "redacted",
                    "field_count": len(entry),
                }
            elif isinstance(entry, list):
                redacted[key_text] = {
                    "type": "redacted",
                    "items": len(entry),
                }
            elif entry is None:
                redacted[key_text] = None
            else:
                redacted[key_text] = {"type": "redacted"}
            continue
        redacted[key_text] = redact_value(entry)
    return redacted


def redact_value(value: Any) -> Any:
    """Recursively remove secret-bearing text and sensitive values."""

    if isinstance(value, str):
        if _looks_secret(value):
            return redact_text(value)
        cleaned = _ANSI_OR_CONTROL.sub("", value)
        if len(cleaned) > 240:
            return cleaned[:240] + "…"
        return cleaned
    if isinstance(value, Mapping):
        return _redact_mapping(value)
    if isinstance(value, (list, tuple)):
        return [redact_value(item) for item in value]
    return value


def _safe_target(target: Mapping[str, Any] | None) -> dict[str, Any] | None:
    if target is None:
        return None
    safe: dict[str, Any] = {}
    for key in _SAFE_TARGET_KEYS:
        if key in target:
            safe[key] = redact_value(target[key])
    return safe


def load_daemon_records(journal_dir: Path, *, strict: bool = False) -> list[dict[str, Any]]:
    """Read rotated and current daemon journal files in replay order.

    A crash can leave an incomplete trailing line or partial object; such
    entries are ignored here rather than treated as valid records.
    """

    records: list[dict[str, Any]] = []
    for name in JOURNAL_FILES:
        path = journal_dir / name
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except FileNotFoundError:
            continue
        for raw_line in text.split("\n")[:-1]:
            line = raw_line.strip()
            if not line:
                continue
            try:
                value = json.loads(line)
            except json.JSONDecodeError:
                value = None
            if not (
                isinstance(value, dict)
                and value.get("v") == 1
                and isinstance(value.get("daemon_boot_epoch"), str)
                and type(value.get("seq")) is int
                and value["seq"] > 0
                and isinstance(value.get("kind"), str)
                and isinstance(value.get("data", {}), dict)
            ):
                if strict:
                    raise AuditError("invalid committed daemon journal record")
                continue
            value.setdefault("session_id", None)
            value.setdefault("data", {})
            records.append(value)
    return records


def _previous(path: Path) -> Path:
    return path.with_name(path.name + ".1")


def load_audit_records(path: Path) -> list[dict[str, Any]]:
    """Read committed, redacted records in rotation order."""
    return _read_audit(_previous(path)) + _read_audit(path)


def _read_audit(path: Path) -> list[dict[str, Any]]:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except FileNotFoundError:
        return []
    with os.fdopen(fd, encoding="utf-8", errors="replace") as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.geteuid():
            raise AuditError("audit file must be a private regular file")
        text = stream.read()
    records: list[dict[str, Any]] = []
    for raw_line in text.split("\n")[:-1]:
        line = raw_line.strip()
        if not line:
            continue
        try:
            value = json.loads(line)
        except json.JSONDecodeError as exc:
            raise AuditError("invalid committed audit record") from exc
        if not isinstance(value, dict) or not isinstance(value.get("kind"), str):
            raise AuditError("invalid committed audit record")
        records.append(value)
    return records


@dataclass(frozen=True)
class AuditEvent:
    kind: str
    fields: Mapping[str, Any]
    monotonic_ns: int

    def record(self) -> dict[str, Any]:
        return {
            **_redact_mapping(self.fields),
            "v": AUDIT_VERSION,
            "kind": redact_value(self.kind),
            "ts": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
            "monotonic_ns": self.monotonic_ns,
        }


def append_private_record(path: Path, record: Mapping[str, Any], *, preserve: bool = False) -> None:
    """Single-writer JSONL. Rotate only redacted bytes, retaining one generation."""
    encoded = (json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n").encode()
    if len(encoded) > MAX_AUDIT_BYTES:
        raise AuditError("audit event exceeds size limit")
    parent = path.parent
    parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(parent, 0o700)
    flags = os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK
    fd = os.open(path, flags, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.geteuid():
            raise AuditError("audit file must be a private regular file")
        os.fchmod(fd, 0o600)
        size = info.st_size
        if size and os.pread(fd, 1, size - 1) != b"\n":
            # Only newline-terminated records are committed. Never join a torn
            # final object to the next (possibly blocking) recovery record.
            while size:
                start = max(0, size - 4096)
                chunk = os.pread(fd, size - start, start)
                if b"\n" in chunk:
                    size = start + chunk.rindex(b"\n") + 1
                    break
                size = start
            os.ftruncate(fd, size)
            os.fsync(fd)
        if size + len(encoded) > MAX_AUDIT_BYTES and not preserve:
            os.fsync(fd)
            path.replace(_previous(path))
            fresh = os.open(path, flags | os.O_EXCL, 0o600)
            os.close(fd)
            fd = fresh
        offset = 0
        while offset < len(encoded):
            written = os.write(fd, encoded[offset:])
            if written <= 0:
                raise AuditError("short write appending audit record")
            offset += written
        os.fsync(fd)
    finally:
        os.close(fd)
    directory = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


class AgentAudit:
    """Durable agent audit log with daemon-journal reconciliation."""

    def __init__(
        self,
        path: Path | None = None,
        journal_dir: Path | None = None,
    ) -> None:
        self._path = path if path is not None else resolve_audit_path()
        self._journal_dir = journal_dir if journal_dir is not None else resolve_journal_dir()
        self._lock = threading.RLock()
        self._start_monotonic_ns = time.monotonic_ns()
        self._blocked = self._recover_blocked_state()
        # Reconcile the daemon journal on agent startup so a daemon restart or
        # unrecoverable gap blocks the next proposal before it is sent.
        self.replay()

    @property
    def path(self) -> Path:
        return self._path

    @property
    def journal_dir(self) -> Path:
        return self._journal_dir

    @property
    def is_blocked(self) -> bool:
        return self._blocked

    def _recover_blocked_state(self) -> bool:
        records = load_audit_records(self._path)
        resolved = _resolved_audit_keys(records)
        return any(
            record.get("kind") == "in_doubt" and _record_doubt_key(record) not in resolved
            for record in records
        )

    def ensure_actionable(self) -> None:
        if self._blocked:
            raise InDoubtError(
                "unresolved in_doubt journal gap blocks further action pending user review"
            )

    def _append_locked(
        self,
        kind: str,
        fields: Mapping[str, Any],
    ) -> dict[str, Any]:
        event = AuditEvent(kind, fields, time.monotonic_ns() - self._start_monotonic_ns)
        record = event.record()
        # Keep pending recovery evidence through explicit review.
        append_private_record(self._path, record, preserve=self._blocked or kind == "in_doubt")
        return record

    def _append(self, kind: str, fields: Mapping[str, Any]) -> dict[str, Any]:
        with self._lock:
            return self._append_locked(kind, fields)

    def before_propose(
        self,
        *,
        session_id: str,
        action_id: str,
        action: Mapping[str, Any],
        target: Mapping[str, Any],
        daemon_boot_epoch: str | None = None,
        daemon_seq: int | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            # A daemon may have restarted while this agent stayed alive.
            replay = self.replay()
            self.ensure_actionable()
            if daemon_boot_epoch is None and replay.epochs_seen:
                daemon_boot_epoch = replay.epochs_seen[-1]
                daemon_seq = replay.last_seq_by_epoch[daemon_boot_epoch]
            fields: dict[str, Any] = {
                "session_id": session_id,
                "action_id": action_id,
                "target": _safe_target(target),
                "summary": action,
            }
            if daemon_boot_epoch is not None:
                fields["daemon_boot_epoch"] = daemon_boot_epoch
            if daemon_seq is not None:
                fields["daemon_seq"] = daemon_seq
            return self._append_locked("action.intent", fields)

    def after_result(
        self,
        *,
        session_id: str,
        action_id: str,
        ok: bool,
        decision: str | None = None,
        error_code: str | None = None,
        daemon_boot_epoch: str | None = None,
        daemon_seq: int | None = None,
    ) -> dict[str, Any]:
        fields: dict[str, Any] = {
            "session_id": session_id,
            "action_id": action_id,
            "ok": bool(ok),
        }
        if decision is not None:
            fields["decision"] = redact_value(decision)
        if error_code is not None:
            fields["error_code"] = redact_value(error_code)
        if daemon_boot_epoch is not None:
            fields["daemon_boot_epoch"] = daemon_boot_epoch
        if daemon_seq is not None:
            fields["daemon_seq"] = daemon_seq
        return self._append("action.result", fields)

    def append_event(
        self,
        kind: str,
        *,
        session_id: str | None = None,
        action_id: str | None = None,
        target: Mapping[str, Any] | None = None,
        daemon_boot_epoch: str | None = None,
        daemon_seq: int | None = None,
        **fields: Any,
    ) -> dict[str, Any]:
        record_fields: dict[str, Any] = {"session_id": session_id}
        if action_id is not None:
            record_fields["action_id"] = action_id
        if target is not None:
            record_fields["target"] = _safe_target(target)
        if daemon_boot_epoch is not None:
            record_fields["daemon_boot_epoch"] = daemon_boot_epoch
        if daemon_seq is not None:
            record_fields["daemon_seq"] = daemon_seq
        record_fields.update(fields)
        return self._append(kind, record_fields)

    def replay(self, journal_dir: Path | None = None) -> ReplayOutcome:
        directory = journal_dir if journal_dir is not None else self._journal_dir
        with self._lock:
            journal_masked = False
            try:
                records = load_daemon_records(directory, strict=True)
            except PermissionError:
                if os.access(directory, os.R_OK | os.X_OK):
                    raise
                # The local service masks daemon state. Replay the agent's
                # own intents and treat any prior daemon cursor as missing.
                journal_masked = True
                records = []
            existing = load_audit_records(self._path)
            resolved_keys = _resolved_audit_keys(existing)
            existing_in_doubt = {
                _record_doubt_key(record) for record in existing if record.get("kind") == "in_doubt"
            }
            doubts: list[InDoubt] = []
            epochs: list[str] = []
            last_by_epoch: dict[str, int] = {}
            previous: dict[str, Any] = next(
                (entry for entry in reversed(existing) if entry.get("kind") == "daemon.replayed"),
                {},
            )
            prior_epochs = previous.get("epochs_seen", [])
            cursor = previous.get("last_seq_by_epoch", {})
            pending: dict[tuple[str, str | None, str, int], Mapping[str, Any]] = {}

            # Proposals are serialized. Only the last intent can still be
            # waiting for a reply, including if the agent itself was killed.
            intent = next(
                (
                    entry
                    for entry in reversed(existing)
                    if entry.get("kind")
                    in {"action.intent", "action.result", "confirmation.requested", "in_doubt"}
                ),
                None,
            )
            if intent and intent["kind"] != "action.intent":
                intent = None
            receipts: list[Mapping[str, Any]] = []

            def track(record: Mapping[str, Any]) -> None:
                data = record.get("data")
                if not isinstance(data, Mapping):
                    raise AuditError("invalid daemon event data")
                kind = record["kind"]
                if kind == "journal.checkpoint":
                    for carried in (*data["pending"], *data["doubts"]):
                        track(carried)
                    return
                if kind not in {"action.dispatch", "action.result", "action.in_doubt"}:
                    return
                action_id = _str_or_none(data.get("action_id"))
                if not action_id:
                    raise AuditError("missing journal action identifier")
                boot = str(record["daemon_boot_epoch"])
                session = _str_or_none(record.get("session_id"))
                if kind == "action.dispatch":
                    pending[boot, session, action_id, record["seq"]] = data
                    return
                if kind == "action.in_doubt":
                    boot = _str_or_none(data.get("previous_boot_epoch")) or boot
                dispatch_seq = _int_or_none(data.get("dispatch_seq"))
                # Older records omitted dispatch_seq. A mismatched or null
                # sequence must never consume a different dispatch.
                if "dispatch_seq" not in data:
                    dispatch_seq = next(
                        (key[3] for key in pending if key[:3] == (boot, session, action_id)), None
                    )
                if kind == "action.result":
                    if dispatch_seq is not None:
                        dispatched = pending.pop((boot, session, action_id, dispatch_seq), None)
                        if (
                            dispatched is not None
                            and intent
                            and session == intent.get("session_id")
                            and action_id == intent.get("action_id")
                            and boot == intent.get("daemon_boot_epoch")
                            and dispatch_seq > intent.get("daemon_seq", 0)
                            and isinstance(data.get("ok"), bool)
                        ):
                            receipts.append(record)
                else:
                    doubts.append(
                        InDoubt(
                            boot,
                            session,
                            dispatch_seq,
                            action_id,
                            _mapping_or_none(data.get("target")),
                            "unknown_outcome",
                        )
                    )

            for record in records:
                epoch = str(record["daemon_boot_epoch"])
                seq = int(record["seq"])
                reason = None
                if not epochs or epochs[-1] != epoch:
                    if epoch in last_by_epoch or (epochs and seq != 1):
                        reason = "epoch_gap"
                    elif seq > cursor.get(epoch, seq - 1) + 1:
                        reason = "sequence_gap"
                    epochs.append(epoch)
                elif seq != last_by_epoch[epoch] + 1:
                    reason = "sequence_gap"
                last_by_epoch[epoch] = seq
                if reason:
                    data_map = record["data"]
                    doubts.append(
                        InDoubt(
                            epoch,
                            _str_or_none(record.get("session_id")),
                            seq,
                            _str_or_none(data_map.get("action_id")),
                            _mapping_or_none(data_map.get("target")),
                            reason,
                        )
                    )
                track(record)

            if prior_epochs and not journal_masked:
                latest = prior_epochs[-1]
                if latest not in last_by_epoch or last_by_epoch[latest] < cursor[latest]:
                    doubts.append(InDoubt(latest, None, cursor[latest], None, None, "epoch_gap"))
            for (epoch, session_id, action_id, seq), data in pending.items():
                doubts.append(
                    InDoubt(
                        epoch,
                        session_id,
                        seq,
                        action_id,
                        _mapping_or_none(data.get("target")),
                        "unknown_outcome",
                    )
                )

            if intent and not any(
                d.session_id == intent["session_id"] and d.action_id == intent["action_id"]
                for d in doubts
            ):
                if len(receipts) == 1 and not doubts:
                    receipt = receipts[0]
                    self.after_result(
                        session_id=intent["session_id"],
                        action_id=intent["action_id"],
                        ok=receipt["data"]["ok"],
                        daemon_boot_epoch=receipt["daemon_boot_epoch"],
                        daemon_seq=receipt["seq"],
                    )
                else:
                    doubts.append(
                        InDoubt(
                            intent.get("daemon_boot_epoch"),
                            intent["session_id"],
                            intent.get("daemon_seq"),
                            intent["action_id"],
                            intent.get("target"),
                            "missing_receipt",
                            intent["ts"],
                        )
                    )

            # A surviving dispatch and its cross-boot reconciliation describe
            # the same unknown outcome, including when carried by a checkpoint.
            doubts = list({_doubt_key(item): item for item in doubts}.values())
            unresolved_doubts = [
                doubt for doubt in doubts if _doubt_key(doubt) not in resolved_keys
            ]
            for doubt in unresolved_doubts:
                key = _doubt_key(doubt)
                if key in existing_in_doubt:
                    continue
                fields: dict[str, Any] = {
                    "session_id": doubt.session_id,
                    "daemon_boot_epoch": doubt.daemon_boot_epoch,
                    "status": "in_doubt",
                    "blocking": True,
                    "outcome": "unknown",
                    "presented_as_success": False,
                    "reason": doubt.reason,
                }
                if doubt.intent_ts is not None:
                    fields["intent_ts"] = doubt.intent_ts
                if doubt.seq is not None:
                    fields["daemon_seq"] = doubt.seq
                if doubt.action_id is not None:
                    fields["action_id"] = doubt.action_id
                if doubt.target is not None:
                    fields["target"] = _safe_target(doubt.target)
                self._append_locked("in_doubt", fields)
                existing_in_doubt.add(key)

            if unresolved_doubts:
                self._blocked = True
            else:
                self._blocked = self._recover_blocked_state()
                signature = {
                    "epochs_seen": epochs,
                    "last_seq_by_epoch": dict(sorted(last_by_epoch.items())),
                }
                already = any(
                    record.get("kind") == "daemon.replayed"
                    and record.get("epochs_seen") == epochs
                    and record.get("last_seq_by_epoch") == dict(sorted(last_by_epoch.items()))
                    for record in existing
                )
                if records and not already and not self._blocked:
                    self._append_locked(
                        "daemon.replayed",
                        {
                            "epochs_seen": signature["epochs_seen"],
                            "last_seq_by_epoch": signature["last_seq_by_epoch"],
                            "records_read": len(records),
                        },
                    )

            return ReplayOutcome(
                blocked=self._blocked or bool(unresolved_doubts),
                in_doubt=tuple(unresolved_doubts),
                epochs_seen=tuple(epochs),
                last_seq_by_epoch=dict(last_by_epoch),
                records_read=len(records),
            )

    def resolve_in_doubt(self, note: str) -> dict[str, Any]:
        with self._lock:
            existing = load_audit_records(self._path)
            resolved_keys = _resolved_audit_keys(existing)
            resolves: list[dict[str, Any]] = []
            for record in existing:
                if record.get("kind") != "in_doubt":
                    continue
                key = _record_doubt_key(record)
                if key in resolved_keys:
                    continue
                epoch, session_id, daemon_seq, action_id, reason, intent_ts = key
                resolve_entry: dict[str, Any] = {
                    "daemon_boot_epoch": epoch,
                    "session_id": session_id,
                    "action_id": action_id,
                    "reason": reason,
                }
                if intent_ts is not None:
                    resolve_entry["intent_ts"] = intent_ts
                if daemon_seq is not None:
                    resolve_entry["daemon_seq"] = daemon_seq
                resolves.append(resolve_entry)
                resolved_keys.add(key)
            record = self._append_locked(
                "in_doubt.resolved",
                {
                    "note": redact_text(note),
                    "explicit_user_review": True,
                    "resolves": resolves,
                },
            )
            self._blocked = False
            return record


def _str_or_none(value: Any) -> str | None:
    return value if isinstance(value, str) else None


def _int_or_none(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _mapping_or_none(value: Any) -> Mapping[str, Any] | None:
    return value if isinstance(value, Mapping) else None


type DoubtKey = tuple[str | None, str | None, int | None, str | None, str | None, str | None]


def _in_doubt_key(
    epoch: Any,
    session_id: Any,
    seq: Any,
    action_id: Any,
    reason: Any,
    intent_ts: Any,
) -> DoubtKey:
    return (
        _str_or_none(epoch),
        _str_or_none(session_id),
        _int_or_none(seq),
        _str_or_none(action_id),
        _str_or_none(reason),
        _str_or_none(intent_ts),
    )


def _doubt_key(doubt: InDoubt) -> DoubtKey:
    return _in_doubt_key(
        doubt.daemon_boot_epoch,
        doubt.session_id,
        doubt.seq,
        doubt.action_id,
        doubt.reason,
        doubt.intent_ts,
    )


def _record_doubt_key(record: Mapping[str, Any]) -> DoubtKey:
    return _in_doubt_key(
        record.get("daemon_boot_epoch"),
        record.get("session_id"),
        record.get("daemon_seq"),
        record.get("action_id"),
        record.get("reason"),
        record.get("intent_ts"),
    )


def _resolved_audit_keys(records: list[dict[str, Any]]) -> set[DoubtKey]:
    resolved: set[DoubtKey] = set()
    for record in records:
        if record.get("kind") != "in_doubt.resolved":
            continue
        entries = record.get("resolves")
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if isinstance(entry, Mapping):
                resolved.add(_record_doubt_key(entry))
    return resolved
