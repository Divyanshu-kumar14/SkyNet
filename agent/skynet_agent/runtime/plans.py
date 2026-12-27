"""Bounded, user-authorized sequential plans. Workers never edit objectives."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from skynet_agent.redact import redact_text
from skynet_agent.verify import Expect, FrameStable, WindowClass, Workspace, expects_from_payload

MAX_STEPS = 8
MAX_INITIAL_STEPS = 12
MAX_REVISIONS = 8
MAX_TEXT = 2000
MAX_PLAN_CHARS = 6000
MAX_COMPLETED_STEPS = 24

PlanStepKey = tuple[str, str]


def _text_key(value: str) -> PlanStepKey:
    return "", value.casefold()


def _text(value: Any) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > MAX_TEXT:
        raise ValueError("plan text must contain 1–2000 characters")
    return value.strip()


@dataclass(frozen=True, slots=True)
class PlanStep:
    id: str
    instruction: str
    key: PlanStepKey
    expects: tuple[Expect, ...] = ()


@dataclass(slots=True)
class TaskPlan:
    objective: str
    resource: str
    verification: str
    remaining: list[PlanStep]
    constraints: tuple[str, ...] = ()
    revision: int = 1
    next_id: int = 1
    completed: list[dict[str, Any]] = field(default_factory=list)
    effects: list[dict[str, Any]] = field(default_factory=list)
    modifications: list[dict[str, Any]] = field(default_factory=list)
    pending: tuple[list[PlanStep], tuple[str, ...], int] | None = None
    terminal: bool = False
    limits: dict[str, Any] = field(default_factory=dict)
    model_calls: int = 0
    executed_actions: int = 0
    paused_seconds: float = 0.0
    completion_expects: tuple[Expect, ...] = ()
    attempted_steps: set[PlanStepKey] = field(default_factory=set)
    step_key: Callable[[str], PlanStepKey] = _text_key

    @classmethod
    def create(
        cls,
        objective: str,
        resource: str,
        verification: str,
        steps: list[str | dict[str, Any]] | None = None,
        constraints: list[str] | None = None,
        *,
        completion_expects: tuple[Expect, ...] = (),
        step_key: Callable[[str], PlanStepKey] = _text_key,
    ) -> TaskPlan:
        plan = cls(
            _text(objective),
            resource,
            verification,
            [],
            completion_expects=completion_expects,
            step_key=step_key,
        )
        values = [objective] if steps is None else steps
        if not isinstance(values, list) or not 1 <= len(values) <= MAX_INITIAL_STEPS:
            raise ValueError("initial plan must contain 1–12 steps")
        for start in range(0, len(values), MAX_STEPS):
            segment = plan.new_steps(values[start : start + MAX_STEPS])
            plan.remaining.extend(segment)
            plan.next_id += len(segment)
        if len(values) > MAX_STEPS and any(not step.expects for step in plan.remaining):
            raise ValueError("multi-segment plans require deterministic checkpoints")
        plan.constraints = plan.validate_constraints([] if constraints is None else constraints)
        plan.validate_remaining(plan.remaining, plan.constraints)
        return plan

    def new_steps(self, values: Any) -> list[PlanStep]:
        if not isinstance(values, list) or not 1 <= len(values) <= MAX_STEPS:
            raise ValueError("steps must be a list of 1–8 instructions")
        steps = []
        for index, value in enumerate(values):
            expects: tuple[Expect, ...] = ()
            if isinstance(value, dict):
                if set(value) != {"instruction", "expect"}:
                    raise ValueError("a checkpoint step requires instruction and expect")
                expects = expects_from_payload(value["expect"])
                if not expects or any(isinstance(item, FrameStable) for item in expects):
                    raise ValueError("a checkpoint requires deterministic state predicates")
                value = value["instruction"]
            instruction = _text(value)
            step_id = f"s{self.next_id + index}"
            steps.append(PlanStep(step_id, instruction, self.step_key(instruction), expects))
        return steps

    @staticmethod
    def validate_constraints(values: Any) -> tuple[str, ...]:
        if not isinstance(values, list) or len(values) > MAX_STEPS:
            raise ValueError("constraints must be a list of at most 8 requirements")
        return tuple(_text(value) for value in values)

    def validate_remaining(self, steps: list[PlanStep], constraints: tuple[str, ...]) -> None:
        keys = {step.key for step in steps}
        if len(keys) != len(steps) or not keys.isdisjoint(self.attempted_steps):
            raise ValueError("plan repeats a step or reuses an instruction that already ran")
        texts = [
            self.objective,
            *constraints,
            *(step.instruction for step in steps),
            *(repr(step.expects) for step in steps if step.expects),
            *(entry["instruction"] for entry in self.completed),
            *(repr(predicate) for predicate in self.completion_expects),
        ]
        size = len(json.dumps(texts, ensure_ascii=True))
        if size > MAX_PLAN_CHARS or len(steps) + len(self.completed) > MAX_COMPLETED_STEPS:
            raise ValueError("plan context limit reached")
        for final in steps[-1].expects:
            for goal in self.completion_expects:
                if isinstance(final, Workspace) and isinstance(goal, Workspace):
                    if final.value != goal.value:
                        raise ValueError("final checkpoint conflicts with objective workspace")
                elif isinstance(final, WindowClass) and isinstance(goal, WindowClass):
                    if final.value.casefold() != goal.value.casefold():
                        raise ValueError("final checkpoint conflicts with objective window class")

    def propose(self, operation: str, value: Any) -> tuple[list[PlanStep], tuple[str, ...], int]:
        if self.terminal or self.pending is not None:
            raise ValueError("task is terminal or already replanning")
        if self.revision >= MAX_REVISIONS:
            raise ValueError("plan revision limit reached")
        steps = list(self.remaining)
        constraints = self.constraints
        if operation == "replace_remaining":
            steps = self.new_steps(value)
        elif operation == "append_steps":
            appended = self.new_steps(value)
            if any(not step.expects for step in appended):
                raise ValueError("appended steps require deterministic checkpoints")
            steps.extend(appended)
        elif operation == "remove_step":
            if not any(step.id == value for step in steps):
                raise ValueError("step must be uncompleted")
            steps = [step for step in steps if step.id != value]
            if not steps:
                raise ValueError("cancel the task to remove its final step")
        elif operation == "change_constraints":
            constraints = self.validate_constraints(value)
        elif operation == "add_requirement":
            constraints = self.validate_constraints([*constraints, value])
        else:
            raise ValueError("unknown plan modification")
        self.validate_remaining(steps, constraints)
        if operation in {"replace_remaining", "append_steps"}:
            self.next_id += len(value)
        return steps, constraints, self.revision + 1

    def apply(self, candidate: tuple[list[PlanStep], tuple[str, ...], int]) -> None:
        steps, self.constraints, self.revision = candidate
        completed = {entry["step_id"] for entry in self.completed}
        self.remaining = [step for step in steps if step.id not in completed]
        if not self.remaining:
            self.remaining = self.new_steps(
                ["Verify the objective under the current user constraints."]
            )
            self.next_id += len(self.remaining)
        self.pending = None

    def snapshot(self, task_id: str) -> dict[str, Any]:
        previous = [entry["step_id"] for entry in self.completed][-1:]
        steps = []
        for step in self.remaining:
            steps.append(
                {
                    "step_id": step.id,
                    "instruction": redact_text(step.instruction),
                    "dependencies": previous,
                    "required_capabilities": (
                        ["desktop_observation", "desktop_action"]
                        if self.resource == "desktop"
                        else ["read_only"]
                    ),
                    "resource_requirements": [self.resource],
                    "verification": (
                        [type(predicate).__name__ for predicate in step.expects]
                        if step.expects
                        else redact_text(self.verification)
                        if step == self.remaining[-1]
                        else "session verification"
                    ),
                }
            )
            previous = [step.id]
        return {
            "task_id": task_id,
            "plan_revision": self.revision,
            "objective": redact_text(self.objective),
            "constraints": [redact_text(value) for value in self.constraints],
            "completion_verification": [
                redact_text(repr(predicate)) for predicate in self.completion_expects
            ],
            "limits": dict(self.limits),
            "remaining_steps": steps,
            "completed_steps": [
                {**entry, "instruction": redact_text(entry["instruction"])}
                for entry in self.completed
            ],
            "external_effects": [dict(entry) for entry in self.effects],
            "modifications": [dict(entry) for entry in self.modifications],
            "replanning": self.pending is not None,
            "executed_actions": self.executed_actions,
            "model_calls": self.model_calls,
        }

    def instruction(self, step: PlanStep) -> str:
        if (
            not self.constraints
            and not self.completed
            and not self.effects
            and step.instruction == self.objective
        ):
            return step.instruction
        context = [
            f"User objective: {self.objective}",
            f"Current step: {step.instruction}",
            "User constraints: " + "; ".join(self.constraints),
        ]
        if self.completed:
            context.append(
                "Verified completed steps (reuse their work where relevant): "
                + "; ".join(redact_text(entry["instruction"]) for entry in self.completed)
            )
        if any(effect["status"] != "verified" for effect in self.effects):
            context.append(
                "Previous desktop attempts may have committed effects. Inspect current state, "
                "preserve committed effects and do not repeat completed actions. "
                "If uncertain, ask the user before proceeding."
            )
        return "\n".join(context)
