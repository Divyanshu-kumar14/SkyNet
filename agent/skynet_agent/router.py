"""Deterministic structured intent router (zero model calls)."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from skynet_agent.action import SCHEMA_VERSION, ActionProposal, Target, action_capabilities
from skynet_agent.adapters.builders import VM_FIXTURE_PROGRAMS, build_intent_proposal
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

    def capabilities(self) -> dict[str, Any]:
        return {
            "action_schema_version": SCHEMA_VERSION,
            "actions": action_capabilities(),
            "structured_intents": [
                {
                    "id": spec.id,
                    "description": spec.description,
                    "action": spec.action,
                    "effect": spec.effect,
                    "side_effect": spec.effect,
                    "intent_arguments": sorted(
                        {name for p in spec.patterns for name in p.groupindex}
                    ),
                    "allowlisted_commands": list(spec.allowlisted_commands),
                    "requires": ["fresh_target", "isolated_fixture"]
                    if spec.id in VM_FIXTURE_PROGRAMS
                    else ["fresh_target"],
                    "authority": "daemon_policy",
                }
                for spec in self._intents
            ],
        }

    def decompose(self, instruction: str) -> list[str] | None:
        """Resolve explicit sequences of verifiable desktop intents without a model."""
        parts = re.split(r";\s*then\s+", instruction, flags=re.IGNORECASE, maxsplit=8)
        if len(parts) == 1 or match_intent(instruction, self._intents):
            return None
        for part in parts:
            match = match_intent(part, self._intents)
            if match is None:
                return None
            spec, arguments = match
            if spec.id == "focus_window" and arguments.get("window_class"):
                continue
            if spec.id not in {"launch_on_workspace", "switch_workspace"}:
                return None
        return parts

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
        except (KeyError, ValueError, TypeError, OverflowError) as exc:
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
        if (built.proposal.action, built.proposal.effect) != (spec.action, spec.effect):
            return RouteDecision(
                "rejected", intent_id=spec.id, reason="capability_contract_mismatch"
            )
        return RouteDecision(
            kind="structured",
            intent_id=spec.id,
            proposal=built.proposal,
            proposals=(built.proposal,),
        )
