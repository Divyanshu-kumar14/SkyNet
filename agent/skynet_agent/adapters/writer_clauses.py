"""Conservative Writer clause separation for callers of the normal policy gates."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal


@dataclass(frozen=True)
class WriterClauses:
    launch_request: Literal["open Writer"] | None
    pending_text: str
    final_intent_for_confirmation: str | None


def split_writer_clauses(
    text: str, *, finalized_clause: str | None = None, turn_final: bool = False
) -> WriterClauses:
    """Accept endpoint evidence from the caller, never infer it from partial text.

    A launch request still needs normal launch admission. All remaining text
    needs a final turn and the existing intent, destination and confirmation gates.
    """
    pending = text.strip()
    launch: Literal["open Writer"] | None = None
    clause = (finalized_clause or "").strip().casefold()
    if clause == "open writer" or (turn_final and pending.casefold() == "open writer"):
        if pending.casefold() == "open writer":
            launch, pending = "open Writer", ""
        elif match := re.fullmatch(
            r"open writer\s+and\s+((?:create|start|draft|write|edit|change|save)\b.+)",
            pending,
            re.IGNORECASE | re.DOTALL,
        ):
            launch, pending = "open Writer", match[1]
    return WriterClauses(launch, pending, pending if turn_final and pending else None)
