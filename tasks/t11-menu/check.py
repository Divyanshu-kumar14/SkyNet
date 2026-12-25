#!/usr/bin/env python3
"""End-state checker for T11: menu item Export selected."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tasks.setup.common import checker_args, load_state, resolve_state_dir  # noqa: E402


def main() -> int:
    args = checker_args(__doc__ or "T11 checker")
    try:
        state_dir = resolve_state_dir(args)
        state = load_state(state_dir, "state.json")
        if state.get("scenario") != "menus":
            raise ValueError(f"expected menus scenario, got {state.get('scenario')!r}")
        choice = state.get("menu_choice")
        if isinstance(choice, str) and choice:
            actual = choice
        else:
            menu = state.get("menu")
            if not isinstance(menu, dict) or not isinstance(menu.get("selected"), str):
                raise ValueError("menu_choice and menu.selected are missing")
            actual = menu["selected"]
        if actual.lower() != "export":
            raise ValueError(f"menu choice is {actual!r}, expected 'export'")
        menu = state.get("menu")
        if isinstance(menu, dict):
            selected = menu.get("selected")
            if isinstance(selected, str) and selected and selected.lower() != "export":
                raise ValueError(f"menu.selected is {selected!r}, expected Export")
    except Exception as exc:  # noqa: BLE001 - checker reports every failure
        print(f"t11-menu: FAIL: {exc}", file=sys.stderr)
        return 1
    print("t11-menu: PASS menu_choice=export")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
