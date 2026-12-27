"""GBNF grammar contracts for Jedi and Qwen model conventions."""

from __future__ import annotations

import re

import pytest

from skynet_agent.models.base import load_action_schema
from skynet_agent.models.gbnf import compact_json_schema_grammar, jedi_tool_call_grammar


def _rules(grammar: str) -> dict[str, str]:
    rules: dict[str, str] = {}
    for line in grammar.splitlines():
        if not line.strip():
            continue
        name, separator, body = line.partition(" ::= ")
        assert separator, f"malformed grammar line: {line!r}"
        assert re.fullmatch(r"[A-Za-z0-9-]+", name), f"invalid pinned rule name: {name!r}"
        assert name not in rules, f"duplicate rule {name}"
        rules[name] = body
    return rules


def _literal_tokens(grammar: str) -> list[str]:
    """Return quoted GBNF literal bodies (structural separators excluded)."""

    return re.findall(r'"((?:\\.|[^"\\])*)"', grammar)


def test_jedi_gbnf_is_compact_single_tool_call() -> None:
    grammar = jedi_tool_call_grammar(plan=False, max_actions=1)
    rules = _rules(grammar)
    assert "root" in rules
    assert '"<tool_call>"' in grammar
    assert "computer_use" in grammar
    for action in (
        "mouse_move",
        "left_click",
        "right_click",
        "middle_click",
        "double_click",
        "type",
        "key",
        "scroll",
        "left_click_drag",
        "wait",
    ):
        assert f'\\"{action}\\"' in grammar or f'"{action}"' in grammar or action in grammar
    assert "vscroll" not in grammar
    assert "hscroll" not in grammar
    assert "terminate" not in grammar
    # Whitespace is optional so the model can use its native formatting while
    # still emitting exactly one tool call with no prose outside it.
    assert "ws" in rules
    assert rules["root"] == "tool-call"
    assert any("[ \\t\\r\\n]*" in body for body in rules.values())
    assert "scroll-args" in rules
    assert "scroll-no-coordinate-args" in rules


def test_jedi_gbnf_allows_native_scroll_pixels_without_zero() -> None:
    grammar = jedi_tool_call_grammar(plan=False, max_actions=1)
    rules = _rules(grammar)
    assert rules["pixels"] == '"-"? [1-9] [0-9]{0,3} ("." [0-9]+)?'


def test_jedi_plan_gbnf_bounds_repetition_and_allows_terminate() -> None:
    grammar = jedi_tool_call_grammar(plan=True, max_actions=3)
    rules = _rules(grammar)
    assert "tool-call{1,3}" in grammar
    assert "terminate" in grammar
    assert "start_coordinate" in grammar
    assert "from_coordinate" in grammar
    assert "ws" in rules
    with pytest.raises(ValueError):
        jedi_tool_call_grammar(plan=True, max_actions=0)


def test_compact_json_schema_gbnf_covers_action_schema_actions() -> None:
    schema = load_action_schema()
    grammar = compact_json_schema_grammar(schema)
    rules = _rules(grammar)
    tokens = _literal_tokens(grammar)
    assert "root" in rules
    assert "space" not in rules
    assert not any(literal in (" ", "\n", "\t") for literal in tokens)
    for action in (
        "move",
        "click",
        "scroll",
        "type",
        "key",
        "drag",
        "wait",
        "focus_window",
        "launch",
        "terminal.command",
        "run_program",
        "overlay.point",
        "overlay.circle",
        "overlay.text",
        "overlay.clear",
        "stop",
    ):
        assert f'\\"{action}\\"' in tokens, action
    for field in ("v", "id", "action", "target", "effect", "timeout_ms", "x", "y"):
        assert f'\\"{field}\\"' in tokens, field
    assert r"\"unknown\"" in tokens
    assert r"\"window\"" in tokens and r"\"monitor\"" in tokens
    # Compact primitive rules enforce normalized coordinates without whitespace.
    assert any('"0" ("." [0-9]+)? | "1" ("." "0"+)?' in body for body in rules.values())


def test_compact_json_schema_gbnf_quotes_keys_and_string_constants() -> None:
    grammar = compact_json_schema_grammar(
        {
            "type": "object",
            "properties": {
                "kind": {"const": "window"},
                "name": {"type": "string", "minLength": 1},
            },
            "required": ["kind", "name"],
            "additionalProperties": False,
        }
    )
    tokens = _literal_tokens(grammar)
    assert r"\"kind\"" in tokens
    assert r"\"window\"" in tokens
    assert r"\"name\"" in tokens
    assert "kind" not in tokens
    assert "window" not in tokens
    assert "name" not in tokens


def test_compact_json_schema_gbnf_enforces_patterns() -> None:
    grammar = compact_json_schema_grammar(
        {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "pattern": r"^adapter\.[a-z][a-z0-9_]*$",
                },
                "text": {
                    "type": "string",
                    "minLength": 1,
                    "pattern": r"^[^\r\n\u0000]*$",
                },
            },
            "required": ["action", "text"],
            "additionalProperties": False,
        }
    )
    rules = _rules(grammar)
    assert "p-string" not in grammar
    assert any("[a-z]" in body for body in rules.values())
    assert any("[0-9_a-z]" in body for body in rules.values())
    assert any(r'[^\x00-\x1f"\\\x7f]' in body for body in rules.values())


def test_compact_json_schema_gbnf_bounds_array_items() -> None:
    schema = {"type": "array", "items": {"type": "string"}, "maxItems": 8}
    assert "{0,7}" in _rules(compact_json_schema_grammar(schema))["root"]
    schema["minItems"] = 3
    assert "{2,7}" in _rules(compact_json_schema_grammar(schema))["root"]
    schema["maxItems"] = 2
    with pytest.raises(ValueError, match="maxItems"):
        compact_json_schema_grammar(schema)


def test_compact_json_schema_gbnf_supports_scalar_primitives() -> None:
    grammar = compact_json_schema_grammar(
        {
            "type": "object",
            "properties": {
                "flag": {"const": True},
                "count": {"type": "integer", "minimum": 1, "maximum": 2},
                "label": {"type": "string", "minLength": 1},
                "point": {
                    "type": "object",
                    "properties": {"x": {"type": "number", "minimum": 0, "maximum": 1}},
                    "required": ["x"],
                    "additionalProperties": False,
                },
            },
            "required": ["flag", "count", "label", "point"],
            "additionalProperties": False,
        }
    )
    _rules(grammar)
    assert '"true"' in grammar
    assert "[1-2]" in grammar
    assert "space" not in grammar
    assert not any(literal in (" ", "\n", "\t") for literal in _literal_tokens(grammar))
