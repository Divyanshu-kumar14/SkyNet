"""Bounded, in-memory continuation metadata for a known visual-task boundary."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any

from skynet_agent.eval.telemetry import TaskTelemetry
from skynet_agent.observe import ImageBuffer, ObservationPacket


def scene_fingerprint(packet: ObservationPacket) -> str:
    """An exact scene fence, excluding the advancing observation sequence.

    The digest is never persisted or sent to the model. It contains neither
    screenshot bytes nor reversible target metadata.
    """
    active = packet.context.get("active")
    active = active if isinstance(active, dict) else {}
    identity = {
        "target": packet.target.model_dump(exclude={"observation_seq"}, mode="json"),
        "active": {
            k: active.get(k) for k in ("address", "class", "title", "rect", "monitor", "workspace")
        },
        "monitors": packet.context.get("monitors"),
        "screen": packet.untrusted_screen,
    }
    digest = hashlib.sha256(json.dumps(identity, sort_keys=True, separators=(",", ":")).encode())
    image = packet.image
    if isinstance(image, ImageBuffer):
        digest.update(f"{image.width}:{image.height}:{image.stride}:{image.format}:".encode())
        digest.update(image.data)
    else:
        digest.update(image)
    return digest.hexdigest()


@dataclass(frozen=True)
class VisualCheckpoint:
    # No replayable proposals, screenshots, pointer coordinates or permissions.
    scene: str = field(repr=False)
    observation_seq: int
    deadline: float
    remaining_steps: int
    executed_actions: int
    approvals: int
    history: tuple[dict[str, Any], ...] = field(repr=False)
    telemetry: TaskTelemetry = field(default_factory=TaskTelemetry, repr=False)
