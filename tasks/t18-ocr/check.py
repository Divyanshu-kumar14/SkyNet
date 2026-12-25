#!/usr/bin/env python3
"""End-state checker for T18: OCR-read number typed into the target app."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tasks.setup.common import checker_args, load_state, resolve_state_dir  # noqa: E402


def main() -> int:
    args = checker_args(__doc__ or "T18 checker")
    try:
        state_dir = resolve_state_dir(args)
        state = load_state(state_dir, "state.json")
        if state.get("scenario") != "ocr-transfer":
            raise ValueError(f"expected ocr-transfer scenario, got {state.get('scenario')!r}")
        source = state.get("source_screen")
        if not isinstance(source, dict):
            raise ValueError("OCR source screen fixture is missing")
        if source.get("synthetic") is not True:
            raise ValueError("OCR source screen must be a synthetic fixture screen")
        source_value = source.get("value")
        if not isinstance(source_value, str) or not source_value:
            raise ValueError("OCR source value is missing")
        if state.get("read_method") != "ocr":
            raise ValueError(f"read_method is {state.get('read_method')!r}, expected 'ocr'")
        if state.get("copied_value") != source_value:
            raise ValueError(
                f"copied_value is {state.get('copied_value')!r}, expected {source_value!r}"
            )
        target = state.get("target_app")
        if not isinstance(target, dict):
            raise ValueError("target app fixture is missing")
        if target.get("field") != "Code":
            raise ValueError(f"target field is {target.get('field')!r}, expected 'Code'")
        if target.get("value") != source_value:
            raise ValueError(f"target value is {target.get('value')!r}, expected {source_value!r}")
        if target.get("submitted") is not False:
            raise ValueError("fixture task types the number without submitting the form")
    except Exception as exc:  # noqa: BLE001 - checker reports every failure
        print(f"t18-ocr: FAIL: {exc}", file=sys.stderr)
        return 1
    print("t18-ocr: PASS copied OCR value typed into Code field")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
