"""Validated protocol v1 action proposals."""

from __future__ import annotations

import json
import re
from typing import Annotated, Any, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

SCHEMA_VERSION = 1
MAX_TEXT_CHARS = 4000
MAX_WAIT_MS = 5000
JSON_U64_MAX = 2**64 - 1
JSON_U32_MAX = 2**32 - 1

_ADAPTER_ACTION = re.compile(r"adapter\.[a-z][a-z0-9_]*\Z")

type Effect = Literal[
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
]
type Button = Literal["left", "right", "middle"]
type Normalized = Annotated[float, Field(ge=0.0, le=1.0)]
type SchemaVersion = Annotated[int, Field(ge=1, le=1)]
type JsonU64 = Annotated[int, Field(ge=0, le=JSON_U64_MAX)]
type TimeoutMs = Annotated[int, Field(ge=1, le=60_000)]
type ScrollDelta = Annotated[float, Field(ge=-100, le=100)]
type DurationMs = Annotated[int, Field(ge=1, le=JSON_U64_MAX)]
type Count = Annotated[int, Field(ge=1, le=2)]
type WaitMs = Annotated[int, Field(ge=0, le=MAX_WAIT_MS)]
type WorkspaceId = Annotated[int, Field(ge=1, le=JSON_U32_MAX)]

# Action name -> (allowed fields, required fields). Common fields (`v`, `id`,
# `action`, `target`, `effect`, `expect`, `confidence`, `timeout_ms`) are
# handled separately.
_ACTION_SPECS: dict[str, tuple[frozenset[str], frozenset[str]]] = {
    "move": (frozenset({"x", "y"}), frozenset({"x", "y"})),
    "click": (
        frozenset({"x", "y", "button", "count"}),
        frozenset({"x", "y", "button", "count"}),
    ),
    "scroll": (
        frozenset({"x", "y", "dx", "dy"}),
        frozenset({"x", "y", "dx", "dy"}),
    ),
    "type": (frozenset({"text"}), frozenset({"text"})),
    "key": (frozenset({"keys"}), frozenset({"keys"})),
    "drag": (
        frozenset({"from", "to", "duration_ms"}),
        frozenset({"from", "to", "duration_ms"}),
    ),
    "wait": (frozenset({"ms"}), frozenset({"ms"})),
    "focus_window": (
        frozenset({"class", "address"}),
        frozenset(),
    ),
    "launch": (frozenset({"command"}), frozenset({"command"})),
    "terminal.command": (
        frozenset({"utf8_command_with_enter"}),
        frozenset({"utf8_command_with_enter"}),
    ),
    "run_program": (
        frozenset({"executable", "argv", "shell"}),
        frozenset({"executable", "argv", "shell"}),
    ),
    "overlay.point": (
        frozenset({"x", "y", "label"}),
        frozenset({"x", "y", "label"}),
    ),
    "overlay.circle": (
        frozenset({"bbox", "label"}),
        frozenset({"bbox", "label"}),
    ),
    "overlay.text": (
        frozenset({"text", "anchor"}),
        frozenset({"text", "anchor"}),
    ),
    "overlay.clear": (frozenset(), frozenset()),
    "stop": (frozenset(), frozenset()),
}


def action_capabilities() -> list[dict[str, Any]]:
    """Publish the same argument contract that validates the wire proposal."""
    capabilities = []
    for action, (allowed, required) in _ACTION_SPECS.items():
        spatial = action in {"move", "click", "scroll", "drag"}
        if action == "wait":
            impact = "none"
        elif action.startswith("overlay."):
            impact = "overlay_state"
        elif action == "stop":
            impact = "session_state"
        elif action in {"move", "focus_window"}:
            impact = "desktop_state"
        else:
            impact = "unknown"
        capabilities.append(
            {
                "action": action,
                "arguments": sorted(allowed),
                "required": sorted(required),
                "exactly_one": ["address", "class"] if action == "focus_window" else [],
                "requires": ["fresh_target", "grounded_region"] if spatial else ["fresh_target"],
                "effect": "unknown",
                "side_effect": impact,
                "authority": "daemon_policy",
            }
        )
    return capabilities


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


class Point(_StrictModel):
    """A normalized point inside an observation target."""

    x: Normalized
    y: Normalized


class Bbox(_StrictModel):
    """A normalized bounding box inside an observation target."""

    x: Normalized
    y: Normalized
    w: Normalized
    h: Normalized


class Target(_StrictModel):
    """Identity of the exact observation target an action refers to."""

    kind: Literal["window", "monitor"]
    address: str | None = Field(default=None, exclude_if=lambda value: value is None)
    connector: str | None = Field(default=None, exclude_if=lambda value: value is None)
    observation_seq: JsonU64

    @model_validator(mode="after")
    def _identity_matches_kind(self) -> Self:
        if any(getattr(self, key) is None for key in self.model_fields_set):
            raise ValueError("optional target fields must be omitted instead of null")
        if self.kind == "window":
            _require_non_empty(self.address, "target.address")
            if self.connector is not None:
                raise ValueError("target.connector is not valid for a window target")
        else:
            _require_non_empty(self.connector, "target.connector")
            if self.address is not None:
                raise ValueError("target.address is not valid for a monitor target")
        return self


class Expectation(_StrictModel):
    """Machine-checkable post-condition predicates."""

    active_window_class: str | None = None
    title_contains: str | None = None
    workspace: WorkspaceId | None = None
    fixture_state: str | None = None

    @model_validator(mode="after")
    def _has_predicate(self) -> Self:
        if (
            self.active_window_class is None
            and self.title_contains is None
            and self.workspace is None
            and self.fixture_state is None
        ):
            raise ValueError("expectation must contain at least one predicate")
        if self.active_window_class is not None:
            _require_non_empty(self.active_window_class, "expect.active_window_class")
        if self.title_contains is not None:
            _require_non_empty(self.title_contains, "expect.title_contains")
        if self.fixture_state is not None:
            _require_non_empty(self.fixture_state, "expect.fixture_state")
        return self


class ActionProposal(_StrictModel):
    """A schema version 1 action proposal.

    Raw input actions must use ``effect="unknown"``. Only daemon-trusted
    ``adapter.*`` actions may declare a verified effect, and they must carry
    their canonical ``parameters``.
    """

    v: SchemaVersion
    id: str = Field(min_length=1)
    action: str
    target: Target
    x: Normalized | None = None
    y: Normalized | None = None
    dx: ScrollDelta | None = None
    dy: ScrollDelta | None = None
    text: str | None = None
    keys: list[str] | None = None
    from_: Point | None = Field(default=None, alias="from")
    to: Point | None = None
    duration_ms: DurationMs | None = None
    ms: WaitMs | None = None
    window_class: str | None = Field(default=None, alias="class")
    address: str | None = None
    command: str | None = None
    executable: str | None = None
    argv: list[str] | None = None
    shell: bool | None = None
    utf8_command_with_enter: str | None = None
    parameters: dict[str, Any] | None = None
    label: str | None = None
    bbox: Bbox | None = None
    anchor: Point | None = None
    button: Button | None = None
    count: Count | None = None
    effect: Effect
    expect: Expectation | None = None
    confidence: Normalized | None = None
    timeout_ms: TimeoutMs

    @model_validator(mode="before")
    @classmethod
    def _omit_absent_fields(cls, value: Any) -> Any:
        # Internal builders may construct Expectation with optional arguments.
        # Serialized proposals must omit absent fields, including predicates.
        if isinstance(value, dict):
            expect = value.get("expect")
            if any(v is None for v in value.values()) or (
                isinstance(expect, dict) and any(v is None for v in expect.values())
            ):
                raise ValueError("optional action fields must be omitted instead of null")
        return value

    def _presence(self) -> dict[str, bool]:
        return {
            "x": self.x is not None,
            "y": self.y is not None,
            "dx": self.dx is not None,
            "dy": self.dy is not None,
            "text": self.text is not None,
            "keys": self.keys is not None,
            "from": self.from_ is not None,
            "to": self.to is not None,
            "duration_ms": self.duration_ms is not None,
            "ms": self.ms is not None,
            "class": self.window_class is not None,
            "address": self.address is not None,
            "command": self.command is not None,
            "executable": self.executable is not None,
            "argv": self.argv is not None,
            "shell": self.shell is not None,
            "utf8_command_with_enter": self.utf8_command_with_enter is not None,
            "parameters": self.parameters is not None,
            "label": self.label is not None,
            "bbox": self.bbox is not None,
            "anchor": self.anchor is not None,
            "button": self.button is not None,
            "count": self.count is not None,
        }

    @model_validator(mode="after")
    def _validate_contract(self) -> Self:
        if self.parameters is not None:
            # The free-form adapter payload must still contain finite JSON.
            json.dumps(self.parameters, allow_nan=False)
        action = self.action
        if action.startswith("adapter."):
            if _ADAPTER_ACTION.fullmatch(action) is None:
                raise ValueError("adapter action must match 'adapter.<name>'")
            allowed = frozenset({"parameters"})
            required = allowed
            if self.effect == "unknown":
                raise ValueError("adapter actions must declare a verified effect")
        else:
            spec = _ACTION_SPECS.get(action)
            if spec is None:
                raise ValueError(f"unknown action {action!r}")
            allowed, required = spec
            if self.effect != "unknown":
                raise ValueError('non-adapter actions must use effect "unknown"')

        presence = self._presence()
        disallowed = sorted(
            name for name, present in presence.items() if present and name not in allowed
        )
        if disallowed:
            raise ValueError(f"fields not allowed for action {action!r}: {', '.join(disallowed)}")
        missing = sorted(name for name in required if not presence[name])
        if missing:
            raise ValueError(f"action {action!r} requires fields: {', '.join(missing)}")

        if action == "type":
            _require_text(self.text, "text")
        elif action == "key":
            if not self.keys:
                raise ValueError("keys must not be empty")
            for key in self.keys:
                if not key:
                    raise ValueError("keys[] must be a non-empty string")
        elif action == "focus_window":
            if (self.window_class is None) == (self.address is None):
                raise ValueError("focus_window requires exactly one of class or address")
            _require_non_empty(
                self.window_class if self.window_class is not None else self.address,
                "focus_window identity",
            )
        elif action == "launch":
            _require_non_empty(self.command, "command")
        elif action == "terminal.command":
            command = _require_text(self.utf8_command_with_enter, "utf8_command_with_enter")
            if any(char in command for char in ("\r", "\n", "\0")):
                raise ValueError("utf8_command_with_enter must not contain CR, LF, or NUL")
        elif action == "run_program":
            _require_non_empty(self.executable, "executable")
            if self.shell is not False:
                raise ValueError("run_program requires shell: false")
        elif action == "overlay.text":
            _require_text(self.text, "text")
        return self


def _require_non_empty(value: str | None, field: str) -> str:
    if not value:
        raise ValueError(f"{field} must be a non-empty string")
    return value


def _require_text(value: str | None, field: str) -> str:
    text = _require_non_empty(value, field)
    if len(text) > MAX_TEXT_CHARS:
        raise ValueError(f"{field} must be at most {MAX_TEXT_CHARS} characters")
    return text
