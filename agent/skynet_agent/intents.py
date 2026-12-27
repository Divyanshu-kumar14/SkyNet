"""Declarative structured intent definitions and YAML loader."""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

import yaml


class SemanticIntent(StrEnum):
    CONVERSATION = "conversation"
    SCREEN_QUESTION = "screen_question"
    DESKTOP_ACTION = "desktop_action"
    COMPOUND_TASK = "compound_task"
    TEACHING = "teaching"
    REVISION = "revision"
    CONTROL = "control"
    CLARIFICATION = "clarification"


class TaskFollowup(StrEnum):
    STATUS = "status"
    REVISION = "revision"
    CONTROL = "control"
    REPEAT = "repeat"


TASK_ID_PREFIX_PATTERN = r"[0-9a-f]{8,32}"


_TASK_FOLLOWUPS = {
    TaskFollowup.STATUS: re.compile(
        r"(?:what are you doing|what(?: is|'s) (?:left|(?:the )?(?:current )?task status)|"
        r"how is (?:the |my )?(?:current |running )?task going|"
        r"(?:show|inspect) (?:the )?(?:current |running )?(?:task status|task plan|plan)|"
        rf"(?:show|inspect) (?:task(?: plan| status)?|plan) (?P<task_id>{TASK_ID_PREFIX_PATTERN})|"
        r"(?:current )?task status)",
        re.I,
    ),
    TaskFollowup.REVISION: re.compile(
        rf"(?:(?:modify|change|revise) (?:task (?P<task_id>{TASK_ID_PREFIX_PATTERN})|"
        r"(?:the |my )?(?:current |running |active )?(?:task|plan)) to .+|"
        r"(?:add requirement|remove step|"
        r"(?:change|set) task (?:constraints|priority) to) .+|"
        r"(?:restrict|limit) (?:the )?(?:task|results) to .+|"
        r"actually,? (?:use|keep|include|exclude|sort|search|save|open|change) .+|"
        r"(?:use|keep|include|exclude|sort|search|save|open) .+ "
        r"(?:instead(?: of .+)?|rather than .+))",
        re.I,
    ),
    TaskFollowup.CONTROL: re.compile(
        rf"(?:pause|resume|cancel|continue|stop) (?:task (?P<task_id>{TASK_ID_PREFIX_PATTERN})|"
        r"(?:the |my )?(?:(?:current|running|active|paused) )?(?:task|workflow|job))",
        re.I,
    ),
    TaskFollowup.REPEAT: re.compile(
        r"(?:do it again|repeat (?:it|(?:the |my )?(?:last|previous) task)|"
        r"(?:redo|rerun) (?:it|(?:the |my )?(?:last|previous) task))",
        re.I,
    ),
}


def match_task_followup(text: str) -> tuple[TaskFollowup, str | None] | None:
    command = text.strip().rstrip(".?!").strip()
    for kind, pattern in _TASK_FOLLOWUPS.items():
        if match := pattern.fullmatch(command):
            task_id = match.groupdict().get("task_id")
            return kind, task_id.casefold() if task_id else None
    return None


@dataclass(frozen=True)
class IntentSpec:
    """One declarative intent routing specification loaded from YAML."""

    id: str
    description: str
    effect: str
    action: str
    patterns: tuple[re.Pattern[str], ...]
    allowlisted_commands: tuple[str, ...] = ()


def default_intents_path() -> Path:
    return Path(__file__).resolve().parents[2] / "tasks" / "intents.yaml"


def load_intents(path: Path | None = None) -> list[IntentSpec]:
    """Load and validate structured intent definitions from YAML."""

    source = path if path is not None else default_intents_path()
    raw = yaml.safe_load(source.read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or raw.get("version") != 1:
        raise ValueError(f"invalid intents file {source}: expected version: 1 mapping")
    items = raw.get("intents")
    if not isinstance(items, list):
        raise ValueError(f"invalid intents file {source}: expected intents list")

    specs: list[IntentSpec] = []
    for entry in items:
        if not isinstance(entry, dict):
            raise ValueError("intent entry must be a mapping")
        intent_id = str(entry["id"])
        description = str(entry["description"])
        effect = str(entry["effect"])
        action = str(entry["action"])
        raw_patterns = entry["patterns"]
        if not isinstance(raw_patterns, list) or not raw_patterns:
            raise ValueError(f"intent {intent_id!r} requires at least one pattern")
        compiled = tuple(re.compile(str(pat), re.IGNORECASE) for pat in raw_patterns)
        allowlisted = tuple(str(cmd) for cmd in entry.get("allowlisted_commands", ()))
        specs.append(
            IntentSpec(
                id=intent_id,
                description=description,
                effect=effect,
                action=action,
                patterns=compiled,
                allowlisted_commands=allowlisted,
            )
        )
    return specs


def match_intent(
    instruction: str, intents: list[IntentSpec]
) -> tuple[IntentSpec, dict[str, Any]] | None:
    """Match an instruction deterministically against declarative intent specs."""

    normalized = " ".join(instruction.strip().split())
    if not normalized:
        return None
    for spec in intents:
        for pattern in spec.patterns:
            matched = pattern.fullmatch(normalized)
            if matched is not None:
                return spec, dict(matched.groupdict())
    return None
