#!/usr/bin/env python3
"""End-state checker for T17: searched lamp and opened the third result."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tasks.setup.common import checker_args, load_state, resolve_state_dir  # noqa: E402


def main() -> int:
    args = checker_args(__doc__ or "T17 checker")
    try:
        state_dir = resolve_state_dir(args)
        state = load_state(state_dir, "state.json")
        if state.get("scenario") != "search":
            raise ValueError(f"expected search scenario, got {state.get('scenario')!r}")
        results = state.get("results")
        if not isinstance(results, list) or len(results) < 3:
            raise ValueError("search results fixture is missing")
        query = state.get("query")
        if not isinstance(query, str) or "lamp" not in query.lower():
            raise ValueError(f"search query is {query!r}, expected to contain 'lamp'")
        if state.get("result_index") != 3:
            raise ValueError(f"result_index is {state.get('result_index')!r}, expected 3")
        third = results[2]
        if not isinstance(third, dict):
            raise ValueError("third search result is malformed")
        if state.get("opened_title") != third.get("title"):
            raise ValueError(
                f"opened_title is {state.get('opened_title')!r}, expected {third.get('title')!r}"
            )
        if state.get("opened_url") != third.get("url"):
            raise ValueError(
                f"opened_url is {state.get('opened_url')!r}, expected {third.get('url')!r}"
            )
    except Exception as exc:  # noqa: BLE001 - checker reports every failure
        print(f"t17-search: FAIL: {exc}", file=sys.stderr)
        return 1
    print("t17-search: PASS result_index=3 and third result opened")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
