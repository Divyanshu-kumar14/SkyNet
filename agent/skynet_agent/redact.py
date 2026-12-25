"""Secret classification and redaction helpers for audit/cloud boundaries."""

from __future__ import annotations

import re
from typing import Literal

Classification = Literal["allow", "handoff", "deny"]

_SENSITIVE_TARGETS = (
    "keepass",
    "1password",
    "bitwarden",
    "password",
    "passphrase",
    "secret",
    "keyring",
    "gpg",
    "ssh",
    "pinentry",
    "verification code",
)

_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"(?i)-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?"
        r"(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|\Z)|-----BEGIN[^\r\n]*",
        re.ASCII,
    ),
    re.compile(
        r"(?i)(?<![A-Za-z0-9])sk-[A-Za-z0-9_-]{6,}|(?:ghp_|github_pat_)[A-Za-z0-9_-]*", re.ASCII
    ),
    re.compile(r"(?i)bearer\s+\S+", re.ASCII),
    re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b", re.ASCII),
    re.compile(r"\bAIza[A-Za-z0-9_-]{35}", re.ASCII),
    re.compile(r"\bxox[a-z](?:\.xox[a-z])?-[A-Za-z0-9-]+", re.ASCII),
    re.compile(r"\beyJ[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]*){2,4}", re.ASCII),
    re.compile(
        r"\b[A-Za-z0-9._~!$&'()*+,;=%-]+:[^\s/@]+@(?:\[[0-9A-Fa-f:]+\]|[A-Za-z0-9.-]+)", re.ASCII
    ),
)
_ASSIGNMENT = re.compile(
    r"""(?i)(?:password|passwd|api[_-]?key|token|secret|private_key)["']?\s*(?P<separator>[:=])\s*"""
    r"""(?:"[^"]*(?:"|\Z)|'[^']*(?:'|\Z)|\S+)""",
    re.ASCII,
)
_PROSE = re.compile(
    r"(?i)[ \t]+(?:"
    r"(?:choose|use|keep|rotate|avoid|never|do|please|remember|is|are|was|were|must|should)"
    r"[ \t]+[a-z]+[ \t]+[a-z]+\b|"
    r"(?:a|an|the|this|it|you|your|something)\b(?:[ \t]+[a-z]+){0,5}"
    r"[ \t]+(?:is|are|was|were|must|should|can|could|will|used|of|to|in|for)[ \t]+[a-z]+\b)",
    re.ASCII,
)


def _redact_assignment(match: re.Match[str]) -> str:
    # A label can introduce prose. Require horizontal space and an
    # instructional or descriptive phrase before keeping it.
    if match["separator"] == ":" and _PROSE.match(match.string, match.end("separator")):
        return match[0]
    return "<redacted-secret>"


def redact_text(text: str) -> str:
    """Replace credential-shaped substrings with a fixed redaction token."""
    result = text
    for pattern in _SECRET_PATTERNS:
        result = pattern.sub("<redacted-secret>", result)
    return _ASSIGNMENT.sub(_redact_assignment, result)


class SecretDetector:
    """Classify proposed text + target before dispatch or cloud escalation."""

    def classify(self, text: str, *, target: str = "") -> Classification:
        if redact_text(text) != text:
            return "deny"
        lowered_target = target.lower()
        if any(marker in lowered_target for marker in _SENSITIVE_TARGETS):
            return "handoff"
        return "allow"


__all__ = ["Classification", "SecretDetector", "redact_text"]
