"""Single-step proposals from a fresh window. All effects remain unknown."""

import re
from collections.abc import Mapping
from dataclasses import dataclass

from skynet_agent.action import ActionProposal
from skynet_agent.context import UiNode, actionable_state, control_center, sanitize_nodes
from skynet_agent.observe import ObservationPacket

_SEARCH = re.compile(
    r"search(?: (?:the )?[\w -]{1,48})? for [\"]?([\w-]+)[\"]? and "
    r"(?:open|select|click) (?:the )?(first|second|third|fourth|fifth) result[.]?",
    re.I,
)
_DRAFT = re.compile(
    r'(?:in (?:the )?[\w -]{1,48}, )?open compose, type (?:the )?subject "([^"\r\n]{1,120})" '
    r'and (?:the )?body "([^"\r\n]{1,120})",? (?:and )?do not send(?: the draft| it)?[.]?',
    re.I,
)


def is_draft_goal(goal: str) -> bool:
    return _DRAFT.fullmatch(goal.strip()) is not None


_SINGLE_FIELD = re.compile(
    r'(?:please )?(?:type|enter) "([^"\r\n]{1,120})" (?:into|in) (?:the )?'
    r'(?:"([\w][\w -]{0,47})"|([\w-]+)) field[,;]? (?:and )?do not submit(?: it)?[.]?',
    re.I,
)


def is_single_field_goal(goal: str) -> bool:
    return _SINGLE_FIELD.fullmatch(goal.strip()) is not None


_FIELDS = {"entry", "text", "text box"}
_SLIDER = re.compile(
    r"(?:in [\w -]+, )?(?:drag|move) (?:the )?slider to "
    r"(?:about |approximately )?([0-9]{1,3})%(?: and release)?[.]?",
    re.I,
)


def _window(packet: ObservationPacket) -> tuple[int, int, list[UiNode]] | None:
    screen = packet.untrusted_screen
    active = packet.context.get("active")
    if (
        not isinstance(screen, Mapping)
        or screen.get("provenance") != "untrusted_atspi"
        or screen.get("truncated")
        or packet.target.kind != "window"
        or not isinstance(active, Mapping)
        or active.get("address") != packet.target.address
    ):
        return None
    raw = screen.get("nodes")
    if not isinstance(raw, (list, tuple)):
        return None
    nodes = sanitize_nodes(raw)
    if len(nodes) != len(raw) or any(n.sensitive for n in nodes):
        return None
    roots = [n for n in nodes if n.role in {"window", "frame", "dialog"}]
    size = screen.get("window_size")
    if roots:
        root = roots[0]
        if len(roots) != 1 or root.name != active.get("title") or not root.bounds:
            return None
        size = (root.bounds.width, root.bounds.height)
    if (
        not isinstance(size, (list, tuple))
        or len(size) != 2
        or not all(type(x) is int and x > 0 for x in size)
    ):
        return None
    return size[0], size[1], list(nodes)


def verified_editable_click(
    before: ObservationPacket, after: ObservationPacket, click: ActionProposal
) -> bool:
    """Prove that the cached typing step would follow a click into the same field."""
    if (
        click.action != "click"
        or click.button != "left"
        or click.count != 1
        or click.x is None
        or click.y is None
        or not _same_window(before, after)
    ):
        return False
    old, new = _window(before), _window(after)
    if old is None or new is None or old[:2] != new[:2]:
        return False
    w, h = old[:2]
    x, y = click.x * w, click.y * h

    def at_point(nodes: list[UiNode]) -> list[UiNode]:
        return [
            n
            for n in nodes
            if n.bounds
            and n.role in _FIELDS
            and actionable_state(n)
            and "editable" in n.state
            and 0 <= n.bounds.x <= w - n.bounds.width
            and 0 <= n.bounds.y <= h - n.bounds.height
            and n.bounds.x <= x < n.bounds.x + n.bounds.width
            and n.bounds.y <= y < n.bounds.y + n.bounds.height
        ]

    targets_before, targets_after = at_point(old[2]), at_point(new[2])
    if len(targets_before) != 1 or len(targets_after) != 1:
        return False
    a, b = targets_before[0], targets_after[0]
    return bool(
        a.name
        and a.name == b.name
        and a.role == b.role
        and a.bounds == b.bounds
        and "focused" in b.state
        and sum("focused" in n.state for n in new[2]) == 1
    )


def _same_window(before: ObservationPacket, after: ObservationPacket) -> bool:
    return (
        before.target.kind == after.target.kind == "window"
        and before.target.address == after.target.address
        and after.target.observation_seq > before.target.observation_seq
        and before.context.get("active") == after.context.get("active")
    )


def verified_typed_field(before: ObservationPacket, after: ObservationPacket) -> str | None:
    """Observe an empty, uniquely focused field becoming nonempty after typing."""
    if not _same_window(before, after):
        return None
    old, new = _window(before), _window(after)
    if not old or not new or old[:2] != new[:2]:
        return None

    def focused(window: tuple[int, int, list[UiNode]]) -> UiNode | None:
        matches = [n for n in window[2] if "focused" in n.state]
        if len(matches) != 1:
            return None
        n = matches[0]
        if n.role not in _FIELDS or not n.name or "editable" not in n.state:
            return None
        if control_center(n, window[2], window[:2]) is None:
            return None
        return n

    a, b = focused(old), focused(new)
    if (
        a is not None
        and b is not None
        and a.filled is False
        and b.filled is True
        and a.name == b.name
        and a.role == b.role
        and a.bounds == b.bounds
    ):
        return a.name.strip().casefold()
    return None


def single_field_filled(packet: ObservationPacket, goal: str) -> bool:
    """Check the final focused field is now nonempty; content is not inferred."""
    match = _SINGLE_FIELD.fullmatch(goal.strip())
    window = _window(packet)
    if match is None or window is None:
        return False
    w, h, nodes = window
    label = (match[2] or match[3]).casefold()
    fields = [n for n in nodes if n.role in _FIELDS and n.name.strip().casefold() == label]
    if len(fields) != 1 or sum("focused" in n.state for n in nodes) != 1:
        return False
    n = fields[0]
    b = n.bounds
    return bool(
        b
        and n.filled is True
        and actionable_state(n)
        and {"editable", "focused"}.issubset(n.state)
        and 0 <= b.x <= w - b.width
        and 0 <= b.y <= h - b.height
    )


_WIZARD_ENTRY = r'(choose|select|enter|type) ([\w][\w -]{0,47}) "([^"\r\n]{1,120})"'
_WIZARD_GOAL = re.compile(
    rf"(?:in (?:the )?[\w -]{{1,64}}, )?(?P<entries>{_WIZARD_ENTRY}"
    rf"(?:(?:, (?:and )?| and ){_WIZARD_ENTRY}){{0,4}})"
    r"\. (?:advance|continue) through each page, review (?:the )?(?:entries|values|draft)"
    r",? and click (?:the )?(?P<save>save draft|save as draft)(?: button)?(?: exactly once)?"
    r"\. (?:do not|don't) submit(?: it)?[.]?",
    re.I,
)


@dataclass
class FormWizard:
    """Execute explicit named, one-field-per-page draft instructions."""

    entries: tuple[tuple[str, str, str], ...]
    save_label: str
    page: int = 0
    phase: str = "fill"
    active: dict[str, object] | None = None

    @classmethod
    def parse(cls, instruction: str) -> FormWizard | None:
        match = _WIZARD_GOAL.fullmatch(instruction.strip())
        if match is None:
            return None
        entries = tuple(re.findall(_WIZARD_ENTRY, match["entries"], re.I))
        if len({label.casefold() for _, label, _ in entries}) != len(entries) or any(
            not value.isprintable() for _, _, value in entries
        ):
            return None
        return cls(entries, match["save"])

    @staticmethod
    def _label(window: tuple[int, int, list[UiNode]], text: str) -> bool:
        w, h, nodes = window
        return (
            sum(
                n.role == "label"
                and n.name == text
                and n.bounds is not None
                and 0 <= n.bounds.x <= w - n.bounds.width
                and 0 <= n.bounds.y <= h - n.bounds.height
                and (not n.state or {"visible", "showing"}.issubset(n.state))
                for n in nodes
            )
            == 1
        )

    def _current_field(self, window: tuple[int, int, list[UiNode]], page: int) -> bool:
        kind, name, _ = self.entries[page]
        if kind.casefold() in {"choose", "select"}:
            return self._label(window, name)
        return (
            sum(
                n.role in _FIELDS
                and n.name.casefold() == name.casefold()
                and "editable" in n.state
                and actionable_state(n)
                for n in window[2]
            )
            == 1
        )

    def _review(self, window: tuple[int, int, list[UiNode]]) -> bool:
        return all(self._label(window, f"{name}: {value}") for _, name, value in self.entries)

    @staticmethod
    def _button(
        window: tuple[int, int, list[UiNode]], names: set[str]
    ) -> tuple[float, float] | None:
        w, h, nodes = window
        matches = [
            n for n in nodes if n.role in {"button", "push button"} and n.name.casefold() in names
        ]
        return control_center(matches[0], nodes, (w, h)) if len(matches) == 1 else None

    def _selected(self, window: tuple[int, int, list[UiNode]], value: str) -> bool:
        return (
            self._label(window, f"Selected: {value}")
            or sum(
                n.name.casefold() == value.casefold()
                and bool({"selected", "checked"}.intersection(n.state))
                and actionable_state(n)
                for n in window[2]
            )
            == 1
        )

    def propose(self, packet: ObservationPacket, action_id: str) -> ActionProposal | None:
        window = _window(packet)
        if (
            window is None
            or self.phase == "done"
            or (self.active is not None and packet.context.get("active") != self.active)
        ):
            return None
        if self.phase == "review":
            point = (
                self._button(window, {self.save_label.casefold()})
                if self._review(window)
                and not self._label(window, "Draft saved")
                and not self._label(window, "Saved")
                else None
            )
        else:
            kind, name, value = self.entries[self.page]
            if not self._current_field(window, self.page):
                return None
            choice = kind.casefold() in {"choose", "select"}
            field_goal = f'type "{value}" into "{name}" field and do not submit'
            if self.phase == "next":
                if not (
                    self._selected(window, value)
                    if choice
                    else single_field_filled(packet, field_goal)
                ):
                    return None
                point = self._button(window, {"next", "continue"})
            elif choice:
                point = self._button(window, {value.casefold()})
            else:
                return control_step(packet, field_goal, action_id)
        if point is None:
            return None
        return ActionProposal(
            v=1,
            id=action_id,
            action="click",
            target=packet.target,
            x=point[0],
            y=point[1],
            button="left",
            count=1,
            effect="unknown",
            timeout_ms=1500,
        )

    def advance(
        self, before: ObservationPacket, after: ObservationPacket, proposal: ActionProposal
    ) -> bool:
        window = _window(after)
        if not _same_window(before, after) or window is None:
            return False
        self.active = dict(before.context["active"])
        nodes = window[2]
        if self.phase == "review":
            if (
                not self._review(window)
                or not (self._label(window, "Draft saved") or self._label(window, "Saved"))
                or any(
                    n.role in {"button", "push button"}
                    and n.name.casefold() == self.save_label.casefold()
                    and actionable_state(n)
                    for n in nodes
                )
            ):
                return False
            self.phase = "done"
        elif self.phase == "next":
            page = self.page + 1
            if self._current_field(window, self.page):
                return False
            if page == len(self.entries):
                if not self._review(window):
                    return False
                self.phase = "review"
            else:
                if not self._current_field(window, page):
                    return False
                self.page = page
                self.phase = "fill"
        else:
            kind, name, value = self.entries[self.page]
            if kind.casefold() in {"choose", "select"}:
                if not self._current_field(window, self.page) or not self._selected(window, value):
                    return False
            elif proposal.action == "click":
                return verified_editable_click(before, after, proposal)
            elif verified_typed_field(before, after) != name.casefold():
                return False
            self.phase = "next"
        return True


def control_step(
    packet: ObservationPacket,
    goal: str,
    action_id: str,
    search_stage: int = 0,
    *,
    draft_stage: int = 0,
    field_stage: int = 0,
    completed_fields: frozenset[str] | set[str] = frozenset(),
) -> ActionProposal | None:
    """Resolve one explicit focus/type step. Never submit a form or press Enter."""
    window = _window(packet)
    if not window:
        return None
    w, h, nodes = window
    slider_goal = _SLIDER.fullmatch(goal.strip())
    sliders = [n for n in nodes if n.role == "slider"]
    if slider_goal:
        # The midpoint locates the thumb independently of track direction.
        # Outside the midpoint a model must locate the thumb (e.g. RTL tracks).
        if len(sliders) != 1 or not actionable_state(sliders[0]):
            return None
        slider = sliders[0]
        b = slider.bounds
        destination = int(slider_goal[1])
        if (
            slider.slider_percent != 50
            or not b
            or "vertical" in slider.state
            or b.width < 3 * b.height
            or not (0 <= b.x <= w - b.width and 0 <= b.y <= h - b.height)
            or control_center(slider, nodes, (w, h)) is None
            or not 0 < destination < 100
            or destination == 50
        ):
            return None
        return ActionProposal.model_validate(
            {
                "v": 1,
                "id": action_id,
                "action": "drag",
                "target": packet.target,
                "from": {"x": (b.x + b.width / 2) / w, "y": (b.y + b.height / 2) / h},
                "to": {
                    "x": (b.x + (b.width - 1) * destination / 100) / w,
                    "y": (b.y + b.height / 2) / h,
                },
                "duration_ms": 300,
                "effect": "unknown",
                "timeout_ms": 1500,
            }
        )
    fields = [n for n in nodes if n.role in _FIELDS]
    search = _SEARCH.fullmatch(goal.strip())
    draft = _DRAFT.fullmatch(goal.strip())
    single_field = _SINGLE_FIELD.fullmatch(goal.strip())
    if draft:
        pairs = [("subject", draft[1]), ("body", draft[2])]
    elif single_field:
        pairs = [(single_field[2] or single_field[3], single_field[1])]
        if field_stage not in (0, 1) or not single_field[1].isprintable():
            return None
    elif search:
        pairs = [("search", search[1])]
    elif re.fullmatch(
        r"fill [\w -]{0,48}form with .+?[;,.]? do not submit(?: it)?[.]?", goal, re.I
    ):
        body = re.split(r"form with ", goal, maxsplit=1, flags=re.I)[1]
        body = re.split(r"[;,.]? do not submit", body, flags=re.I)[0]
        if not re.fullmatch(r'[\w-]+ "[^"\n]+"(?:(?:, (?:and )?| and )[\w-]+ "[^"\n]+")*', body):
            return None
        pairs = re.findall(r'\b([\w-]+)\s+"([^"\r\n]{1,120})"', goal)
        if (
            not pairs
            or len(pairs) != goal.count('"') // 2
            or len({k.casefold() for k, _ in pairs}) != len(pairs)
        ):
            return None
    else:
        return None

    def ready(n: UiNode) -> bool:
        b = n.bounds
        return bool(
            b and actionable_state(n) and 0 <= b.x <= w - b.width and 0 <= b.y <= h - b.height
        )

    if not (draft or search or single_field):
        for label, _value in pairs:
            matches = [n for n in fields if n.name.strip().casefold() == label.casefold()]
            if (
                len(matches) != 1
                or not ready(matches[0])
                or "editable" not in matches[0].state
                or matches[0].filled is not (label.casefold() in completed_fields)
            ):
                return None

    def proposal(action: str, **kwargs: object) -> ActionProposal:
        return ActionProposal.model_validate(
            dict(
                v=1,
                id=action_id,
                action=action,
                target=packet.target,
                effect="unknown",
                timeout_ms=1500,
                **kwargs,
            )
        )

    def click(n: UiNode) -> ActionProposal | None:
        point = control_center(n, nodes, (w, h))
        if point is None:
            return None
        return proposal("click", x=point[0], y=point[1], button="left", count=1)

    if draft:
        if not draft_stage:
            if any(not value.isprintable() for _, value in pairs):
                return None
            for label, _ in pairs:
                existing = [n for n in fields if n.name.strip().casefold() == label]
                if len(existing) > 1 or (existing and existing[0].filled is not False):
                    return None
            buttons = [
                n
                for n in nodes
                if n.role in {"button", "push button"} and n.name.casefold() == "compose"
            ]
            return click(buttons[0]) if len(buttons) == 1 and ready(buttons[0]) else None
        # Stages 1/3 allow focus or typing, 2/4 require focus after a click.
        if draft_stage not in (1, 2, 3, 4):
            return None
        for index, (label, _) in enumerate(pairs):
            matches = [n for n in fields if n.name.strip().casefold() == label]
            expected_filled = index == 0 and draft_stage >= 3
            if (
                len(matches) != 1
                or not ready(matches[0])
                or "editable" not in matches[0].state
                or matches[0].filled is not expected_filled
            ):
                return None
            if (
                index == (draft_stage - 1) // 2
                and draft_stage in (2, 4)
                and "focused" not in matches[0].state
            ):
                return None

    for label, value in pairs:
        matches = [n for n in fields if n.name.strip().casefold() == label.casefold()]
        if len(matches) != 1 or not ready(matches[0]):
            return None
        field = matches[0]
        if field.filled is None or "editable" not in field.state:
            return None
        if field.filled:
            continue
        if label.casefold() in completed_fields:
            return None
        if search_stage:
            return None
        if "focused" not in field.state:
            return None if single_field and field_stage else click(field)
        if sum("focused" in n.state for n in nodes) != 1 or not value.isprintable():
            return None
        return proposal("type", text=value)
    if search and search_stage:
        buttons = [n for n in nodes if n.role in {"button", "push button", "link", "list item"}]
        if search_stage == 1:
            submit = [
                n
                for n in buttons
                if n.role in {"button", "push button"} and n.name.casefold() == "search"
            ]
            return click(submit[0]) if len(submit) == 1 and ready(submit[0]) else None
        results = [
            n for n in buttons if search[1].casefold() in re.findall(r"[\w-]+", n.name.casefold())
        ]
        rank = ("first", "second", "third", "fourth", "fifth").index(search[2].casefold())
        if len(results) <= rank or not all(ready(n) for n in results):
            return None
        results.sort(key=lambda n: n.bounds.y if n.bounds else -1)
        for left, right in zip(results, results[1:], strict=False):
            if (
                not left.bounds
                or not right.bounds
                or left.bounds.y + left.bounds.height > right.bounds.y
            ):
                return None
        return click(results[rank])
    return None


def align_slider(packet: ObservationPacket, goal: str, action: ActionProposal) -> ActionProposal:
    """Refine only a model-located drag on a single horizontal track."""
    if (
        action.action != "drag"
        or not action.from_
        or not action.to
        or action.target != packet.target
    ):
        return action
    match = _SLIDER.fullmatch(goal.strip())
    if not match or int(match[1]) > 100:
        return action
    window = _window(packet)
    if not window:
        return action
    w, h, nodes = window
    sliders = [n for n in nodes if n.role == "slider"]
    if len(sliders) != 1 or not actionable_state(sliders[0]):
        return action
    b = sliders[0].bounds
    if (
        not b
        or "vertical" in sliders[0].state
        or b.width < 3 * b.height
        or not (0 <= b.x <= w - b.width and 0 <= b.y <= h - b.height)
    ):
        return action
    if not all(
        b.x <= p.x * w < b.x + b.width and b.y <= p.y * h < b.y + b.height
        for p in (action.from_, action.to)
    ):
        return action
    x = (b.x + (b.width - 1) * int(match[1]) / 100) / w
    percent = sliders[0].slider_percent
    if percent is not None:
        # Compare the model-located thumb against both possible track directions.
        left = (b.x + (b.width - 1) * percent / 100) / w
        right = (b.x + (b.width - 1) * (100 - percent) / 100) / w
        if abs(action.from_.x - right) < abs(action.from_.x - left):
            x = (b.x + (b.width - 1) * (100 - int(match[1])) / 100) / w
    if (x - action.from_.x) * (action.to.x - action.from_.x) <= 0 or abs(
        x - action.to.x
    ) * w > b.width * 0.15:
        return action
    data = action.model_dump(by_alias=True, exclude_none=True)
    data["to"] = {"x": x, "y": action.from_.y}
    return ActionProposal.model_validate(data)
