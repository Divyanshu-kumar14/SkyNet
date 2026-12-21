"""Optional AT-SPI widget context sanitization and trust boundary.

All AT-SPI metadata is untrusted until validated by a daemon adapter:
- Labels never grant trusted side-effect effects (`effect_for_node` is always `"unknown"`).
- Password/secret roles strip text/actions and trigger explicit user handoff.
- AT-SPI text is excluded from cloud requests by default.
- Audit views strip sensitive and editable entry text.
- Empty or missing trees fall back to vision cleanly.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError

MAX_ATSPI_NODES = 256
_MAX_ROLE_CHARS = 64
_MAX_TEXT_CHARS = 256
_MAX_STATES = 32
_MAX_ACTIONS = 16
_EDITABLE_ROLES = frozenset(
    {"entry", "text", "text box", "document text", "combo box", "spin button"}
)


class NodeBounds(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    x: int
    y: int
    width: int = Field(gt=0)
    height: int = Field(gt=0)


class UiNode(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    role: str
    name: str = ""
    state: tuple[str, ...] = ()
    bounds: NodeBounds | None = None
    actions: tuple[str, ...] = ()
    sensitive: bool = False
    trusted: bool = False


def _is_sensitive_role(role: str) -> bool:
    lowered = role.strip().lower()
    return lowered in {"password text", "pin", "secret"} or "password" in lowered


def _parse_bounds(raw: Any) -> NodeBounds | None:
    if not isinstance(raw, Mapping):
        return None
    try:
        return NodeBounds.model_validate(dict(raw))
    except ValidationError:
        return None


def _string_tuple(raw: Any, *, limit: int, lower: bool = False) -> tuple[str, ...]:
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes, bytearray)):
        return ()
    items: list[str] = []
    for entry in raw:
        if not isinstance(entry, str):
            continue
        cleaned = entry.strip()[:_MAX_ROLE_CHARS]
        if lower:
            cleaned = cleaned.lower()
        if cleaned:
            items.append(cleaned)
        if len(items) >= limit:
            break
    return tuple(items)


def sanitize_nodes(raw: Sequence[Mapping[str, Any]] | None) -> tuple[UiNode, ...]:
    """Validate, bound, strip secrets from, and untrust raw AT-SPI nodes."""

    if not raw:
        return ()
    cleaned: list[UiNode] = []
    for item in raw:
        if len(cleaned) >= MAX_ATSPI_NODES:
            break
        if not isinstance(item, Mapping):
            continue
        raw_role = item.get("role")
        if not isinstance(raw_role, str) or not raw_role.strip():
            continue
        role = raw_role.strip().lower()[:_MAX_ROLE_CHARS]
        sensitive = bool(item.get("sensitive") is True or _is_sensitive_role(role))
        if sensitive:
            name = ""
            actions: tuple[str, ...] = ()
        else:
            raw_name = item.get("name", "")
            name = raw_name[:_MAX_TEXT_CHARS] if isinstance(raw_name, str) else ""
            actions = _string_tuple(item.get("actions"), limit=_MAX_ACTIONS)
        cleaned.append(
            UiNode(
                role=role,
                name=name,
                state=_string_tuple(item.get("state"), limit=_MAX_STATES, lower=True),
                bounds=_parse_bounds(item.get("bounds")),
                actions=actions,
                sensitive=sensitive,
                trusted=False,
            )
        )
    return tuple(cleaned)


def fallback_to_vision(nodes: Sequence[UiNode] | None) -> bool:
    """Return True when AT-SPI is unavailable or returned an empty tree."""

    return not nodes


def needs_handoff(nodes: Sequence[UiNode] | None) -> tuple[bool, str | None]:
    """Return `(True, reason)` when any sensitive/password role is present."""

    if not nodes:
        return False, None
    for node in nodes:
        if node.sensitive or _is_sensitive_role(node.role):
            return True, f"sensitive role requires user handoff: {node.role}"
    return False, None


def effect_for_node(node: UiNode) -> str:
    """AT-SPI labels are untrusted and never confer trusted side-effect authority."""

    _ = node
    return "unknown"


def _serialize_node(node: UiNode, *, redact_editable: bool) -> dict[str, Any]:
    redact_name = node.sensitive or _is_sensitive_role(node.role)
    if redact_editable and node.role in _EDITABLE_ROLES:
        redact_name = True
    return {
        "role": node.role,
        "name": "" if redact_name else node.name,
        "state": list(node.state),
        "bounds": node.bounds.model_dump() if node.bounds is not None else None,
        "actions": [] if node.sensitive else list(node.actions),
        "sensitive": node.sensitive,
        "trusted": False,
    }


def _window_size(nodes: Sequence[UiNode]) -> tuple[int, int] | None:
    for node in nodes:
        if node.role == "window" and node.bounds is not None:
            return node.bounds.width, node.bounds.height
    return None


def project_atspi_for_model(
    untrusted_screen: Mapping[str, Any],
    *,
    target_width: int | None = None,
    target_height: int | None = None,
) -> dict[str, Any]:
    """Project untrusted AT-SPI bounds into exact model coordinates (compact form).

    When ``target_width`` and ``target_height`` are provided, bounds are scaled
    from the AT-SPI ``window`` node's logical dimensions into resized image
    pixels (``rect=[x1,y1,x2,y2]``, ``center=[cx,cy]``). Otherwise coordinates
    are normalized into ``[0, 1]``. Sensitive/password roles remain redacted.
    """

    raw_nodes = untrusted_screen.get("nodes")
    if not isinstance(raw_nodes, Sequence) or isinstance(raw_nodes, (str, bytes, bytearray)):
        return {"provenance": "untrusted_atspi", "trusted": False, "nodes": []}
    nodes = sanitize_nodes(raw_nodes)
    raw_size = untrusted_screen.get("window_size")
    win_size: tuple[int, int] | None = None
    if (
        isinstance(raw_size, Sequence)
        and not isinstance(raw_size, (str, bytes, bytearray))
        and len(raw_size) == 2
        and all(type(v) is int and v > 0 for v in raw_size)
    ):
        win_size = (int(raw_size[0]), int(raw_size[1]))
    else:
        win_size = _window_size(nodes)

    pixel_mode = (
        target_width is not None
        and target_height is not None
        and target_width > 0
        and target_height > 0
    )
    projected: list[dict[str, Any]] = []
    for node in nodes[:MAX_ATSPI_NODES]:
        if node.role in {"application", "window", "scroll bar"}:
            continue
        if node.role == "label" and not node.name:
            continue
        entry: dict[str, Any] = {"role": node.role}
        if node.sensitive or _is_sensitive_role(node.role):
            entry["sensitive"] = True
        elif node.name:
            entry["name"] = node.name
        notable_state = [
            state for state in node.state if state in {"focused", "editable", "checked", "selected"}
        ]
        if notable_state:
            entry["state"] = notable_state
        if node.bounds is not None and win_size is not None:
            win_w, win_h = win_size
            x1 = max(0.0, min(1.0, node.bounds.x / win_w))
            y1 = max(0.0, min(1.0, node.bounds.y / win_h))
            x2 = max(x1, min(1.0, (node.bounds.x + node.bounds.width) / win_w))
            y2 = max(y1, min(1.0, (node.bounds.y + node.bounds.height) / win_h))
            if pixel_mode:
                assert target_width is not None and target_height is not None
                px1 = round(x1 * target_width)
                py1 = round(y1 * target_height)
                px2 = round(x2 * target_width)
                py2 = round(y2 * target_height)
                entry["rect"] = [px1, py1, px2, py2]
                entry["center"] = [round((px1 + px2) / 2), round((py1 + py2) / 2)]
            else:
                entry["rect"] = [round(x1, 4), round(y1, 4), round(x2, 4), round(y2, 4)]
                entry["center"] = [round((x1 + x2) / 2, 4), round((y1 + y2) / 2, 4)]
        projected.append(entry)

    out: dict[str, Any] = {
        "provenance": "untrusted_atspi",
        "trusted": False,
        "coord_space": (
            f"image_px_{target_width}x{target_height}"
            if pixel_mode and win_size is not None
            else ("normalized_0_1" if win_size is not None else "none")
        ),
        "nodes": projected,
    }
    window_class = untrusted_screen.get("window_class")
    if isinstance(window_class, str) and window_class:
        out["window_class"] = window_class
    return out


def for_local_model(
    nodes: Sequence[UiNode] | None,
    *,
    window_class: str,
) -> dict[str, Any]:
    """Render bounded, explicitly untrusted AT-SPI context for the local model."""

    safe_nodes = [_serialize_node(node, redact_editable=False) for node in (nodes or ())]
    payload: dict[str, Any] = {
        "provenance": "untrusted_atspi",
        "window_class": window_class,
        "nodes": safe_nodes[:MAX_ATSPI_NODES],
    }
    win_size = _window_size(nodes or ())
    if win_size is not None:
        payload["window_size"] = [win_size[0], win_size[1]]
    return payload


def for_cloud(
    nodes: Sequence[UiNode] | None,
    *,
    allow_atspi_cloud: bool = False,
) -> list[dict[str, Any]]:
    """Exclude all AT-SPI text from cloud calls unless explicitly opted in."""

    if not allow_atspi_cloud or not nodes:
        return []
    return [
        _serialize_node(node, redact_editable=True)
        for node in nodes[:MAX_ATSPI_NODES]
        if not node.sensitive and not _is_sensitive_role(node.role)
    ]


def for_audit(nodes: Sequence[UiNode] | None) -> list[dict[str, Any]]:
    """Return audit-safe AT-SPI metadata with sensitive and editable text stripped."""

    if not nodes:
        return []
    return [_serialize_node(node, redact_editable=True) for node in nodes[:MAX_ATSPI_NODES]]


__all__ = [
    "MAX_ATSPI_NODES",
    "NodeBounds",
    "UiNode",
    "effect_for_node",
    "fallback_to_vision",
    "for_audit",
    "for_cloud",
    "for_local_model",
    "needs_handoff",
    "sanitize_nodes",
]
