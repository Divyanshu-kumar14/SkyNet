"""Declarative structured intent definitions and YAML loader."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml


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
