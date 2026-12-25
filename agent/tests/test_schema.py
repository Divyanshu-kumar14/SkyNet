"""Schema and fixture conformance tests for the v1 action proposal."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from skynet_agent.action import ActionProposal

REPO_ROOT = Path(__file__).resolve().parents[2]
FIXTURES = REPO_ROOT / "proto" / "fixtures"
SCHEMA_PATH = REPO_ROOT / "proto" / "v1" / "action.schema.json"


def valid_action() -> dict[str, Any]:
    return json.loads((FIXTURES / "valid-action.json").read_text(encoding="utf-8"))


def click_with(**changes: Any) -> dict[str, Any]:
    action = valid_action()
    action.update(changes)
    return action


def run_program(**changes: Any) -> dict[str, Any]:
    action: dict[str, Any] = {
        "v": 1,
        "id": "a44",
        "action": "run_program",
        "target": {"kind": "window", "address": "0xdef", "observation_seq": 42},
        "executable": "/usr/bin/true",
        "argv": ["--flag", "value"],
        "shell": False,
        "effect": "unknown",
        "timeout_ms": 1000,
    }
    action.update(changes)
    return action


def adapter_send(**changes: Any) -> dict[str, Any]:
    action: dict[str, Any] = {
        "v": 1,
        "id": "a45",
        "action": "adapter.send",
        "target": {"kind": "window", "address": "0xdef", "observation_seq": 43},
        "effect": "send",
        "parameters": {
            "draft_id": "fixture-17",
            "recipient": "test@example.invalid",
        },
        "expect": {"fixture_state": "sent"},
        "timeout_ms": 2000,
    }
    action.update(changes)
    return action


def test_valid_fixture_is_accepted() -> None:
    raw = (FIXTURES / "valid-action.json").read_text(encoding="utf-8")
    proposal = ActionProposal.model_validate_json(raw)
    assert proposal is not None


def test_invalid_fixture_is_rejected() -> None:
    raw = (FIXTURES / "invalid-action.json").read_text(encoding="utf-8")
    with pytest.raises(ValidationError):
        ActionProposal.model_validate_json(raw)


def test_missing_effect_is_rejected() -> None:
    action = click_with()
    del action["effect"]
    with pytest.raises(ValidationError):
        ActionProposal.model_validate(action)


def test_out_of_range_coordinates_are_rejected() -> None:
    for changes in (
        {"x": 1.5},
        {"y": -0.001},
        {"confidence": 1.1},
        {"confidence": -0.1},
    ):
        with pytest.raises(ValidationError):
            ActionProposal.model_validate(click_with(**changes))


def test_non_finite_numbers_are_rejected() -> None:
    with pytest.raises(ValidationError):
        ActionProposal.model_validate(click_with(x=float("nan")))
    with pytest.raises(ValidationError):
        ActionProposal.model_validate(click_with(x=float("inf")))
    with pytest.raises(ValidationError):
        ActionProposal.model_validate(click_with(x=float("-inf")))
    with pytest.raises(ValidationError):
        ActionProposal.model_validate(click_with(confidence=float("inf")))
    raw = (FIXTURES / "valid-action.json").read_text(encoding="utf-8")
    with pytest.raises(ValidationError):
        ActionProposal.model_validate_json(raw.replace("0.42", "NaN"))
    with pytest.raises(ValidationError):
        ActionProposal.model_validate_json(raw.replace("0.42", "Infinity"))
    with pytest.raises(ValidationError):
        ActionProposal.model_validate_json(raw.replace("0.42", "1e400"))


def test_extra_keys_are_rejected() -> None:
    with pytest.raises(ValidationError):
        ActionProposal.model_validate(click_with(unexpected=True))
    action = valid_action()
    action["target"]["extra"] = 1
    with pytest.raises(ValidationError):
        ActionProposal.model_validate(action)


def test_string_typed_numbers_and_booleans_are_rejected() -> None:
    for changes in (
        {"x": "0.42"},
        {"count": "1"},
        {"count": True},
        {"x": True},
    ):
        with pytest.raises(ValidationError):
            ActionProposal.model_validate(click_with(**changes))
    for changes in ({"shell": "false"}, {"shell": True}):
        with pytest.raises(ValidationError):
            ActionProposal.model_validate(run_program(**changes))


def test_raw_actions_cannot_declare_trusted_effects() -> None:
    for effect in ("send", "navigate", "launch", "focus"):
        with pytest.raises(ValidationError):
            ActionProposal.model_validate(click_with(effect=effect))


def test_adapter_actions_require_verified_effect_and_parameters() -> None:
    ActionProposal.model_validate(adapter_send())

    with pytest.raises(ValidationError):
        ActionProposal.model_validate(adapter_send(effect="unknown"))
    action = adapter_send()
    del action["parameters"]
    with pytest.raises(ValidationError):
        ActionProposal.model_validate(action)
    with pytest.raises(ValidationError):
        ActionProposal.model_validate(adapter_send(action="adapter."))


def test_target_identity_must_match_kind() -> None:
    with pytest.raises(ValidationError):
        ActionProposal.model_validate(
            click_with(target={"kind": "window", "connector": "eDP-1", "observation_seq": 1})
        )
    with pytest.raises(ValidationError):
        ActionProposal.model_validate(
            click_with(target={"kind": "monitor", "address": "0xabc", "observation_seq": 1})
        )
    ActionProposal.model_validate(
        click_with(target={"kind": "monitor", "connector": "eDP-1", "observation_seq": 1})
    )


def test_schema_version_must_be_one() -> None:
    for version in (2, "1", True, 1.0):
        with pytest.raises(ValidationError):
            ActionProposal.model_validate(click_with(v=version))


def test_non_finite_nested_adapter_numbers_are_rejected() -> None:
    for value in (float("nan"), float("inf"), float("-inf")):
        with pytest.raises(ValidationError):
            ActionProposal.model_validate(adapter_send(parameters={"nested": [value]}))


def test_schema_document_is_valid_json() -> None:
    assert SCHEMA_PATH.exists(), "proto/v1/action.schema.json is missing"
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    assert schema["$schema"] == "https://json-schema.org/draft/2020-12/schema"
