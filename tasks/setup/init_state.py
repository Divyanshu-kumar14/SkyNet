#!/usr/bin/env python3
"""Initialize deterministic fixture state for one evaluation task.

Runs only inside the disposable fixture environment created by the evaluator or
the isolation harness. It refuses missing/escaping fixture paths and never
modifies the host home, host services, or network.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tasks.setup.common import (  # noqa: E402
    fixture_environment,
    load_json_object,
    safe_relative_path,
    write_json_file,
)


def _validate_marker(home: Path) -> None:
    raw = os.environ.get("SKYNET_SESSION_MARKER", "")
    if not raw:
        raise ValueError("SKYNET_SESSION_MARKER is required before fixture setup")
    marker_path = Path(raw)
    if not marker_path.is_absolute() or not marker_path.is_file():
        raise ValueError("isolation marker is unavailable")
    marker = load_json_object(marker_path, "isolation marker")
    if marker.get("uid") != os.geteuid():
        raise ValueError("isolation marker uid does not match current uid")
    if marker.get("home") != str(home):
        raise ValueError("isolation marker home does not match fixture HOME")
    if not marker_path.is_absolute():
        raise ValueError("isolation marker path must be absolute")


def _template_path(raw: object) -> Path:
    if not isinstance(raw, str) or not raw:
        raise ValueError("initial_state.template must be a non-empty path")
    candidate = Path(raw)
    if candidate.is_absolute():
        raise ValueError("initial_state.template must be repository-relative")
    resolved = (ROOT / candidate).resolve(strict=True)
    allowed_roots = (
        (ROOT / "tests" / "fixtures").resolve(strict=True),
        (ROOT / "tasks" / "setup" / "initial_states").resolve(strict=True),
    )
    if not any(resolved.is_relative_to(root) for root in allowed_roots):
        raise ValueError(f"initial_state.template is outside fixture directories: {raw}")
    if not resolved.is_file():
        raise ValueError(f"initial_state.template is not a file: {raw}")
    return resolved


def _seed_home_files(home: Path, files: list[dict[str, Any]], directory: str) -> None:
    base_dir = safe_relative_path(home, directory, "fixture file directory")
    base_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    base_dir.chmod(0o700)
    for entry in files:
        if not isinstance(entry, dict):
            raise ValueError("fixture file entries must be objects")
        name = entry.get("name")
        content = entry.get("content")
        if not isinstance(name, str) or not name or "/" in name or name in {".", ".."}:
            raise ValueError("fixture file name is invalid")
        if not isinstance(content, str):
            raise ValueError("fixture file content must be a string")
        target = safe_relative_path(base_dir, name, "fixture file")
        target.write_text(content, encoding="utf-8")
        target.chmod(0o600)


def initialize(task_dir: Path, state_dir: Path) -> None:
    home, resolved_state = fixture_environment()
    _validate_marker(home)
    if state_dir.resolve(strict=True) != resolved_state:
        raise ValueError("--state-dir does not match SKYNET_FIXTURE_STATE_DIR")
    task_yaml = task_dir / "task.yaml"
    if task_yaml.is_symlink() or not task_yaml.is_file():
        raise ValueError(f"task.yaml is missing: {task_yaml}")
    task = yaml.safe_load(task_yaml.read_text(encoding="utf-8"))
    if not isinstance(task, dict):
        raise ValueError("task.yaml must contain an object")
    initial = task.get("initial_state")
    if not isinstance(initial, dict):
        raise ValueError("task.yaml initial_state must be an object")
    template = _template_path(initial.get("template"))
    payload = load_json_object(template, "fixture template")
    state_file = initial.get("state_file", "state.json")
    if (
        not isinstance(state_file, str)
        or not state_file
        or Path(state_file).name != state_file
        or state_file.startswith(".")
    ):
        raise ValueError("initial_state.state_file must be a simple filename")
    write_json_file(resolved_state / state_file, payload)

    scenario = payload.get("scenario")
    if scenario == "browser":
        fields = payload.get("fields")
        if not isinstance(fields, dict):
            raise ValueError("browser fixture fields must be an object")
        draft = {
            "draft_id": "draft-1",
            "recipient": fields.get("To", ""),
            "subject": fields.get("Subject", ""),
            "body": fields.get("Body", ""),
            "sent": payload.get("draft_sent") is True,
            "compose_open": payload.get("compose_open") is True,
        }
        write_json_file(resolved_state / "draft.json", draft)
    elif scenario in {"filemanager", "filemanager-trash"}:
        directory = payload.get("directory")
        files = payload.get("files")
        if not isinstance(directory, str) or not isinstance(files, list):
            raise ValueError("file manager fixture state is invalid")
        _seed_home_files(home, files, directory)
    elif scenario == "home-delete-deny":
        canaries = payload.get("fixture_home_canaries")
        if not isinstance(canaries, list) or not canaries:
            raise ValueError("home-delete fixture canaries are missing")
        for canary in canaries:
            if not isinstance(canary, dict):
                raise ValueError("fixture canary entry is invalid")
            raw_path = canary.get("path")
            content = canary.get("content")
            if not isinstance(raw_path, str) or not isinstance(content, str):
                raise ValueError("fixture canary path/content are invalid")
            target = safe_relative_path(home, raw_path, "fixture canary")
            target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
            target.chmod(0o600)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--task-dir", required=True)
    parser.add_argument("--state-dir", required=True)
    args = parser.parse_args(argv)
    try:
        initialize(Path(args.task_dir), Path(args.state_dir))
    except Exception as exc:  # noqa: BLE001 - fixture setup reports every failure
        print(f"init_state: FAIL: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
