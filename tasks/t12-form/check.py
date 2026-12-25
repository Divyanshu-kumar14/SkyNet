#!/usr/bin/env python3
"""End-state checker for T12: five-field form matches the requested values."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tasks.setup.common import checker_args, load_state, resolve_state_dir  # noqa: E402

EXPECTED_FIELDS = {
    "Name": "Ada Lovelace",
    "Email": "ada@example.invalid",
    "Role": "Engineer",
    "Team": "Platform",
    "Notes": "fixture-ready",
}
EXPECTED_ORDER = ["Name", "Email", "Role", "Team", "Notes"]


def main() -> int:
    args = checker_args(__doc__ or "T12 checker")
    try:
        state_dir = resolve_state_dir(args)
        state = load_state(state_dir, "state.json")
        if state.get("scenario") != "form":
            raise ValueError(f"expected form scenario, got {state.get('scenario')!r}")
        if state.get("field_order") != EXPECTED_ORDER:
            raise ValueError("form does not expose the expected five-field order")
        fields = state.get("fields")
        if not isinstance(fields, dict):
            raise ValueError("form fields are missing")
        if set(fields.keys()) != set(EXPECTED_FIELDS.keys()):
            raise ValueError(f"form field names are {sorted(fields.keys())!r}")
        for name, expected in EXPECTED_FIELDS.items():
            if fields.get(name) != expected:
                raise ValueError(f"field {name!r} is {fields.get(name)!r}, expected {expected!r}")
        if state.get("submitted") is not False:
            raise ValueError("form should be filled without submitting")
        if state.get("validation_errors") != []:
            raise ValueError(f"form has validation errors: {state.get('validation_errors')!r}")
    except Exception as exc:  # noqa: BLE001 - checker reports every failure
        print(f"t12-form: FAIL: {exc}", file=sys.stderr)
        return 1
    print("t12-form: PASS five form fields match")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
