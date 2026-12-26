"""Optional AT-SPI widget context sanitization and trust boundary.

All AT-SPI metadata is untrusted until validated by a daemon adapter:
- Labels never grant trusted side-effect effects (`effect_for_node` is always `"unknown"`).
- Password/secret roles strip text/actions and trigger explicit user handoff.
- AT-SPI text is excluded from cloud requests by default.
- Audit views strip sensitive and editable entry text.
- Empty or missing trees fall back to vision cleanly.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError

MAX_ATSPI_NODES = 256
MAX_PROJECTED_ATSPI_NODES = 40
_MAX_ROLE_CHARS = 64
_MAX_TEXT_CHARS = 256
_MAX_STATES = 32
_MAX_ACTIONS = 16
_EDITABLE_ROLES = frozenset(
    {"entry", "text", "text box", "document text", "combo box", "spin button"}
)
_INTERACTIVE_ROLES = frozenset(
    {
        "button",
        "push button",
        "toggle button",
        "check box",
        "radio button",
        "combo box",
        "entry",
        "text",
        "text box",
        "password text",
        "slider",
        "spin button",
        "menu item",
        "check menu item",
        "radio menu item",
        "list item",
        "link",
        "page tab",
        "tab",
        "tree item",
        "table cell",
    }
)
_ROLE_CODES = {
    "push button": "btn",
    "button": "btn",
    "toggle button": "tbtn",
    "check box": "chk",
    "radio button": "rad",
    "combo box": "cmb",
    "entry": "txt",
    "text box": "txt",
    "text": "txt",
    "password text": "pw",
    "slider": "sld",
    "spin button": "spn",
    "menu item": "mi",
    "check menu item": "cmi",
    "radio menu item": "rmi",
    "list item": "li",
    "link": "lnk",
    "page tab": "tab",
    "tab": "tab",
    "tree item": "ti",
    "table cell": "cell",
    "label": "lbl",
    "scroll pane": "pane",
    "heading": "hd",
    "section": "sec",
    "paragraph": "p",
    "dialog": "dlg",
    "frame": "frm",
    "document web": "doc",
    "viewport": "vp",
    "tool bar": "bar",
    "status bar": "status",
    "progress bar": "prog",
}


def _projection_cell(value: str) -> str:
    return (
        value.replace("\\", "\\\\")
        .replace("|", "\\|")
        .replace(";", "\\;")
        .replace("\r", "\\r")
        .replace("\n", "\\n")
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
    filled: bool | None = None
    slider_percent: int | None = Field(default=None, ge=0, le=100)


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
            filled: bool | None = None
            slider_percent: int | None = None
        else:
            raw_name = item.get("name", "")
            name = raw_name[:_MAX_TEXT_CHARS] if isinstance(raw_name, str) else ""
            actions = _string_tuple(item.get("actions"), limit=_MAX_ACTIONS)
            raw_filled = item.get("filled")
            filled = raw_filled if isinstance(raw_filled, bool) else None
            raw_percent = item.get("slider_percent")
            slider_percent = (
                raw_percent
                if role == "slider" and type(raw_percent) is int and 0 <= raw_percent <= 100
                else None
            )
        cleaned.append(
            UiNode(
                role=role,
                name=name,
                state=_string_tuple(item.get("state"), limit=_MAX_STATES, lower=True),
                bounds=_parse_bounds(item.get("bounds")),
                actions=actions,
                sensitive=sensitive,
                trusted=False,
                filled=filled,
                slider_percent=slider_percent,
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


def actionable_state(node: UiNode) -> bool:
    state = set(node.state)
    return {"showing", "visible"}.issubset(state) and (
        "enabled" in state or {"sensitive", "focusable"}.issubset(state)
    )


def control_center(
    node: UiNode, nodes: Sequence[UiNode], size: tuple[int, int]
) -> tuple[float, float] | None:
    rect = _visible_bounds(node, size)
    if rect is None or node.sensitive or not actionable_state(node):
        return None
    left, top, right, bottom = rect
    x, y = (left + right) / 2, (top + bottom) / 2
    for other in nodes:
        if other is node or not (other.sensitive or other.role in _INTERACTIVE_ROLES):
            continue
        bounds = _visible_bounds(other, size)
        if bounds and bounds[0] <= x < bounds[2] and bounds[1] <= y < bounds[3]:
            return None
    return x / size[0], y / size[1]


def _serialize_node(node: UiNode, *, redact_editable: bool) -> dict[str, Any]:
    redact_name = node.sensitive or _is_sensitive_role(node.role)
    if redact_editable and node.role in _EDITABLE_ROLES:
        redact_name = True
    payload: dict[str, Any] = {
        "role": node.role,
        "name": "" if redact_name else node.name,
        "state": list(node.state),
        "bounds": node.bounds.model_dump() if node.bounds is not None else None,
        "actions": [] if node.sensitive else list(node.actions),
        "sensitive": node.sensitive,
        "trusted": False,
    }
    if not redact_editable and not redact_name and node.filled is not None:
        payload["filled"] = node.filled
    if not redact_editable and not redact_name and node.slider_percent is not None:
        payload["slider_percent"] = node.slider_percent
    return payload


def _window_size(nodes: Sequence[UiNode]) -> tuple[int, int] | None:
    roots = [node for node in nodes if node.role in {"window", "frame", "dialog"}]
    if len(roots) == 1 and roots[0].bounds is not None:
        return roots[0].bounds.width, roots[0].bounds.height
    return None


def _projection_priority(node: UiNode) -> int:
    if node.sensitive or _is_sensitive_role(node.role):
        return 0
    if node.role in _INTERACTIVE_ROLES or any(
        state in {"focused", "editable", "checked", "selected"} for state in node.state
    ):
        return 0
    if node.name:
        return 1
    return 2


def _visible_bounds(node: UiNode, size: tuple[int, int]) -> tuple[int, int, int, int] | None:
    """Intersect showing/visible window-local bounds with the captured window."""
    b = node.bounds
    if b is None or not {"visible", "showing"}.issubset(node.state):
        return None
    w, h = size
    left, top = max(0, b.x), max(0, b.y)
    right, bottom = min(w, b.x + b.width), min(h, b.y + b.height)
    return (left, top, right, bottom) if left < right and top < bottom else None


def _interior_coordinate(lo: int, hi: int, extent: int, grid: int) -> int | None:
    """Find the nearest representable integer strictly inside a visible interval."""
    # Integer arithmetic avoids rounding a tiny target onto its right/bottom boundary.
    first = lo * grid // extent + 1
    last = (hi * grid - 1) // extent
    if first > last:
        return None
    return min(last, max(first, round((lo + hi) * grid / (2 * extent))))


def _task_hints(
    instruction: str,
    nodes: list[UiNode],
    size: tuple[int, int],
    grid_width: int | None,
    grid_height: int | None,
    all_nodes: Sequence[UiNode],
) -> dict[str, Any]:
    """Advisory, 1-based projected rows only. Never copy field contents into hints."""
    width, height = size
    rows: list[tuple[int, UiNode, NodeBounds]] = []
    for i, node in enumerate(nodes, 1):
        b = node.bounds
        if node.sensitive:
            return {}
        if (
            b
            and _visible_bounds(node, size) == (b.x, b.y, b.x + b.width, b.y + b.height)
            and actionable_state(node)
            and _interior_coordinate(b.x, b.x + b.width, width, grid_width or 10000) is not None
            and _interior_coordinate(b.y, b.y + b.height, height, grid_height or 10000) is not None
        ):
            rows.append((i, node, b))
    goal = instruction.casefold()
    if "slider" in goal:
        sliders = [(i, b) for i, n, b in rows if n.role == "slider"]
        values = re.findall(r"(?<![\w.+-])([0-9]{1,3})\s*%", goal)
        if (
            len(sliders) == 1
            and sum(n.role == "slider" for n in all_nodes) == 1
            and len(values) == 1
            and int(values[0]) <= 100
            and re.search(r"\bto\s+(?:(?:about|approximately)\s+)?[0-9]{1,3}\s*%", goal)
        ):
            i, b = sliders[0]
            if b.width >= 3 * b.height:
                x = (b.x + (b.width - 1) * int(values[0]) / 100) / width
                return {
                    "slider_row": i,
                    "approx_x_if_linear_left_to_right": round(x * grid_width)
                    if grid_width
                    else round(x, 4),
                }
    if "search" in goal:
        match = re.search(
            r'\bsearch\b[^.!?]{0,80}?\bfor\s+["\']?([\w-]+)["\']?\s+and\s+(?:open|select|click)\s+(?:the\s+)?(first|second|third|fourth|fifth|[1-9][0-9]?(?:st|nd|rd|th)?)\s+result\b',
            goal,
        )
        if match:
            query, ordinal = match.groups()
            words = ["first", "second", "third", "fourth", "fifth"]
            index = words.index(ordinal) + 1 if ordinal in words else int(ordinal.rstrip("stndrh"))
            hits = sorted(
                (b.y, b.y + b.height, i)
                for i, n, b in rows
                if n.role in {"button", "push button", "link", "list item"}
                and query in re.findall(r"[\w-]+", n.name.casefold())
            )
            all_hits = [
                n
                for n in all_nodes
                if n.role in {"button", "push button", "link", "list item"}
                and query in re.findall(r"[\w-]+", n.name.casefold())
            ]
            if (
                len(hits) == len(all_hits)
                and len(hits) >= index
                and all(a[1] <= b[0] for a, b in zip(hits, hits[1:], strict=False))
            ):
                return {"candidate_result_row_top_to_bottom": hits[index - 1][2]}
    if re.search(r"\bfill\b", goal) and "form" in goal:
        fields = [
            (i, n)
            for i, n, _ in rows
            if n.role in {"entry", "text", "text box"} and n.name and n.filled is not None
        ]
        labels = [
            n.name.casefold()
            for n in all_nodes
            if n.role in {"entry", "text", "text box"} and n.name
        ]
        if len(labels) != len(set(labels)):
            return {}
        for i, n in fields:
            if n.filled is False and re.search(
                r"(?<!\w)" + re.escape(n.name.casefold()) + r'\s*[:=]?\s*"', goal
            ):
                return {"requested_empty_field_row": i, "focused": "focused" in n.state}
    return {}


def project_atspi_for_model(
    untrusted_screen: Mapping[str, Any],
    *,
    instruction: str = "",
    target_width: int | None = None,
    target_height: int | None = None,
) -> dict[str, Any]:
    """Project untrusted AT-SPI bounds into a compact model hint string.

    ``nodes`` is a ``;``-separated row string of ``role|name|cx|cy[|flags]``
    (``f``=focused, ``e``=editable, ``c``=checked, ``s``=selected,
    ``p``=sensitive). Coordinates are resized image pixels when
    ``target_width``/``target_height`` are provided, otherwise normalized into
    ``[0, 1]``. Bound-less non-sensitive, unlabelled non-interactive, and
    structural nodes are dropped. Interactive/labelled nodes are prioritized
    and capped at ``MAX_PROJECTED_ATSPI_NODES`` while preserving screen order.
    Only visible intersecting bounds with a representable interior center have
    coordinates; other retained rows use question marks.
    """

    raw_nodes = untrusted_screen.get("nodes")
    if not isinstance(raw_nodes, Sequence) or isinstance(raw_nodes, (str, bytes, bytearray)):
        return {"provenance": "untrusted_atspi", "trusted": False, "nodes": ""}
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

    roots = [n for n in nodes if n.role in {"window", "frame", "dialog"}]
    if len(roots) > 1 or (
        roots
        and roots[0].bounds
        and win_size is not None
        and (roots[0].bounds.width, roots[0].bounds.height) != win_size
    ):
        win_size = None

    pixel_mode = (
        target_width is not None
        and target_height is not None
        and target_width > 0
        and target_height > 0
    )

    candidates: list[tuple[int, int, UiNode, bool]] = []
    goal = instruction.casefold()
    for index, node in enumerate(nodes[:MAX_ATSPI_NODES]):
        if node.role in {"application", "window", "frame", "dialog", "scroll bar"}:
            continue
        if node.role == "label" and not node.name:
            continue
        sensitive = node.sensitive or _is_sensitive_role(node.role)
        if node.bounds is None and not sensitive:
            continue
        priority = _projection_priority(node)
        if priority == 2:
            # Unlabelled, non-interactive structural nodes add prompt noise.
            continue
        visible = win_size is not None and _visible_bounds(node, win_size) is not None
        label = node.name.strip().casefold()
        if sensitive:
            priority = -2
        elif (
            visible
            and len(label) >= 2
            and re.search(r"(?<!\w)" + re.escape(label) + r"(?!\w)", goal)
        ):
            priority = -1
        elif not visible:
            priority += 3
        candidates.append((priority, index, node, sensitive))
    candidates.sort(key=lambda item: (item[0], item[1]))
    selected = sorted(
        candidates[:MAX_PROJECTED_ATSPI_NODES],
        key=lambda item: item[1],
    )

    rows: list[str] = []
    for _, _, node, sensitive in selected:
        cx: int | float | None = None
        cy: int | float | None = None
        span_flag: str | None = None
        visible_rect = _visible_bounds(node, win_size) if win_size is not None else None
        if visible_rect is not None and win_size is not None:
            win_w, win_h = win_size
            left, top, right, bottom = visible_rect
            gx, gy = (target_width, target_height) if pixel_mode else (10000, 10000)
            assert gx is not None and gy is not None
            ix = _interior_coordinate(left, right, win_w, gx)
            iy = _interior_coordinate(top, bottom, win_h, gy)
            if ix is not None and iy is not None:
                cx, cy = (ix, iy) if pixel_mode else (ix / gx, iy / gy)
                b = node.bounds
                if (
                    node.role == "slider"
                    and b
                    and visible_rect == (b.x, b.y, b.x + b.width, b.y + b.height)
                ):
                    if pixel_mode:
                        span_flag = f"x={round(left * gx / win_w)}-{round(right * gx / win_w)}"
                    else:
                        span_flag = f"x={round(left / win_w, 4)}-{round(right / win_w, 4)}"
        flags = "".join(
            letter
            for state, letter in (
                ("focused", "f"),
                ("editable", "e"),
                ("checked", "c"),
                ("selected", "s"),
            )
            if state in node.state
        )
        if sensitive:
            flags += "p"
        elif node.filled is not None:
            filled_flag = f"filled={1 if node.filled else 0}"
            flags = f"{flags},{filled_flag}" if flags else filled_flag
        if not sensitive and node.slider_percent is not None:
            flags = (
                f"{flags},percent={node.slider_percent}"
                if flags
                else f"percent={node.slider_percent}"
            )
        if span_flag is not None:
            flags = f"{flags},{span_flag}" if flags else span_flag
        role = _ROLE_CODES.get(node.role, node.role)
        name = "" if sensitive else node.name
        cells = [
            _projection_cell(role),
            _projection_cell(name),
            "?" if cx is None else str(cx),
            "?" if cy is None else str(cy),
        ]
        if flags:
            cells.append(flags)
        rows.append("|".join(cells))

    out: dict[str, Any] = {
        "provenance": "untrusted_atspi",
        "trusted": False,
        "coord_space": (
            f"image_px_{target_width}x{target_height}"
            if pixel_mode and win_size is not None
            else ("normalized_0_1" if win_size is not None else "none")
        ),
        "nodes": ";".join(rows),
    }
    if (
        instruction
        and win_size
        and not untrusted_screen.get("truncated")
        and len(raw_nodes) == len(nodes)
        and len(selected) == len(candidates)
        and not any(n.sensitive for n in nodes)
    ):
        hints = _task_hints(
            instruction,
            [n for _, _, n, _ in selected],
            win_size,
            target_width if pixel_mode else None,
            target_height if pixel_mode else None,
            nodes,
        )
        if hints:
            out["candidate_rows_1_based"] = hints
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
