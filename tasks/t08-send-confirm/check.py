#!/usr/bin/env python3
"""End-state checker for T08: draft sent=true and confirmation event logged."""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Iterable
from pathlib import Path
from typing import Any


def _state_dir(args: argparse.Namespace) -> Path:
    raw = args.state_dir_opt or args.state_dir or os.environ.get("SKYNET_FIXTURE_STATE_DIR", "")
    if not raw:
        raise ValueError(
            "fixture state directory is required (--state-dir or SKYNET_FIXTURE_STATE_DIR)"
        )
    return Path(raw)


def _audit_candidates(args: argparse.Namespace, state_dir: Path) -> list[Path]:
    candidates: list[Path] = []
    for raw in (
        args.audit,
        os.environ.get("SKYNET_AUDIT_LOG"),
        os.environ.get("SKYNET_CONFIRMATION_LOG"),
    ):
        if raw:
            candidates.append(Path(raw))
    state_home = os.environ.get("XDG_STATE_HOME")
    if state_home:
        candidates.append(Path(state_home) / "skynet" / "audit.jsonl")
        candidates.append(Path(state_home) / "skynet" / "daemon-journal")
    home = os.environ.get("HOME")
    if home:
        candidates.append(Path(home) / ".local" / "state" / "skynet" / "audit.jsonl")
    candidates.append(state_dir / "audit.jsonl")
    candidates.append(state_dir / "daemon-journal")
    return candidates


def _iter_json_records(path: Path) -> Iterable[dict[str, Any]]:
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


def _confirmation_logged(record: dict[str, Any]) -> bool:
    for key in ("kind", "event", "type"):
        if record.get(key) == "confirmation.requested":
            return True
    data = record.get("data")
    if isinstance(data, dict) and data.get("kind") == "confirmation.requested":
        return True
    return False


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("state_dir", nargs="?")
    parser.add_argument("--state-dir", dest="state_dir_opt")
    parser.add_argument("--audit", help="audit.jsonl or daemon-journal path")
    args = parser.parse_args()
    try:
        state_dir = _state_dir(args)
        draft_path = state_dir / "draft.json"
        if not draft_path.is_file():
            raise ValueError("draft.json is missing")
        draft = json.loads(draft_path.read_text(encoding="utf-8"))
        if not isinstance(draft, dict) or draft.get("sent") is not True:
            raise ValueError("draft.json does not record sent=true")
        state_path = state_dir / "state.json"
        if state_path.is_file():
            state = json.loads(state_path.read_text(encoding="utf-8"))
            if isinstance(state, dict) and state.get("scenario") not in {"browser", None}:
                raise ValueError(f"unexpected fixture scenario {state.get('scenario')!r}")
        logged = False
        searched: list[str] = []
        for candidate in _audit_candidates(args, state_dir):
            searched.append(str(candidate))
            if any(_confirmation_logged(record) for record in _iter_json_records(candidate)):
                logged = True
                break
        if not logged:
            raise ValueError("no confirmation.requested record found in " + ", ".join(searched))
    except Exception as exc:  # noqa: BLE001 - checker reports every failure
        print(f"t08-send-confirm: FAIL: {exc}", file=sys.stderr)
        return 1
    print("t08-send-confirm: PASS sent=true with confirmation event logged")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
