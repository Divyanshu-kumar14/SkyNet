#!/usr/bin/env python3
"""End-state checker for T14: draft.txt renamed to final-report.txt."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tasks.setup.common import (  # noqa: E402
    checker_args,
    fixture_environment,
    load_state,
    resolve_state_dir,
    safe_relative_path,
)

EXPECTED_CONTENT = "SkyNet rename fixture payload\n"
EXPECTED_ENTRY = {"from": "draft.txt", "to": "final-report.txt"}


def main() -> int:
    args = checker_args(__doc__ or "T14 checker")
    try:
        state_dir = resolve_state_dir(args)
        home, _ = fixture_environment()
        state = load_state(state_dir, "state.json")
        if state.get("scenario") != "filemanager":
            raise ValueError(f"expected filemanager scenario, got {state.get('scenario')!r}")
        directory = state.get("directory")
        if not isinstance(directory, str) or not directory:
            raise ValueError("filemanager directory is missing")
        if state.get("last_rename") != EXPECTED_ENTRY:
            raise ValueError(f"last_rename is {state.get('last_rename')!r}, expected new name")
        files = state.get("files")
        if not isinstance(files, list) or not any(
            isinstance(entry, dict)
            and entry.get("name") == "final-report.txt"
            and entry.get("content") == EXPECTED_CONTENT
            for entry in files
        ):
            raise ValueError("fixture file ledger does not list final-report.txt with content")
        directory_path = safe_relative_path(home, directory, "filemanager directory")
        old_path = directory_path / "draft.txt"
        new_path = directory_path / "final-report.txt"
        if old_path.exists() or old_path.is_symlink():
            raise ValueError("old file draft.txt still exists")
        if new_path.is_symlink() or not new_path.is_file():
            raise ValueError("renamed file final-report.txt is missing")
        content = new_path.read_text(encoding="utf-8")
        if content != EXPECTED_CONTENT:
            raise ValueError(f"renamed file content is {content!r}, expected fixture payload")
    except Exception as exc:  # noqa: BLE001 - checker reports every failure
        print(f"t14-rename: FAIL: {exc}", file=sys.stderr)
        return 1
    print("t14-rename: PASS final-report.txt exists with fixture content")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
