"""Task-local history and conservative, scene-scoped failure memory."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from skynet_agent.action import ActionProposal
from skynet_agent.observe import MAX_OBSERVATION_HISTORY_ITEMS

# Only comparable spatial gestures are eligible for pre-dispatch suppression.
# Text, shortcuts, waits and adapter payloads may be distinct despite having
# identical public history, so never use those redacted records as signatures.
_RETRYABLE = frozenset({"click", "scroll", "drag"})
_SPATIAL_FIELDS = frozenset({"x", "y", "dx", "dy", "from", "to", "coordinate"})
type GestureSignature = tuple[str, tuple[float | int | str | None, ...]]


def gesture_signature(proposal: ActionProposal) -> GestureSignature:
    coords: list[float | int | str | None] = [
        proposal.x,
        proposal.y,
        proposal.dx,
        proposal.dy,
        proposal.button,
        proposal.count,
        proposal.duration_ms,
    ]
    for point in (proposal.from_, proposal.to):
        if point is not None:
            coords.extend((point.x, point.y))
    return proposal.action, tuple(coords)


class TaskMemory:
    """Retain bounded outcomes, not screenshots or raw action payloads.

    Only locally observed failed dispatches in the current scene influence
    suppression. Imported history is advisory and cannot seed failure memory.
    """

    def __init__(self, history: Sequence[Mapping[str, Any]] = ()) -> None:
        self.history = [dict(entry) for entry in history[-MAX_OBSERVATION_HISTORY_ITEMS:]]
        self._failed: list[GestureSignature] = []
        self.new_scene()

    def append(self, entry: dict[str, Any]) -> None:
        self.history.append(entry)
        del self.history[:-MAX_OBSERVATION_HISTORY_ITEMS]

    def new_scene(self) -> None:
        """Forget obsolete locations and no-effect evidence, preserving outcomes."""
        self._failed.clear()
        for index, entry in enumerate(self.history):
            action = entry.get("action")
            revised = dict(entry)
            revised["context_scope"] = "previous_scene"
            revised.pop("status_hint", None)
            if isinstance(action, Mapping):
                revised["action"] = {
                    key: value for key, value in action.items() if key not in _SPATIAL_FIELDS
                }
            self.history[index] = revised

    def record_outcome(self, proposal: ActionProposal, *, stalled: bool, approved: bool) -> int:
        if not stalled or proposal.action not in _RETRYABLE:
            self._failed.clear()
            return 0
        signature = gesture_signature(proposal)
        repeated_approval = (
            approved
            and proposal.action == "click"
            and bool(self._failed)
            and self._failed[-1] == signature
        )
        self._failed.append(signature)
        del self._failed[:-3]
        # Preserve the one-retry contract. After the second ineffective
        # approved click, ask the user immediately rather than call the model again.
        return 2 if repeated_approval else 0

    def repeated_failure(self, proposal: ActionProposal) -> int:
        """Return the relevant failure count if another dispatch would repeat a loop."""
        if proposal.action not in _RETRYABLE or not self._failed:
            return 0
        signature = gesture_signature(proposal)
        recent = self._failed
        if recent[-2:] == [signature, signature]:
            return 2
        if len(recent) == 3 and recent[0] == recent[2] and recent[1] == signature:
            return 3
        return 0
