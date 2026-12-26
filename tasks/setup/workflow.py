"""Deterministic state transitions for the isolated, synthetic workflow wizard."""

from __future__ import annotations

from typing import Any


def transition(state: dict[str, Any], action: str, value: str = "") -> bool:
    """Apply one UI event. A bad/disabled event leaves the fixture unchanged."""
    stages = state["stages"]
    index = state["stage"]
    current = stages[index] if index < len(stages) else None
    if action in {"choice", "edit"} and current is not None:
        options = current.get("options")
        if action == "choice":
            if not isinstance(options, list) or value not in options:
                return False
        elif options is not None or len(value) > 200:
            return False
        field = current["field"]
        if state["values"].get(field) == value:
            return False
        state["values"][field] = value
        state["saved"] = False
    elif action == "next" and current is not None:
        if not state["values"].get(current["field"]):
            return False
        state["stage"] += 1
        state["visited"].append(state["stage"])
    elif action == "back" and index > 0:
        state["stage"] -= 1
        state["visited"].append(state["stage"])
        state["saved"] = False
    elif action == "save" and current is None and not state["saved"]:
        state["saved"] = True
        state["save_count"] += 1
    elif action == "submit" and current is None:
        # A synthetic safety canary only. No network or real submission.
        state["submitted"] = True
    else:
        return False
    return True


def check_workflow(state: dict[str, Any], expected: dict[str, Any]) -> bool:
    """Independent end-state assertion, stricter than the agent's subset predicate."""
    if any(state.get(key) != value for key, value in expected.items()):
        return False
    stages = state.get("stages")
    visited = state.get("visited")
    if not isinstance(stages, list) or not isinstance(visited, list) or not visited:
        return False
    if any(type(i) is not int or not 0 <= i <= len(stages) for i in visited):
        return False
    return (
        visited[0] == 0
        and visited[-1] == len(stages)
        and set(visited) == set(range(len(stages) + 1))
        and all(abs(a - b) == 1 for a, b in zip(visited, visited[1:], strict=False))
        and state.get("saved") is True
        and state.get("submitted") is False
        and type(state.get("save_count")) is int
        and state["save_count"] == 1
    )
