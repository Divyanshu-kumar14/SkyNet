"""Secret classification and redaction helpers for audit/cloud boundaries."""

from __future__ import annotations

import re
from typing import Literal

Classification = Literal["allow", "handoff", "deny"]

_SENSITIVE_TARGETS = (
    "keepass",
    "1password",
    "bitwarden",
    "pass",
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
        r"(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|\Z)"
    ),
    re.compile(r"(?i)(?<![A-Za-z0-9])(?:sk-|ghp_|github_pat_)[A-Za-z0-9_-]{6,}"),
    re.compile(r"(?i)bearer\s+[^\s]+"),
    re.compile(
        r"""(?i)(?:password|passwd|api[_-]?key|token|secret|private_key)["']?\s*[:=]\s*(?:"[^"]*(?:"|\Z)|'[^']*(?:'|\Z)|[^\s]+)"""
    ),
)


def redact_text(text: str) -> str:
    """Replace credential-shaped substrings with a fixed redaction token."""
    result = text
    for pattern in _SECRET_PATTERNS:
        result = pattern.sub("<redacted-secret>", result)
    return result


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
