"""Deterministic structured intent router (zero model calls)."""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from skynet_agent.action import (
    SCHEMA_VERSION,
    ActionProposal,
    Expectation,
    Target,
    action_capabilities,
)
from skynet_agent.adapters.builders import VM_FIXTURE_PROGRAMS, build_intent_proposal
from skynet_agent.intents import (
    IntentSpec,
    TaskFollowup,
    load_intents,
    match_intent,
    match_task_followup,
)
from skynet_agent.models.base import ModelCancelledError
from skynet_agent.runtime.plans import MAX_INITIAL_STEPS, MAX_STEPS, PlanStepKey

if TYPE_CHECKING:
    from skynet_agent.models.llama import VLMClient


@dataclass(frozen=True)
class InputClassification:
    """Deterministic unified-bar route (zero model calls)."""

    route: Literal["structured", "perception_qa", "background", "chat", "visual_task"]
    text: str
    intent_id: str | None = None
    background_op: str | None = None
    reason: str = ""
    followup: tuple[TaskFollowup, str | None] | None = None


_BG_RESOURCE_RE = re.compile(
    r"^(?:check|show|what(?:'s| is))\s+(?:my\s+|the\s+)?"
    r"(?:system\s+resources|cpu|ram|memory|gpu|vram|disk|usage)\b[?.!]*$",
    re.IGNORECASE,
)
_SCREEN_QUESTION_RE = re.compile(
    r"^(?:what(?:'s| is)\s+(?:on\s+)?(?:my\s+|the\s+)?(?:screen|visible|focused|open)|"
    r"describe\s+(?:my\s+|the\s+)?screen|"
    r"what\s+(?:app|window)\s+is\s+(?:open|focused|active))\b[?.!]*$",
    re.IGNORECASE,
)
_POLITE_REQUEST_RE = re.compile(r"^(?:please\s+|(?:can|could|would|will) you\s+)(.+)$", re.I)
_VISUAL_REQUEST_RE = re.compile(
    r"^(?:click|double[ -]click|right[ -]click|scroll|drag|press|type|select|fill|"
    r"navigate|switch|focus|rename|save|close|copy|paste|move|delete|search for|"
    r"open|launch)\s+\S",
    re.I,
)
_UNNAMED_TARGET_RE = re.compile(
    r"\b(?:(?:the|this|that) other (?:one|file|tab|window)|(?:this|that) (?:one|file|tab|window)|"
    r"it|them)\b(?:\s+(?:to|into|from|on|in)\s+.+)?(?:\s+(?:again|instead|for me))*[?.!]*$",
    re.IGNORECASE,
)
_NON_APP_LAUNCH_WORDS = frozenset(
    {
        "a",
        "an",
        "the",
        "chat",
        "chatting",
        "talking",
        "speaking",
        "listening",
        "hello",
        "hi",
        "hey",
        "it",
        "this",
        "that",
        "up",
        "over",
        "again",
        "now",
        "conversation",
    }
)


def _known_desktop_commands() -> set[str]:
    """Read-only desktop entry stem discovery for chat-vs-launch disambiguation."""
    import os
    import shutil

    known: set[str] = set()
    xdg_data = os.environ.get("XDG_DATA_DIRS", "/usr/local/share:/usr/share")
    data_home = os.environ.get("XDG_DATA_HOME", os.path.expanduser("~/.local/share"))
    for base in (data_home, *xdg_data.split(":")):
        if not base:
            continue
        apps = Path(base) / "applications"
        if not apps.is_dir():
            continue
        try:
            for entry in apps.iterdir():
                if entry.suffix == ".desktop":
                    stem = entry.stem.casefold()
                    known.add(stem)
                    known.add(stem.rsplit(".", 1)[-1])
        except OSError:
            continue
    return {name for name in known if name} | {
        cmd
        for cmd in ("firefox", "chromium", "nautilus", "code", "spotify", "typora")
        if shutil.which(cmd)
    }


@dataclass(frozen=True)
class RouteDecision:
    """Routing decision for a user instruction."""

    kind: Literal["structured", "rejected", "fallback_vision"]
    intent_id: str | None = None
    proposal: ActionProposal | None = None
    proposals: tuple[ActionProposal, ...] = ()
    reason: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


def _planning_step(intent_id: str, groups: dict[str, Any]) -> tuple[str, dict[str, Any]] | None:
    if intent_id == "launch_on_workspace" and groups.get("command"):
        command = groups["command"].casefold()
        expect: dict[str, Any] = {"active_window_class": command}
        canonical = f"launch {command}"
        if groups.get("workspace"):
            workspace = int(groups["workspace"])
            expect["workspace"] = workspace
            canonical += f" on workspace {workspace}"
        return canonical, expect
    if intent_id == "switch_workspace" and groups.get("workspace"):
        workspace = int(groups["workspace"])
        return f"switch to workspace {workspace}", {"workspace": workspace}
    if intent_id == "focus_window" and groups.get("window_class"):
        window_class = groups["window_class"]
        return f"focus {window_class}", {"active_window_class": window_class}
    return None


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

    def decompose(
        self, instruction: str, *, max_steps: int = MAX_STEPS, strict: bool = False
    ) -> list[str] | None:
        """Resolve explicit sequences of verifiable desktop intents without a model."""
        parts = re.split(r";\s*then\s+", instruction, flags=re.IGNORECASE, maxsplit=max_steps)
        if len(parts) == 1 or match_intent(instruction, self._intents):
            return None
        if len(parts) > max_steps:
            if strict:
                raise ValueError(f"explicit plan exceeds {max_steps} steps")
            return None
        for part in parts:
            match = match_intent(part, self._intents)
            if match is None:
                if strict:
                    raise ValueError("explicit plan contains an unsupported step")
                return None
            spec, arguments = match
            if spec.id == "focus_window" and arguments.get("window_class"):
                continue
            if spec.id not in {"launch_on_workspace", "switch_workspace"}:
                if strict:
                    raise ValueError("explicit plan contains an unsupported step")
                return None
        return parts

    def planning_apps(self) -> set[str]:
        """Installed launch capabilities, intersected with any configured allowlist."""
        for spec in self._intents:
            if spec.id == "launch_on_workspace":
                apps = _known_desktop_commands()
                return apps & set(spec.allowlisted_commands) if spec.allowlisted_commands else apps
        return set()

    def checkpoint_steps(
        self, instructions: list[str], apps: set[str]
    ) -> tuple[list[dict[str, Any]], list[str]]:
        """Validate an initial plan and derive its predicates from structured intents."""
        if not 1 <= len(instructions) <= MAX_INITIAL_STEPS:
            raise ValueError("objective requires a supported plan of 1–12 steps")
        steps: list[dict[str, Any]] = []
        capabilities: list[str] = []
        seen: set[PlanStepKey] = set()
        for instruction in instructions:
            matched = match_intent(instruction, self._intents)
            if matched is None:
                raise ValueError("plan contains an unsupported step")
            spec, groups = matched
            step = _planning_step(spec.id, groups)
            if step is None:
                raise ValueError("plan step has no supported deterministic checkpoint")
            canonical, expect = step
            if spec.id == "launch_on_workspace" and expect["active_window_class"] not in apps:
                raise ValueError("plan requires an unavailable application")
            Expectation.model_validate(expect)
            routed = match_intent(canonical, self._intents)
            if routed is None or routed[0].id != spec.id:
                raise ValueError("plan step is unavailable in the configured intent router")
            key = spec.id, canonical.casefold()
            if key in seen:
                raise ValueError("plan repeats a step")
            seen.add(key)
            steps.append({"instruction": canonical, "expect": expect})
            capabilities.append(spec.id)
        return steps, capabilities

    def plan_step_key(self, instruction: str) -> PlanStepKey:
        """Use the routed command and target as the identity of a supported step."""
        matched = match_intent(instruction, self._intents)
        if matched is not None:
            spec, groups = matched
            try:
                step = _planning_step(spec.id, groups)
            except ValueError:
                step = None
            if step is not None:
                return spec.id, step[0].casefold()
        return "", instruction.casefold()

    async def generate_checkpoint_plan(
        self, client: VLMClient, objective: str, apps: set[str], cancel: asyncio.Event
    ) -> tuple[list[dict[str, Any]], list[str], int]:
        ordered = sorted(apps)
        if len(ordered) > 128:
            words = set(re.findall(r"[a-z0-9][a-z0-9._+-]*", objective.casefold()))
            ordered.sort(key=lambda app: app.casefold() not in words)
        if cancel.is_set():
            raise ModelCancelledError("plan generation cancelled")
        proposed = await client.generate_task_steps(objective, ordered[:128], cancel)
        if not 1 <= len(proposed) <= MAX_STEPS:
            raise ValueError("objective requires supported checkpoint steps")
        steps, capabilities = self.checkpoint_steps(proposed, apps)
        if cancel.is_set():
            raise ModelCancelledError("plan generation cancelled")
        if len(steps) < MAX_STEPS:
            return steps, capabilities, 1
        prior = [step["instruction"] for step in steps]
        tail = await client.continue_task_steps(objective, ordered[:128], prior, cancel)
        if cancel.is_set():
            raise ModelCancelledError("plan generation cancelled")
        if tail is None or len(tail) > MAX_INITIAL_STEPS - MAX_STEPS:
            raise ValueError("objective exceeds the supported planning budget or capabilities")
        steps, capabilities = self.checkpoint_steps(prior + tail, apps)
        return steps, capabilities, 2

    def classify_input(
        self,
        raw_text: str,
        *,
        known_commands: set[str] | None = None,
    ) -> InputClassification:
        """Deterministically classify unified-bar input with zero model calls."""
        text = raw_text.strip()
        if not text:
            return InputClassification("chat", "", reason="empty")
        lower = text.casefold()
        prefixes: tuple[tuple[str, Literal["visual_task", "chat", "background"]], ...] = (
            ("/do ", "visual_task"),
            ("/ask ", "chat"),
            ("/bg ", "background"),
        )
        for prefix, route in prefixes:
            if lower.startswith(prefix):
                body = text[len(prefix) :].strip()
                if route == "background":
                    op = body.split()[0] if body else "system_resources"
                    allowed = {
                        "system_resources",
                        "service_health",
                        "project_inspect",
                        "log_analyze",
                        "document_summarize",
                    }
                    if op in allowed:
                        return InputClassification(
                            "background", body, background_op=op, reason="explicit_prefix"
                        )
                    return InputClassification("chat", body, reason="unknown_background_op")
                if route == "visual_task" and body:
                    if match_intent(body, self._intents) or self.decompose(body):
                        return InputClassification(
                            "structured", body, reason="explicit_do_structured"
                        )
                return InputClassification(route, body, reason="explicit_prefix")

        if _SCREEN_QUESTION_RE.match(text):
            return InputClassification("perception_qa", text, reason="screen_question")
        if _BG_RESOURCE_RE.match(text):
            return InputClassification(
                "background",
                text,
                background_op="system_resources",
                reason="system_resource_query",
            )
        instruction = text
        if polite := _POLITE_REQUEST_RE.fullmatch(text):
            instruction = polite[1].removesuffix("?").strip()
        if explicit_task := re.fullmatch(r"(?:start|new) task[ :]+(.+)", instruction, re.I):
            return InputClassification("visual_task", explicit_task[1], reason="explicit_task")
        visual_request = _VISUAL_REQUEST_RE.match(instruction)
        if _UNNAMED_TARGET_RE.search(instruction) and (
            visual_request
            or instruction.partition(" ")[0].casefold() in {"choose", "fix", "replace", "use"}
        ):
            return InputClassification("chat", text, reason="ambiguous_target")
        if followup := match_task_followup(instruction):
            return InputClassification("chat", text, reason="task_followup", followup=followup)
        if self.decompose(instruction):
            return InputClassification("structured", instruction, reason="decomposed_intents")
        matched = match_intent(instruction, self._intents)
        if matched is not None:
            spec, groups = matched
            if spec.id == "launch_on_workspace":
                cmd = str(groups.get("command") or "").casefold()
                if cmd in _NON_APP_LAUNCH_WORDS:
                    return InputClassification("chat", text, reason="non_app_launch_word")
                catalog = (
                    known_commands if known_commands is not None else _known_desktop_commands()
                )
                if catalog and cmd not in catalog:
                    return InputClassification(
                        "chat",
                        text,
                        intent_id=spec.id,
                        reason="command_not_in_desktop_catalog",
                    )
            return InputClassification(
                "structured", instruction, intent_id=spec.id, reason="matched_intent"
            )
        if visual_request:
            return InputClassification("visual_task", instruction, reason="desktop_request")
        return InputClassification("chat", text, reason="default_chat")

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
