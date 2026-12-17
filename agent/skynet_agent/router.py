"""Deterministic structured intent router (zero model calls)."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from skynet_agent.action import ActionProposal, Target
from skynet_agent.adapters.builders import build_intent_proposal
from skynet_agent.intents import IntentSpec, load_intents, match_intent


@dataclass(frozen=True)
class RouteDecision:
    """Routing decision for a user instruction."""

    kind: Literal["structured", "rejected", "fallback_vision"]
    intent_id: str | None = None
    proposal: ActionProposal | None = None
    proposals: tuple[ActionProposal, ...] = ()
    reason: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


class Router:
    """Route user instructions to structured proposals before any VLM fallback."""

    def __init__(self, intents_path: Path | None = None) -> None:
        self._intents: list[IntentSpec] = load_intents(intents_path)

    @property
    def intents(self) -> tuple[IntentSpec, ...]:
        return tuple(self._intents)

    def route(
        self,
        instruction: str,
        *,
        target: dict[str, Any],
        context: dict[str, Any] | None = None,
        action_id_prefix: str = "act",
    ) -> RouteDecision:
        Target.model_validate(target)
        matched = match_intent(instruction, self._intents)
        if matched is None:
            return RouteDecision(
                kind="fallback_vision",
                reason="no_matching_structured_intent",
            )
        spec, groups = matched
        action_id = f"{action_id_prefix}-1"
        try:
            built = build_intent_proposal(
                spec,
                groups,
                target=target,
                context=context,
                action_id=action_id,
            )
        except Exception as exc:
            return RouteDecision(
                kind="rejected",
                intent_id=spec.id,
                reason=str(exc),
            )
        if built.kind == "rejected" or built.proposal is None:
            return RouteDecision(
                kind="rejected",
                intent_id=spec.id,
                reason=built.reason or "intent_rejected",
            )
        return RouteDecision(
            kind="structured",
            intent_id=spec.id,
            proposal=built.proposal,
            proposals=(built.proposal,),
        )
