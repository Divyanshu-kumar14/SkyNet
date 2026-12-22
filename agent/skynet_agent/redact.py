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
)

_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"),
    re.compile(r"(?<![A-Za-z0-9])sk-[A-Za-z0-9_-]{6,}"),
    re.compile(r"(?<![A-Za-z0-9])ghp_[A-Za-z0-9]{10,}"),
    re.compile(r"(?i)bearer\s+[A-Za-z0-9._\-]+"),
    re.compile(r"(?i)(password|api_key)\s*=\s*[^\s\"']+"),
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
        lowered_target = target.lower()
        if any(marker in lowered_target for marker in _SENSITIVE_TARGETS):
            return "handoff"
        if redact_text(text) != text:
            return "deny"
        return "allow"


__all__ = ["Classification", "SecretDetector", "redact_text"]
