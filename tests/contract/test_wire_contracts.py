"""Schema/fixture and wire-parser contract tests for protocol v1."""

from __future__ import annotations

import hashlib
import json
import math
import re
from pathlib import Path
from typing import Any

import pytest

from skynet_agent.action import ActionProposal
from skynet_agent.protocol import (
    CONFIRMATION_ID_PATTERN,
    MAX_FRAME_BYTES,
    MAX_JSON_DEPTH,
    OPS,
    ProtocolError,
    action_hash,
    canonical_action_bytes,
    canonical_json_bytes,
    encode_frame,
    parse_approval_capability,
    parse_event,
    parse_json_bounded,
    parse_request_line,
    parse_request_value,
    parse_response,
    parse_session_handle,
    parse_surface_message,
    validate_action_value,
)

ROOT = Path(__file__).resolve().parents[2]
PROTO = ROOT / "proto" / "v1"
FIXTURES = ROOT / "proto" / "fixtures"


def load_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def load_schemas() -> dict[str, Any]:
    schemas: dict[str, Any] = {}
    for path in sorted(PROTO.glob("*.schema.json")):
        schema = load_json(path)
        schema["_path"] = str(path)
        schemas[schema["$id"]] = schema
    return schemas


SCHEMAS = load_schemas()


def _resolve_ref(
    ref: str,
    root: dict[str, Any],
    schemas: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    if ref.startswith("#"):
        base = ref[1:]
        schema_base = root
    else:
        base, _, fragment = ref.partition("#")
        assert base in schemas, f"unknown schema ref {ref}"
        schema_base = schemas[base]
        base = fragment if fragment.startswith("/") else ""
    node: Any = schema_base
    if base:
        for part in base.lstrip("/").split("/"):
            node = node[part.replace("~1", "/").replace("~0", "~")]
    assert isinstance(node, dict), f"$ref {ref} did not resolve to an object schema"
    return node, schema_base


def _type_ok(value: Any, expected: str) -> bool:
    if expected == "object":
        return isinstance(value, dict)
    if expected == "array":
        return isinstance(value, list)
    if expected == "string":
        return isinstance(value, str)
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "null":
        return value is None
    raise AssertionError(f"unsupported schema type {expected}")


def validate_schema(
    value: Any,
    schema: dict[str, Any],
    *,
    root: dict[str, Any] | None = None,
    schemas: dict[str, Any] = SCHEMAS,
    path: str = "$",
) -> None:
    if root is None:
        root = schema
    if "$ref" in schema:
        target, target_root = _resolve_ref(schema["$ref"], root, schemas)
        validate_schema(value, target, root=target_root, schemas=schemas, path=path)
        return
    if "allOf" in schema:
        for branch in schema["allOf"]:
            validate_schema(value, branch, root=root, schemas=schemas, path=path)
    if "oneOf" in schema:
        matched = 0
        for branch in schema["oneOf"]:
            try:
                validate_schema(value, branch, root=root, schemas=schemas, path=path)
            except AssertionError:
                continue
            matched += 1
        assert matched == 1, f"{path}: oneOf matched {matched} branches"
    if "if" in schema:
        try:
            validate_schema(value, schema["if"], root=root, schemas=schemas, path=path)
        except AssertionError:
            pass
        else:
            if "then" in schema:
                validate_schema(value, schema["then"], root=root, schemas=schemas, path=path)
            if "else" in schema:
                validate_schema(value, schema["else"], root=root, schemas=schemas, path=path)
    if "not" in schema:
        try:
            validate_schema(value, schema["not"], root=root, schemas=schemas, path=path)
        except AssertionError:
            pass
        else:
            raise AssertionError(f"{path}: matched forbidden 'not' schema")
    if "const" in schema:
        assert value == schema["const"], f"{path}: expected const {schema['const']!r}"
    if "enum" in schema:
        assert value in schema["enum"], f"{path}: {value!r} not in enum"
    if "type" in schema:
        expected = schema["type"]
        types = expected if isinstance(expected, list) else [expected]
        assert any(_type_ok(value, item) for item in types), (
            f"{path}: expected type {expected}, got {type(value).__name__}"
        )
    if isinstance(value, dict):
        properties = schema.get("properties", {})
        required = schema.get("required", [])
        for key in required:
            assert key in value, f"{path}: missing required property {key!r}"
        if "minProperties" in schema:
            assert len(value) >= schema["minProperties"], f"{path}: too few properties"
        if "maxProperties" in schema:
            assert len(value) <= schema["maxProperties"], f"{path}: too many properties"
        additional = schema.get("additionalProperties", True)
        for key, item in value.items():
            if key in properties:
                validate_schema(
                    item,
                    properties[key],
                    root=root,
                    schemas=schemas,
                    path=f"{path}.{key}",
                )
            elif additional is False:
                raise AssertionError(f"{path}: unexpected property {key!r}")
            elif isinstance(additional, dict):
                validate_schema(item, additional, root=root, schemas=schemas, path=f"{path}.{key}")
    elif isinstance(value, list):
        assert "prefixItems" not in schema and "contains" not in schema
        if "minItems" in schema:
            assert len(value) >= schema["minItems"], f"{path}: fewer than minItems"
        if "items" in schema:
            for index, item in enumerate(value):
                validate_schema(
                    item,
                    schema["items"],
                    root=root,
                    schemas=schemas,
                    path=f"{path}[{index}]",
                )
    elif isinstance(value, str):
        if "minLength" in schema:
            assert len(value) >= schema["minLength"], f"{path}: shorter than minLength"
        if "maxLength" in schema:
            assert len(value) <= schema["maxLength"], f"{path}: longer than maxLength"
        if "pattern" in schema:
            assert re.fullmatch(schema["pattern"], value), (
                f"{path}: {value!r} does not match {schema['pattern']}"
            )
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        if isinstance(value, float):
            assert math.isfinite(value), f"{path}: non-finite number {value!r}"
        if "minimum" in schema:
            assert value >= schema["minimum"], f"{path}: below minimum"
        if "maximum" in schema:
            assert value <= schema["maximum"], f"{path}: above maximum"


def validate_against(name: str, value: Any) -> None:
    schema = SCHEMAS[name]
    validate_schema(value, schema, root=schema)


def target() -> dict[str, Any]:
    return {"kind": "window", "address": "0xabc", "observation_seq": 8123}


def test_vendored_protocol_records_match_files_and_notices() -> None:
    xml = ROOT / "proto" / "xml"
    records = (xml / "README.md").read_text()
    rows = re.findall(
        r"^\| `([^`]+\.xml)` \| https://\S+ \| `[0-9a-f]{40}` \| `[^`]+` \| `([0-9a-f]{64})` \|$",
        records,
        re.MULTILINE,
    )
    assert len(rows) == 5
    assert {name for name, _ in rows} == {path.name for path in xml.glob("*.xml")}
    for name, digest in rows:
        data = (xml / name).read_bytes()
        assert hashlib.sha256(data).hexdigest() == digest, name
        assert b"<copyright>" in data
    for name in ("LICENSE-wayland-rs.txt", "LICENSE-hyprland-protocols.txt"):
        assert name in records and (xml / name).read_text().strip()


def test_shared_wire_cases_match_schema_and_rust() -> None:
    parsers = {
        "action": validate_action_value,
        "request": parse_request_value,
        "response": parse_response,
        "event": parse_event,
        "approval": parse_approval_capability,
        "surface": parse_surface_message,
        "handle": parse_session_handle,
    }
    for kind, valid, value in load_json(FIXTURES / "wire-cases.json"):
        parser = parsers[kind]
        schema = f"urn:skynet:proto:v1:{kind}"
        if valid:
            if schema in SCHEMAS:
                validate_against(schema, value)
            parsed = parser(value)
            if kind == "request":
                assert json.loads(encode_frame(parsed)) == value
        else:
            if schema in SCHEMAS:
                with pytest.raises(AssertionError):
                    validate_against(schema, value)
            with pytest.raises(ProtocolError):
                parser(value)
    numbers = (FIXTURES / "canonical-numbers.json").read_bytes().strip()
    assert canonical_json_bytes(json.loads(numbers)) == numbers
    with pytest.raises(ProtocolError):
        parse_json_bounded("1e999")


def test_frame_fixture_has_exact_metadata() -> None:
    metadata = load_json(FIXTURES / "valid-frame.json")
    schema = "urn:skynet:proto:v1:frame"
    validate_against(schema, metadata)
    for key in metadata:
        with pytest.raises(AssertionError):
            validate_against(schema, {k: v for k, v in metadata.items() if k != key})
    for change in ({"seq": 0}, {"lease": "lease-0"}, {"ts": math.inf}, {"extra": 1}):
        with pytest.raises(AssertionError):
            validate_against(schema, metadata | change)


def test_schema_files_are_versioned_and_fixtures_validate() -> None:
    assert set(SCHEMAS) == {
        "urn:skynet:proto:v1:action",
        "urn:skynet:proto:v1:request",
        "urn:skynet:proto:v1:response",
        "urn:skynet:proto:v1:event",
        "urn:skynet:proto:v1:approval",
        "urn:skynet:proto:v1:frame",
    }
    for schema in SCHEMAS.values():
        assert schema["$schema"] == "https://json-schema.org/draft/2020-12/schema"

    valid_action = load_json(FIXTURES / "valid-action.json")
    validate_against("urn:skynet:proto:v1:action", valid_action)
    with pytest.raises(AssertionError):
        validate_against("urn:skynet:proto:v1:action", load_json(FIXTURES / "invalid-action.json"))

    valid_request = load_json(FIXTURES / "valid-request.json")
    validate_against("urn:skynet:proto:v1:request", valid_request)
    bad_op = dict(valid_request, op="confirmation.approve")
    with pytest.raises(AssertionError):
        validate_against("urn:skynet:proto:v1:request", bad_op)
    missing_handle = {k: v for k, v in valid_request.items() if k != "session_handle"}
    with pytest.raises(AssertionError):
        validate_against("urn:skynet:proto:v1:request", missing_handle)
    extra_payload = dict(
        valid_request,
        op="session.start",
        session_handle=None,
        payload={"surprise": True},
    )
    with pytest.raises(AssertionError):
        validate_against("urn:skynet:proto:v1:request", extra_payload)

    valid_response = load_json(FIXTURES / "valid-response.json")
    validate_against("urn:skynet:proto:v1:response", valid_response)
    both = dict(valid_response, error={"code": "schema_invalid", "message": "x"})
    with pytest.raises(AssertionError):
        validate_against("urn:skynet:proto:v1:response", both)
    neither = {"id": "r1", "ok": False}
    with pytest.raises(AssertionError):
        validate_against("urn:skynet:proto:v1:response", neither)

    valid_event = load_json(FIXTURES / "valid-event.json")
    validate_against("urn:skynet:proto:v1:event", valid_event)

    valid_approval = load_json(FIXTURES / "valid-approval.json")
    validate_against("urn:skynet:proto:v1:approval", valid_approval)
    missing_nonce = {k: v for k, v in valid_approval.items() if k != "nonce"}
    with pytest.raises(AssertionError):
        validate_against("urn:skynet:proto:v1:approval", missing_nonce)

    canonical = load_json(FIXTURES / "canonical-action.json")
    validate_against("urn:skynet:proto:v1:action", canonical["proposal"])


def test_event_schema_tags_match_python_models_and_dotted_wire_contract() -> None:
    event_schema = SCHEMAS["urn:skynet:proto:v1:event"]
    tags = {branch["properties"]["event"]["const"] for branch in event_schema["oneOf"]}
    expected = {
        "session.started",
        "session.revoked",
        "session.ended",
        "confirmation.requested",
        "confirmation.resolved",
        "action.done",
        "error",
        "frame.ready",
    }
    assert tags == expected
    session_id = "sess_" + "a" * 32
    confirmation_id = "conf_" + "b" * 32
    events = [
        {"event": "session.started", "session_id": session_id},
        {"event": "session.revoked", "session_id": session_id},
        {"event": "session.ended", "session_id": session_id},
        {
            "event": "confirmation.requested",
            "confirmation_id": confirmation_id,
            "action_hash": "c" * 64,
            "target": target(),
            "observation_seq": 8123,
            "expires_at": 2_000_000_000,
        },
        {
            "event": "confirmation.resolved",
            "confirmation_id": confirmation_id,
            "approved": True,
            "executed": False,
        },
        {"event": "action.done", "id": "a42", "ok": True, "ms": 7},
        {"event": "error", "code": "policy_denied", "msg": "denied"},
        {"event": "frame.ready", "target": target(), "seq": 8124},
    ]
    for event in events:
        validate_against("urn:skynet:proto:v1:event", event)
        parsed = parse_event(event)
        assert parsed.model_dump(mode="json", exclude_none=True) == event
    with pytest.raises(ProtocolError):
        parse_event({"event": "session.started", "session_id": "bad"})


def test_request_schema_ops_match_python_and_wire_constants() -> None:
    request_schema = SCHEMAS["urn:skynet:proto:v1:request"]
    assert request_schema["properties"]["op"]["enum"] == list(OPS)
    response_schema = SCHEMAS["urn:skynet:proto:v1:response"]
    response_codes = response_schema["$defs"]["error"]["properties"]["code"]["enum"]
    assert "unknown_op" in response_codes
    assert "unauthorized_peer" in response_codes
    assert "replayed_approval" in response_codes


def test_python_wire_parsers_accept_fixtures_and_canonical_hash_matches() -> None:
    valid_request = load_json(FIXTURES / "valid-request.json")
    request = parse_request_line(json.dumps(valid_request))
    assert request.op == "action.propose"
    assert request.to_json() == valid_request
    assert parse_request_value(valid_request) == request

    valid_response = load_json(FIXTURES / "valid-response.json")
    response = parse_response(valid_response)
    assert response.ok
    assert response.result is not None
    assert response.error is None

    valid_event = load_json(FIXTURES / "valid-event.json")
    assert parse_event(valid_event).event == "session.started"

    valid_approval = load_json(FIXTURES / "valid-approval.json")
    capability = parse_approval_capability(valid_approval)
    assert capability.action_hash == valid_approval["action_hash"]
    assert re.fullmatch(CONFIRMATION_ID_PATTERN, "conf_" + "a" * 32)

    canonical = load_json(FIXTURES / "canonical-action.json")
    proposal = validate_action_value(canonical["proposal"])
    assert canonical_action_bytes(proposal).decode("utf-8") == canonical["canonical_json"]
    assert action_hash(proposal) == canonical["action_hash"]


def test_malformed_depth_size_and_non_finite_frames_are_rejected() -> None:
    with pytest.raises(ProtocolError) as invalid:
        parse_json_bounded("{not-json")
    assert invalid.value.code == "invalid_json"
    assert invalid.value.fatal

    nested: Any = 0
    for _ in range(MAX_JSON_DEPTH + 1):
        nested = [nested]
    with pytest.raises(ProtocolError) as depth:
        parse_json_bounded(json.dumps(nested))
    assert depth.value.code == "depth_exceeded"
    assert depth.value.fatal

    with pytest.raises(ProtocolError) as oversized:
        parse_json_bounded("x" * (MAX_FRAME_BYTES + 1))
    assert oversized.value.code == "frame_too_large"
    assert oversized.value.fatal

    with pytest.raises(ProtocolError) as non_finite:
        parse_json_bounded('{"v": NaN}')
    assert non_finite.value.code == "invalid_json"


@pytest.mark.parametrize(
    "line", ['{"id":"first","id":"second"}', r'{"payload":[{"x":1,"\u0078":2}]}']
)
def test_wire_parser_rejects_duplicate_members(line: str) -> None:
    with pytest.raises(ProtocolError) as duplicate:
        parse_json_bounded(line)
    assert duplicate.value.code == "invalid_json"
    assert duplicate.value.fatal


def test_unknown_ops_effects_and_out_of_range_values_are_classified() -> None:
    valid_request = load_json(FIXTURES / "valid-request.json")
    unknown_op = dict(valid_request, op="confirmation.approve")
    with pytest.raises(ProtocolError) as error:
        parse_request_line(json.dumps(unknown_op))
    assert error.value.code == "unknown_op"

    valid_action = load_json(FIXTURES / "valid-action.json")
    unknown_effect = dict(valid_action, effect="teleport")
    with pytest.raises(ProtocolError) as effect_error:
        validate_action_value(unknown_effect)
    assert effect_error.value.code == "unknown_effect"

    unknown_action = dict(valid_action, action="cosmic_ray")
    with pytest.raises(ProtocolError) as action_error:
        validate_action_value(unknown_action)
    assert action_error.value.code == "unknown_action"

    out_of_range = dict(valid_action, x=1.5)
    with pytest.raises(ProtocolError) as range_error:
        validate_action_value(out_of_range)
    assert range_error.value.code == "out_of_range"

    assert ActionProposal.model_validate(valid_action) is not None


def test_surface_message_parsing_is_strict() -> None:
    open_message = {
        "type": "confirmation.open",
        "confirmation_session_id": "conf_" + "a" * 32,
        "card": {
            "action_id": "a42",
            "action_hash": "b" * 64,
            "target": target(),
            "observation_seq": 8123,
            "expires_at": 2_000_000_000,
            "summary": "unknown raw click on window 0xabc",
        },
    }
    assert parse_surface_message(open_message).type == "confirmation.open"
    ready = {
        "type": "confirmation.ready",
        "confirmation_session_id": "conf_" + "a" * 32,
        "pid": 1234,
    }
    assert parse_surface_message(ready).type == "confirmation.ready"
    decision = {
        "type": "confirmation.decision",
        "confirmation_session_id": "conf_" + "a" * 32,
        "decision": "approve",
    }
    assert parse_surface_message(decision).type == "confirmation.decision"
    with pytest.raises(ProtocolError):
        parse_surface_message(dict(ready, extra=True))
    with pytest.raises(ProtocolError):
        parse_surface_message(dict(ready, type="confirmation.unknown"))


def test_validate_schema_enforces_min_items_finite_numbers_and_full_pattern() -> None:
    with pytest.raises(AssertionError):
        validate_schema([], {"type": "array", "minItems": 1})
    validate_schema(["Return"], {"type": "array", "minItems": 1, "items": {"type": "string"}})

    empty_keys_action = {
        "v": 1,
        "id": "k1",
        "action": "key",
        "target": target(),
        "keys": [],
        "effect": "unknown",
        "timeout_ms": 1000,
    }
    with pytest.raises(AssertionError):
        validate_against("urn:skynet:proto:v1:action", empty_keys_action)

    for bad_number in (math.nan, math.inf, -math.inf):
        with pytest.raises(AssertionError):
            validate_schema(bad_number, {"type": "number"})
    validate_schema(10**400, {"type": "integer"})

    with pytest.raises(AssertionError):
        validate_schema("a" * 64 + "\n", {"type": "string", "pattern": "^[0-9a-f]{64}$"})
    with pytest.raises(AssertionError):
        validate_against(
            "urn:skynet:proto:v1:event",
            {"event": "session.started", "session_id": "sess_" + "a" * 32 + "\n"},
        )
