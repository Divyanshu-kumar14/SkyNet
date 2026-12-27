"""Versioned protocol v1 wire types, bounded JSONL frames, and canonical hashing."""

from __future__ import annotations

import hashlib
import json
import math
import re
from typing import Annotated, Any, Literal, Self, cast

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from .action import ActionProposal, Target

MAX_FRAME_BYTES = 64 * 1024
MAX_JSON_DEPTH = 16
MAX_FDS_PER_FRAME = 8
MAX_REQUEST_ID_LEN = 128
JSON_U64_MAX = 2**64 - 1
JSON_U32_MAX = 2**32 - 1

SESSION_ID_PATTERN = r"^sess_[0-9a-f]{32}\z"
CONFIRMATION_ID_PATTERN = r"^conf_[0-9a-f]{32}\z"
CONNECTION_LEASE_PATTERN = r"^conn_[0-9a-f]{32}\z"
HASH_PATTERN = r"^[0-9a-f]{64}\z"
REQUEST_ID_PATTERN = r"^[A-Za-z0-9._:-]{1,128}\z"
LEASE_PATTERN = r"^lease-[1-9][0-9]*\z"

_SESSION_ID_RE = re.compile(SESSION_ID_PATTERN)
_CONFIRMATION_ID_RE = re.compile(CONFIRMATION_ID_PATTERN)
_HASH_RE = re.compile(HASH_PATTERN)
_REQUEST_ID_RE = re.compile(REQUEST_ID_PATTERN)
_LEASE_RE = re.compile(LEASE_PATTERN)

type Op = Literal[
    "session.start",
    "session.end",
    "session.rebind",
    "session.status",
    "context.get",
    "action.propose",
    "frame.get",
    "frame.release",
]
OPS: tuple[Op, ...] = (
    "session.start",
    "session.end",
    "session.rebind",
    "session.status",
    "context.get",
    "action.propose",
    "frame.get",
    "frame.release",
)

type ErrorCode = Literal[
    "invalid_json",
    "frame_too_large",
    "depth_exceeded",
    "schema_invalid",
    "duplicate_id",
    "unknown_op",
    "unknown_action",
    "unknown_effect",
    "out_of_range",
    "unauthorized_peer",
    "session_invalid",
    "session_not_active",
    "session_exists",
    "rebind_unauthorized",
    "recovery_rejected",
    "budget_exhausted",
    "policy_denied",
    "confirmation_pending",
    "confirmation_unavailable",
    "stale_target",
    "replayed_approval",
    "unknown_lease",
    "no_fresh_frame",
    "unsupported_descriptor",
    "injection_suspended",
    "transport_error",
    "internal",
]

type ApprovalChoice = Literal["approve", "deny"]


class ProtocolError(Exception):
    """A classified wire or validation failure."""

    def __init__(
        self,
        code: ErrorCode,
        message: str,
        *,
        fatal: bool = False,
        request_id: str | None = None,
    ) -> None:
        super().__init__(message)
        self.code: ErrorCode = code
        self.message = message
        self.fatal = fatal
        self.request_id = request_id


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


class SessionBudget(_StrictModel):
    """Daemon-authoritative session budget limits."""

    max_steps: Annotated[int, Field(ge=1, le=JSON_U64_MAX)] = 40
    max_seconds: Annotated[int, Field(ge=1, le=JSON_U64_MAX)] = 300
    max_cloud_calls: Annotated[int, Field(ge=0, le=JSON_U64_MAX)] = 10
    action_rate_per_s: Annotated[int, Field(ge=1, le=JSON_U64_MAX)] = 10
    max_consecutive_failures: Annotated[int, Field(ge=1, le=JSON_U64_MAX)] = 3
    max_typed_chars_per_action: Annotated[int, Field(ge=0, le=JSON_U64_MAX)] = 4000


class SessionHandle(_StrictModel):
    """Daemon-issued session handle. Raw recovery tokens are never stored here."""

    id: Annotated[str, Field(pattern=SESSION_ID_PATTERN)]
    recovery_token_hash: Annotated[str, Field(pattern=HASH_PATTERN)]
    started_at: Annotated[int, Field(ge=0, le=JSON_U64_MAX)]
    budget: SessionBudget

    @model_validator(mode="after")
    def _complete_budget(self) -> Self:
        if self.budget.model_fields_set != set(SessionBudget.model_fields):
            raise ValueError("daemon session budget must include every limit")
        return self


class ApprovalCapability(_StrictModel):
    """Single-use daemon-issued approval capability."""

    action_hash: Annotated[str, Field(pattern=HASH_PATTERN)]
    target: Target
    observation_seq: Annotated[int, Field(ge=0, le=JSON_U64_MAX)]
    expires_at: Annotated[int, Field(ge=1, le=JSON_U64_MAX)]
    nonce: Annotated[str, Field(pattern=HASH_PATTERN)]

    @model_validator(mode="after")
    def _sequence_matches_target(self) -> Self:
        if self.target.observation_seq != self.observation_seq:
            raise ValueError("capability observation_seq must match target.observation_seq")
        return self


class Request(_StrictModel):
    """Request envelope: `{id, op, session_handle, payload}`."""

    id: Annotated[str, Field(pattern=REQUEST_ID_PATTERN)]
    op: Op
    session_handle: Annotated[str, Field(pattern=SESSION_ID_PATTERN)] | None
    payload: dict[str, Any]

    @model_validator(mode="after")
    def _contract(self) -> Self:
        _validate_request_contract(self.op, self.session_handle, self.payload, request_id=self.id)
        return self

    def to_json(self) -> dict[str, Any]:
        return self.model_dump(mode="json")


class ResponseError(_StrictModel):
    code: ErrorCode
    message: Annotated[str, Field(min_length=1)]


class Response(_StrictModel):
    """Response envelope: success has `result`, failure has `error`."""

    id: Annotated[str, Field(pattern=REQUEST_ID_PATTERN)]
    ok: bool
    result: Any | None = None
    error: ResponseError | None = None

    @model_validator(mode="after")
    def _exactly_one(self) -> Self:
        if self.ok:
            if self.result is None or "error" in self.model_fields_set:
                raise ValueError("successful response must contain result and no error")
        elif "result" in self.model_fields_set or self.error is None:
            raise ValueError("failed response must contain error and no result")
        return self


class EventBase(_StrictModel):
    pass


class SessionStartedEvent(EventBase):
    event: Literal["session.started"]
    session_id: Annotated[str, Field(pattern=SESSION_ID_PATTERN)]


class SessionRevokedEvent(EventBase):
    event: Literal["session.revoked"]
    session_id: Annotated[str, Field(pattern=SESSION_ID_PATTERN)]


class SessionEndedEvent(EventBase):
    event: Literal["session.ended"]
    session_id: Annotated[str, Field(pattern=SESSION_ID_PATTERN)]


class ConfirmationRequestedEvent(EventBase):
    event: Literal["confirmation.requested"]
    confirmation_id: Annotated[str, Field(pattern=CONFIRMATION_ID_PATTERN)]
    action_hash: Annotated[str, Field(pattern=HASH_PATTERN)]
    target: Target
    observation_seq: Annotated[int, Field(ge=0, le=JSON_U64_MAX)]
    expires_at: Annotated[int, Field(ge=1, le=JSON_U64_MAX)]


class ConfirmationResolvedEvent(EventBase):
    event: Literal["confirmation.resolved"]
    confirmation_id: Annotated[str, Field(pattern=CONFIRMATION_ID_PATTERN)]
    approved: bool
    executed: bool


class ActionDoneEvent(EventBase):
    event: Literal["action.done"]
    id: Annotated[str, Field(min_length=1)]
    ok: bool
    ms: Annotated[int, Field(ge=0, le=JSON_U64_MAX)]


class ErrorEvent(EventBase):
    event: Literal["error"]
    code: ErrorCode
    msg: Annotated[str, Field(min_length=1)]


class FrameReadyEvent(EventBase):
    event: Literal["frame.ready"]
    target: Target
    seq: Annotated[int, Field(ge=1, le=JSON_U64_MAX)]


type Event = (
    SessionStartedEvent
    | SessionRevokedEvent
    | SessionEndedEvent
    | ConfirmationRequestedEvent
    | ConfirmationResolvedEvent
    | ActionDoneEvent
    | ErrorEvent
    | FrameReadyEvent
)

_EVENT_MODELS: dict[str, type[EventBase]] = {
    "session.started": SessionStartedEvent,
    "session.revoked": SessionRevokedEvent,
    "session.ended": SessionEndedEvent,
    "confirmation.requested": ConfirmationRequestedEvent,
    "confirmation.resolved": ConfirmationResolvedEvent,
    "action.done": ActionDoneEvent,
    "error": ErrorEvent,
    "frame.ready": FrameReadyEvent,
}


def parse_event(value: dict[str, Any]) -> Event:
    """Parse a server-pushed event by its tag."""

    tag = value.get("event")
    if not isinstance(tag, str) or tag not in _EVENT_MODELS:
        raise ProtocolError("schema_invalid", f"unknown event tag {tag!r}")
    model = _EVENT_MODELS[tag]
    try:
        return cast(Event, model.model_validate(value))
    except ValidationError as exc:
        raise ProtocolError("schema_invalid", str(exc)) from exc


class _SurfaceOpen(_StrictModel):
    type: Literal["confirmation.open"]
    confirmation_session_id: Annotated[str, Field(pattern=CONFIRMATION_ID_PATTERN)]
    card: ConfirmationCard


class _SurfaceReady(_StrictModel):
    type: Literal["confirmation.ready"]
    confirmation_session_id: Annotated[str, Field(pattern=CONFIRMATION_ID_PATTERN)]
    pid: Annotated[int, Field(ge=1, le=JSON_U32_MAX)]


class _SurfaceDecision(_StrictModel):
    type: Literal["confirmation.decision"]
    confirmation_session_id: Annotated[str, Field(pattern=CONFIRMATION_ID_PATTERN)]
    decision: ApprovalChoice


class ConfirmationCard(_StrictModel):
    action_id: str
    action_hash: Annotated[str, Field(pattern=HASH_PATTERN)]
    target: Target
    observation_seq: Annotated[int, Field(ge=0, le=JSON_U64_MAX)]
    expires_at: Annotated[int, Field(ge=1, le=JSON_U64_MAX)]
    summary: str


type SurfaceMessage = _SurfaceOpen | _SurfaceReady | _SurfaceDecision


def parse_surface_message(value: dict[str, Any]) -> SurfaceMessage:
    tag = value.get("type")
    models: dict[str, type[BaseModel]] = {
        "confirmation.open": _SurfaceOpen,
        "confirmation.ready": _SurfaceReady,
        "confirmation.decision": _SurfaceDecision,
    }
    if not isinstance(tag, str) or tag not in models:
        raise ProtocolError("schema_invalid", "unknown confirmation surface message")
    try:
        return cast(SurfaceMessage, models[tag].model_validate(value))
    except ValidationError as exc:
        raise ProtocolError("schema_invalid", str(exc)) from exc


def is_session_id(value: str) -> bool:
    return _SESSION_ID_RE.fullmatch(value) is not None


def is_confirmation_id(value: str) -> bool:
    return _CONFIRMATION_ID_RE.fullmatch(value) is not None


def is_hex_digest(value: str) -> bool:
    return _HASH_RE.fullmatch(value) is not None


def json_depth(value: Any) -> int:
    """Return the nesting depth of a JSON value (scalars are depth 1)."""

    maximum = 0
    stack: list[tuple[Any, int]] = [(value, 1)]
    while stack:
        current, depth = stack.pop()
        if depth > maximum:
            maximum = depth
        if isinstance(current, dict):
            for item in current.values():
                stack.append((item, depth + 1))
        elif isinstance(current, list):
            for item in current:
                stack.append((item, depth + 1))
    return maximum


def _reject_constant(value: str) -> Any:
    raise ValueError(f"non-finite JSON constant {value}")


def _finite_float(token: str) -> float:
    value = float(token)
    if not math.isfinite(value):
        raise ValueError("JSON number outside finite range")
    return value


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON object member")
        result[key] = value
    return result


def parse_json_bounded(line: str, *, max_frame_bytes: int = MAX_FRAME_BYTES) -> Any:
    """Parse a bounded JSONL frame, rejecting invalid JSON, excess depth, and oversize input."""

    encoded = line.encode("utf-8")
    if len(encoded) > max_frame_bytes:
        raise ProtocolError(
            "frame_too_large",
            f"frame is {len(encoded)} bytes (max {max_frame_bytes})",
            fatal=True,
        )
    if not line.strip():
        raise ProtocolError("invalid_json", "empty frame", fatal=True)
    try:
        value = json.loads(
            line,
            parse_constant=_reject_constant,
            parse_float=_finite_float,
            object_pairs_hook=_unique_object,
        )
    except RecursionError as exc:
        raise ProtocolError("depth_exceeded", "JSON exceeds decoder depth", fatal=True) from exc
    except (json.JSONDecodeError, ValueError) as exc:
        raise ProtocolError("invalid_json", str(exc), fatal=True) from exc
    depth = json_depth(value)
    if depth > MAX_JSON_DEPTH:
        raise ProtocolError(
            "depth_exceeded",
            f"JSON depth {depth} exceeds {MAX_JSON_DEPTH}",
            fatal=True,
        )
    return value


def encode_frame(
    value: BaseModel | dict[str, Any] | list[Any],
    *,
    max_frame_bytes: int = MAX_FRAME_BYTES,
) -> str:
    """Encode a value as one compact JSON frame without the trailing newline."""

    if isinstance(value, Request):
        payload: Any = value.to_json()
    elif isinstance(value, BaseModel):
        payload = value.model_dump(mode="json", by_alias=True, exclude_none=True)
    else:
        payload = value
    try:
        encoded = json.dumps(
            payload,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        )
    except (TypeError, ValueError) as exc:
        raise ProtocolError("schema_invalid", str(exc)) from exc
    if len(encoded.encode("utf-8")) > max_frame_bytes:
        raise ProtocolError("frame_too_large", "encoded frame exceeds maximum size")
    if "\n" in encoded:
        raise ProtocolError("internal", "encoded JSON unexpectedly contains a newline")
    return encoded


def canonical_json_bytes(value: Any) -> bytes:
    """Compact canonical JSON bytes: sorted keys, UTF-8, no NaN/Infinity."""

    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")


def canonical_action_bytes(proposal: ActionProposal) -> bytes:
    """Canonical bytes of a validated action proposal (matches the Rust daemon)."""

    return canonical_json_bytes(proposal.model_dump(by_alias=True, exclude_none=True))


def action_hash(proposal: ActionProposal) -> str:
    """SHA-256 hex digest of the canonical action bytes."""

    return hashlib.sha256(canonical_action_bytes(proposal)).hexdigest()


def _validate_request_contract(
    op: Op,
    session_handle: str | None,
    payload: dict[str, Any],
    *,
    request_id: str | None,
) -> None:
    def fail(code: ErrorCode, message: str) -> ProtocolError:
        return ProtocolError(code, message, request_id=request_id)

    if op == "session.start":
        if session_handle is not None:
            raise fail("schema_invalid", "session.start must not carry a session_handle")
        if set(payload) - {"task_fencing", "capture_on_demand"} or any(
            type(value) is not bool for value in payload.values()
        ):
            raise fail("schema_invalid", "invalid session.start payload")
        return
    if op in ("session.end", "session.status", "context.get"):
        if payload:
            raise fail("schema_invalid", f"{op} payload must be empty")
        return
    if op == "session.rebind":
        if session_handle is None:
            raise fail("schema_invalid", "session.rebind requires a session_handle")
        _require_keys(payload, {"recovery_token"}, fail)
        token = payload["recovery_token"]
        if not isinstance(token, str) or not is_hex_digest(token):
            raise fail(
                "schema_invalid",
                "payload.recovery_token must be 64 lowercase hex characters",
            )
        return
    if op == "action.propose":
        if session_handle is None:
            raise fail("schema_invalid", "action.propose requires a session_handle")
        if set(payload) - {"action", "task_generation"} or "action" not in payload:
            raise fail("schema_invalid", "invalid action.propose payload")
        if "task_generation" in payload and not _is_int_in_range(
            payload["task_generation"], 1, JSON_U64_MAX
        ):
            raise fail("schema_invalid", "task_generation must be a positive integer")
        action = payload["action"]
        if not isinstance(action, dict):
            raise fail("schema_invalid", "payload.action must be an object")
        validate_action_value(action, request_id=request_id)
        return
    if op == "frame.get":
        if session_handle is None:
            raise fail("schema_invalid", "frame.get requires a session_handle")
        extra = set(payload) - {"fresh_after_seq", "max_width"}
        if extra:
            raise fail("schema_invalid", f"unknown payload field {sorted(extra)[0]!r}")
        fresh = payload.get("fresh_after_seq")
        if fresh is not None and not _is_int_in_range(fresh, 0, JSON_U64_MAX):
            raise fail("out_of_range", "fresh_after_seq must be a non-negative integer")
        width = payload.get("max_width")
        if width is not None and not _is_int_in_range(width, 1, JSON_U32_MAX):
            raise fail("out_of_range", "max_width must be in 1..=4294967295")
        return
    if op == "frame.release":
        if session_handle is None:
            raise fail("schema_invalid", "frame.release requires a session_handle")
        _require_keys(payload, {"seq", "lease"}, fail)
        if not _is_int_in_range(payload["seq"], 0, JSON_U64_MAX):
            raise fail("out_of_range", "payload.seq must be a u64")
        lease = payload["lease"]
        if not isinstance(lease, str) or _LEASE_RE.fullmatch(lease) is None:
            raise fail("schema_invalid", "payload.lease must match lease-<positive integer>")
        return


def _require_keys(
    payload: dict[str, Any],
    required: set[str],
    fail: Any,
) -> None:
    extra = set(payload) - required
    if extra:
        raise fail("schema_invalid", f"unknown payload field {sorted(extra)[0]!r}")
    for key in sorted(required):
        if key not in payload:
            raise fail("schema_invalid", f"payload.{key} is required")


def _is_int_in_range(value: Any, minimum: int, maximum: int) -> bool:
    return type(value) is int and minimum <= value <= maximum


def validate_action_value(
    value: dict[str, Any],
    *,
    request_id: str | None = None,
) -> ActionProposal:
    """Validate an action proposal with classified protocol error codes."""

    action_name = value.get("action")
    if not isinstance(action_name, str):
        raise ProtocolError(
            "schema_invalid",
            "action.action must be a string",
            request_id=request_id,
        )
    if action_name.startswith("adapter."):
        if re.fullmatch(r"adapter\.[a-z][a-z0-9_]*", action_name) is None:
            raise ProtocolError(
                "unknown_action",
                f"unknown action {action_name!r}",
                request_id=request_id,
            )
    elif action_name not in _KNOWN_ACTIONS:
        raise ProtocolError(
            "unknown_action",
            f"unknown action {action_name!r}",
            request_id=request_id,
        )
    effect = value.get("effect")
    if isinstance(effect, str) and effect not in _KNOWN_EFFECTS:
        raise ProtocolError(
            "unknown_effect",
            f"unknown effect {effect!r}",
            request_id=request_id,
        )
    for field in ("x", "y", "confidence"):
        candidate = value.get(field)
        if candidate is not None and not _normalized_value(candidate):
            raise ProtocolError(
                "out_of_range",
                f"{field} must be in 0..=1",
                request_id=request_id,
            )
    for field in ("from", "to", "anchor"):
        point = value.get(field)
        if isinstance(point, dict):
            for component in ("x", "y"):
                if component in point and not _normalized_value(point[component]):
                    raise ProtocolError(
                        "out_of_range",
                        f"{field}.{component} must be in 0..=1",
                        request_id=request_id,
                    )
    bbox = value.get("bbox")
    if isinstance(bbox, dict):
        for component in ("x", "y", "w", "h"):
            if component in bbox and not _normalized_value(bbox[component]):
                raise ProtocolError(
                    "out_of_range",
                    f"bbox.{component} must be in 0..=1",
                    request_id=request_id,
                )
    try:
        return ActionProposal.model_validate(value)
    except ValidationError as exc:
        code = _classify_action_error(exc)
        raise ProtocolError(code, str(exc), request_id=request_id) from exc


_KNOWN_ACTIONS = frozenset(
    {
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
    }
)
_KNOWN_EFFECTS = frozenset(
    {
        "unknown",
        "navigate",
        "launch",
        "focus",
        "workspace",
        "media",
        "send",
        "delete",
        "purchase",
        "upload",
        "share",
        "permission",
        "package_install",
    }
)


def _normalized_value(value: Any) -> bool:
    if isinstance(value, bool):
        return False
    if not isinstance(value, (int, float)):
        return False
    return 0.0 <= value <= 1.0


def _classify_action_error(exc: ValidationError) -> ErrorCode:
    for error in exc.errors():
        message = str(error.get("msg", ""))
        error_type = str(error.get("type", ""))
        if "unknown action" in message:
            return "unknown_action"
        if "effect" in error.get("loc", ()) and error_type == "literal_error":
            return "unknown_effect"
        if "must be at most" in message or "outside 0..=1" in message:
            return "out_of_range"
        if error_type in (
            "greater_than_equal",
            "less_than_equal",
            "greater_than",
            "less_than",
        ):
            return "out_of_range"
    return "schema_invalid"


def parse_request_line(line: str) -> Request:
    """Parse and validate one JSONL request line."""

    value = parse_json_bounded(line)
    if not isinstance(value, dict):
        raise ProtocolError("schema_invalid", "request must be an object")
    raw = value
    request_id = raw.get("id")
    if not isinstance(request_id, str):
        raise ProtocolError("schema_invalid", "request.id must be a string")
    if _REQUEST_ID_RE.fullmatch(request_id) is None:
        raise ProtocolError(
            "schema_invalid",
            "request.id must be 1..=128 characters of [A-Za-z0-9._:-]",
        )
    allowed_fields = {"id", "op", "session_handle", "payload"}
    extra_fields = set(raw) - allowed_fields
    if extra_fields:
        raise ProtocolError(
            "schema_invalid",
            f"unknown request field {sorted(extra_fields)[0]!r}",
            request_id=request_id,
        )
    op = raw.get("op")
    if not isinstance(op, str):
        raise ProtocolError("schema_invalid", "request.op must be a string", request_id=request_id)
    if op not in OPS:
        raise ProtocolError("unknown_op", f"unknown operation {op!r}", request_id=request_id)
    if "session_handle" not in raw:
        raise ProtocolError(
            "schema_invalid",
            "request.session_handle is required",
            request_id=request_id,
        )
    handle = raw["session_handle"]
    if handle is not None and (not isinstance(handle, str) or not is_session_id(handle)):
        raise ProtocolError(
            "schema_invalid",
            "session_handle must be null or match sess_<32 hex>",
            request_id=request_id,
        )
    payload = raw.get("payload")
    if not isinstance(payload, dict):
        raise ProtocolError(
            "schema_invalid",
            "request.payload must be an object",
            request_id=request_id,
        )
    _validate_request_contract(op, handle, payload, request_id=request_id)
    return Request(
        id=request_id,
        op=op,
        session_handle=handle,
        payload=payload,
    )


def parse_request_value(value: dict[str, Any]) -> Request:
    return parse_request_line(encode_frame(value))


def parse_response(value: dict[str, Any]) -> Response:
    try:
        return Response.model_validate(value)
    except ValidationError as exc:
        raise ProtocolError("schema_invalid", str(exc)) from exc


def parse_session_handle(value: dict[str, Any]) -> SessionHandle:
    try:
        return SessionHandle.model_validate(value)
    except ValidationError as exc:
        raise ProtocolError("schema_invalid", str(exc)) from exc


def parse_approval_capability(value: dict[str, Any]) -> ApprovalCapability:
    try:
        return ApprovalCapability.model_validate(value)
    except ValidationError as exc:
        raise ProtocolError("schema_invalid", str(exc)) from exc
