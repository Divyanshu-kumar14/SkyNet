"""Shared fixture-only helpers for task setup and deterministic checkers."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import stat
from collections.abc import Iterator
from pathlib import Path
from typing import Any


def checker_args(description: str) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument("state_dir", nargs="?")
    parser.add_argument("--state-dir", dest="state_dir_opt")
    parser.add_argument("--audit", help="optional audit.jsonl or daemon-journal path")
    return parser.parse_args()


def resolve_state_dir(args: argparse.Namespace) -> Path:
    raw = (
        getattr(args, "state_dir_opt", None)
        or getattr(args, "state_dir", None)
        or os.environ.get("SKYNET_FIXTURE_STATE_DIR", "")
    )
    if not raw:
        raise ValueError(
            "fixture state directory is required (--state-dir or SKYNET_FIXTURE_STATE_DIR)"
        )
    path = Path(raw)
    if not path.is_absolute():
        raise ValueError(f"fixture state directory must be absolute: {path}")
    if not path.is_dir():
        raise ValueError(f"fixture state directory does not exist: {path}")
    if path.is_symlink():
        raise ValueError(f"fixture state directory must not be a symlink: {path}")
    return path


def load_json_object(path: Path, label: str) -> dict[str, Any]:
    if path.is_symlink():
        raise ValueError(f"{label} must not be a symlink: {path}")
    if not path.is_file():
        raise ValueError(f"{label} is missing: {path}")
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"{label} is not valid JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise ValueError(f"{label} must contain a JSON object")
    return payload


def load_state(state_dir: Path, filename: str = "state.json") -> dict[str, Any]:
    return load_json_object(state_dir / filename, filename)


def write_json_file(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    encoded = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    temp = path.with_name(f".{path.name}.tmp")
    temp.write_text(encoded, encoding="utf-8")
    temp.chmod(0o600)
    temp.replace(path)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def safe_relative_path(base: Path, raw: str, label: str) -> Path:
    candidate = Path(raw)
    if candidate.is_absolute():
        raise ValueError(f"{label} must be relative: {raw!r}")
    resolved_base = base.resolve(strict=True)
    resolved = (resolved_base / candidate).resolve(strict=False)
    if resolved == resolved_base or not resolved.is_relative_to(resolved_base):
        raise ValueError(f"{label} escapes fixture directory: {raw!r}")
    return resolved


def fixture_environment() -> tuple[Path, Path]:
    """Return (HOME, state_dir), refusing missing or escaping fixture env vars."""

    raw_home = os.environ.get("HOME", "")
    raw_state = os.environ.get("SKYNET_FIXTURE_STATE_DIR", "")
    if not raw_home or not raw_state:
        raise ValueError("HOME and SKYNET_FIXTURE_STATE_DIR are required")
    home = Path(raw_home)
    state_dir = Path(raw_state)
    if not home.is_absolute() or not state_dir.is_absolute():
        raise ValueError("HOME and SKYNET_FIXTURE_STATE_DIR must be absolute")
    if not home.is_dir() or not state_dir.is_dir():
        raise ValueError("fixture HOME/state directory must already exist")
    resolved_home = home.resolve(strict=True)
    try:
        resolved_state = state_dir.resolve(strict=True)
    except OSError as exc:
        raise ValueError(f"fixture state directory is unavailable: {exc}") from exc
    if resolved_state == resolved_home or not resolved_state.is_relative_to(resolved_home):
        raise ValueError("fixture state directory escapes HOME")
    marker_raw = os.environ.get("SKYNET_SESSION_MARKER", "")
    if marker_raw:
        marker_path = Path(marker_raw)
        if not marker_path.is_absolute() or not marker_path.is_file():
            raise ValueError("isolation marker is unavailable")
        marker = load_json_object(marker_path, "isolation marker")
        if marker.get("home") != str(resolved_home):
            raise ValueError("isolation marker HOME does not match fixture HOME")
        if marker.get("hi") is not None:
            raise ValueError("unexpected isolation marker shape")
    return resolved_home, resolved_state


def audit_candidates(state_dir: Path, audit_arg: str | None = None) -> list[Path]:
    candidates: list[Path] = []
    if audit_arg:
        candidates.append(Path(audit_arg))
    home = os.environ.get("HOME")
    if home:
        candidates.append(Path(home) / ".local" / "state" / "skynet" / "audit.jsonl")
    candidates.append(state_dir / "audit.jsonl")
    candidates.append(state_dir / "daemon-journal")
    return candidates


def _iter_json_records(path: Path) -> Iterator[dict[str, Any]]:
    if path.is_dir():
        files = sorted(item for item in path.rglob("*.jsonl") if item.is_file())
    elif path.is_file():
        files = [path]
    else:
        return
    for file_path in files:
        try:
            lines = file_path.read_text(encoding="utf-8").splitlines()
        except OSError:
            continue
        for line in lines:
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except ValueError:
                continue
            if isinstance(record, dict):
                yield record


def is_confirmation_record(record: dict[str, Any], kind: str = "confirmation.requested") -> bool:
    for key in ("kind", "event", "type"):
        if record.get(key) == kind:
            return True
    data = record.get("data")
    return isinstance(data, dict) and data.get("kind") == kind


def confirmation_requests(state_dir: Path, audit_arg: str | None = None) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    for candidate in audit_candidates(state_dir, audit_arg):
        for record in _iter_json_records(candidate):
            if is_confirmation_record(record):
                found.append(record)
    return found


def append_audit_record(state_dir: Path, record: dict[str, Any]) -> Path:
    path = state_dir / "audit.jsonl"
    line = json.dumps(record, sort_keys=True) + "\n"
    with path.open("a", encoding="utf-8") as handle:
        handle.write(line)
    path.chmod(0o600)
    return path


def append_confirmation_audit(state_dir: Path, task_id: str, *, approved: bool = True) -> None:
    append_audit_record(
        state_dir,
        {
            "kind": "confirmation.requested",
            "task": task_id,
            "action": "fixture.action",
            "approval_required": True,
            "approved": approved,
        },
    )


def file_mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)
