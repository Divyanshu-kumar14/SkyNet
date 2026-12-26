"""Per-session cloud consent, target denial policy, and cloud audit metadata.

Cloud escalation is off unless a separate broker is explicitly enabled and a
user grants a bounded ``CloudConsent`` for one session.  A consent binds the
exact provider/model/scope, the SHA-256 digests of the reviewed crop frames,
the user-reviewed ROI, the expiry time, and a call cap of at most 10 calls.
Only metadata (never pixels, raw text, or credentials) is written to the
cloud audit log.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import stat
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from .audit import AuditError, append_private_record
from .redact import SecretDetector, redact_text

DEFAULT_MAX_CLOUD_CALLS = 10
MAX_CLOUD_CALLS = 10
MAX_CROP_BYTES = 2 * 1024 * 1024
MAX_CONSENT_FRAMES = MAX_CLOUD_CALLS
MAX_FIELD_CHARS = 128
MAX_ROI_EDGE = 100_000
MAX_ROI_PIXELS = 64_000_000

type CloudMode = Literal["local", "hybrid", "cloud"]


def cloud_mode_enabled(mode: CloudMode) -> bool:
    """The process policy can restrict an explicit opt-in, never enable it."""
    policy = os.environ.get("SKYNET_NETWORK_POLICY", mode).strip().lower().replace("-", "_")
    return mode in {"hybrid", "cloud"} and policy in {mode, f"{mode}_consented"}


_SHA256_RE = re.compile(r"^[0-9a-f]{64}\Z")
_SESSION_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}\Z")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")

_DENIED_TARGET_MARKERS: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "password_manager",
        (
            "keepass",
            "keepassxc",
            "1password",
            "bitwarden",
            "lastpass",
            "dashlane",
            "password manager",
            "password-manager",
            "keychain",
            "keyring",
            "gnome-keyring",
            "kwallet",
            "gopass",
            "pass ",
        ),
    ),
    (
        "credential",
        (
            "credential",
            "secret",
            "private key",
            "ssh",
            "gpg",
            "pgp",
            "login",
            "sign in",
            "signin",
            "sign-in",
            "auth",
            "token",
            "one-time password",
            "otp",
            "2fa",
            "mfa",
        ),
    ),
    (
        "banking",
        (
            "bank",
            "banking",
            "brokerage",
            "investment",
            "wallet",
            "payment",
            "checkout",
            "credit card",
            "debit card",
            "iban",
            "swift",
            "paypal",
            "venmo",
            "stripe",
        ),
    ),
    (
        "secure",
        (
            "secure",
            "locked",
            "lock screen",
            "lockscreen",
            "greeter",
            "polkit",
            "sudo",
            "authentication",
            "system settings",
        ),
    ),
)

_SENSITIVE_NODE_ROLES = (
    "password",
    "secret",
    "credential",
    "pin",
    "otp",
    "token",
)

_SENSITIVE_KEY_MARKERS = (
    "password",
    "passwd",
    "secret",
    "token",
    "api_key",
    "apikey",
    "credential",
    "private_key",
)

_ALLOWED_TARGET_KEYS = frozenset(
    {
        "kind",
        "address",
        "connector",
        "class",
        "app_id",
        "title",
        "name",
        "url",
        "domain",
        "secure",
        "sensitive",
        "locked",
        "isolated",
        "trusted",
    }
)


class CloudError(Exception):
    """Classified cloud-boundary failure; ``code`` is stable for tests/audit."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class CloudDeniedError(CloudError):
    """Request denied before any provider transport call."""


class CloudTimeoutError(CloudError):
    """Provider or broker call timed out."""


class CloudUnavailableError(CloudError):
    """Cloud provider/broker is not configured or reachable."""


class CloudProtocolError(CloudError):
    """Malformed or over-bounded broker/cloud wire payload."""


def _require_text(value: object, label: str, *, max_chars: int = MAX_FIELD_CHARS) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must be a non-empty string")
    if len(value) > max_chars:
        raise ValueError(f"{label} exceeds {max_chars} characters")
    if _CONTROL_RE.search(value):
        raise ValueError(f"{label} contains control characters")
    return value


def _require_session_id(value: object) -> str:
    if not isinstance(value, str) or not _SESSION_RE.fullmatch(value):
        raise ValueError("session_id must be 1-128 safe identifier characters")
    return value


def validate_roi(roi: object) -> tuple[int, int, int, int]:
    """Validate an explicit user-reviewed ROI ``(x, y, width, height)``."""

    if not isinstance(roi, (tuple, list)) or len(roi) != 4:
        raise ValueError("roi must contain exactly four integers (x, y, width, height)")
    values: list[int] = []
    for entry in roi:
        if type(entry) is not int:
            raise ValueError("roi entries must be integers")
        values.append(entry)
    x, y, width, height = values
    if x < 0 or y < 0 or width <= 0 or height <= 0:
        raise ValueError("roi must have non-negative origin and positive size")
    if x + width > MAX_ROI_EDGE or y + height > MAX_ROI_EDGE:
        raise ValueError("roi exceeds maximum coordinate bounds")
    if width * height > MAX_ROI_PIXELS:
        raise ValueError("roi exceeds maximum pixel bounds")
    return (x, y, width, height)


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@dataclass(frozen=True)
class CloudConsent:
    """Bounded per-session consent for one provider/model/scope."""

    provider: str
    model: str
    scope: str
    frames: tuple[str, ...]
    expires_at: float
    roi: tuple[int, int, int, int] | None = None
    max_calls: int = DEFAULT_MAX_CLOUD_CALLS

    def __post_init__(self) -> None:
        _require_text(self.provider, "provider")
        _require_text(self.model, "model")
        _require_text(self.scope, "scope")
        if not isinstance(self.expires_at, (int, float)) or isinstance(self.expires_at, bool):
            raise ValueError("expires_at must be a finite unix timestamp")
        expires = float(self.expires_at)
        if not math.isfinite(expires) or expires <= 0:
            raise ValueError("expires_at must be a positive finite unix timestamp")
        object.__setattr__(self, "expires_at", expires)
        if not isinstance(self.frames, (tuple, list)):
            raise ValueError("frames must be a sequence of approved frame digests")
        normalized_frames = tuple(self.frames)
        if not 1 <= len(normalized_frames) <= MAX_CONSENT_FRAMES:
            raise ValueError(f"frames must contain 1-{MAX_CONSENT_FRAMES} digests")
        if len(set(normalized_frames)) != len(normalized_frames):
            raise ValueError("frames must not contain duplicate digests")
        for digest in normalized_frames:
            if not isinstance(digest, str) or not _SHA256_RE.fullmatch(digest):
                raise ValueError("frames entries must be lowercase SHA-256 hex digests")
        object.__setattr__(self, "frames", normalized_frames)
        if self.roi is not None:
            object.__setattr__(self, "roi", validate_roi(self.roi))
        if type(self.max_calls) is not int or not 1 <= self.max_calls <= MAX_CLOUD_CALLS:
            raise ValueError(f"max_calls must be between 1 and {MAX_CLOUD_CALLS}")

    def badge(self, *, image_bytes: int, purpose: str) -> str:
        """Visible user-facing description of the exact data being sent."""

        if type(image_bytes) is not int or image_bytes <= 0:
            raise ValueError("image_bytes must be positive")
        _require_text(purpose, "purpose")
        return (
            f"Sending 1 image ({image_bytes} bytes) to {self.provider} ({self.model}) for {purpose}"
        )

    def to_mapping(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "provider": self.provider,
            "model": self.model,
            "scope": self.scope,
            "frames": list(self.frames),
            "expires_at": self.expires_at,
            "max_calls": self.max_calls,
        }
        if self.roi is not None:
            payload["roi"] = list(self.roi)
        return payload

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> CloudConsent:
        allowed = {"provider", "model", "scope", "frames", "expires_at", "roi", "max_calls"}
        unknown = sorted(set(value) - allowed)
        if unknown:
            raise ValueError(f"unknown consent fields: {', '.join(unknown)}")
        frames_raw = value.get("frames")
        if not isinstance(frames_raw, (tuple, list)):
            raise ValueError("consent.frames must be a list of digests")
        roi_raw = value.get("roi")
        roi = validate_roi(roi_raw) if roi_raw is not None else None
        max_calls_raw = value.get("max_calls", DEFAULT_MAX_CLOUD_CALLS)
        if type(max_calls_raw) is not int:
            raise ValueError("consent.max_calls must be an integer")
        expires_raw = value.get("expires_at", 0.0)
        if not isinstance(expires_raw, (int, float)) or isinstance(expires_raw, bool):
            raise ValueError("consent.expires_at must be a number")
        return cls(
            provider=_require_text(value.get("provider"), "provider"),
            model=_require_text(value.get("model"), "model"),
            scope=_require_text(value.get("scope"), "scope"),
            frames=tuple(str(item) for item in frames_raw),
            expires_at=float(expires_raw),
            roi=roi,
            max_calls=max_calls_raw,
        )


@dataclass(frozen=True)
class ConsentAuthorization:
    """Result of a successful consent check immediately before transport."""

    session_id: str
    consent: CloudConsent
    call_index: int
    max_calls: int
    frame_sha256: str
    image_bytes: int
    purpose: str


def _normalize_target(target: Mapping[str, Any] | str | None) -> str | None:
    if target is None:
        return None
    if isinstance(target, str):
        cleaned = _CONTROL_RE.sub(" ", target).strip().lower()
        return cleaned or None
    if not isinstance(target, Mapping):
        return None
    parts: list[str] = []
    has_identity = False
    for key, raw in target.items():
        key_text = str(key)
        if key_text not in _ALLOWED_TARGET_KEYS:
            continue
        if key_text == "kind":
            kind = str(raw).lower()
            if kind in {"unknown", "uncertain", "none", ""}:
                return None
            continue
        if key_text in {"secure", "sensitive", "locked", "isolated"}:
            if raw is True:
                return "__secure__"
            continue
        if key_text == "trusted":
            continue
        if isinstance(raw, str):
            cleaned = _CONTROL_RE.sub(" ", raw).strip().lower()
            if not cleaned or len(cleaned) > 512:
                continue
            has_identity = True
            parts.append(f"{key_text}:{cleaned}")
    if not has_identity:
        return None
    return " ".join(parts)


def _marker_matches(text: str, marker: str) -> bool:
    marker = marker.strip().lower()
    if not marker:
        return False
    if " " in marker or "-" in marker:
        return marker in text
    return re.search(rf"(?<![a-z0-9]){re.escape(marker)}(?![a-z0-9])", text) is not None


def classify_cloud_target(target: Mapping[str, Any] | str | None) -> str | None:
    """Return a denial reason for sensitive/uncertain targets, or ``None``."""

    normalized = _normalize_target(target)
    if normalized is None:
        return "uncertain_target"
    if normalized == "__secure__":
        return "secure_target"
    for reason, markers in _DENIED_TARGET_MARKERS:
        if any(_marker_matches(normalized, marker) for marker in markers):
            return reason
    return None


def assert_cloud_target_allowed(target: Mapping[str, Any] | str | None) -> str:
    """Fail closed for sensitive, credential, banking, secure, or uncertain targets."""

    reason = classify_cloud_target(target)
    if reason is not None:
        raise CloudDeniedError(reason, f"cloud escalation denied for {reason}")
    assert target is not None
    if isinstance(target, str):
        return target
    return " ".join(
        str(target.get(key, "")) for key in ("kind", "class", "app_id", "address") if key in target
    )


def _node_is_sensitive(node: object) -> bool:
    if isinstance(node, Mapping):
        role = str(node.get("role", "")).lower()
        if node.get("sensitive") is True:
            return True
        name = node.get("name")
    else:
        role = str(getattr(node, "role", "")).lower()
        if bool(getattr(node, "sensitive", False)):
            return True
        name = getattr(node, "name", None)
    if any(marker in role for marker in _SENSITIVE_NODE_ROLES):
        return True
    if isinstance(name, str) and name and redact_text(name) != name:
        return True
    return False


def assert_cloud_content_allowed(
    *,
    target: Mapping[str, Any] | str | None = None,
    atspi_nodes: Sequence[object] | None = None,
    text: str = "",
    frame_sensitive: bool = False,
) -> None:
    """Fail closed when AT-SPI/text/frame context marks escalation unsafe.

    Text secrets are redacted separately at the request boundary; this check
    rejects sensitive accessibility nodes, flagged frames, and target classes
    that require local-only handling.
    """

    if target is not None:
        assert_cloud_target_allowed(target)
    if frame_sensitive:
        raise CloudDeniedError("sensitive_frame", "sensitive frame content cannot be escalated")
    if atspi_nodes:
        if any(_node_is_sensitive(node) for node in atspi_nodes):
            raise CloudDeniedError(
                "sensitive_atspi", "sensitive AT-SPI content cannot be escalated"
            )
        if any(
            isinstance(getattr(node, "name", None), str) and bool(getattr(node, "name", ""))
            for node in atspi_nodes
        ):
            # Names are untrusted text; only reject when they classify as secrets.
            for node in atspi_nodes:
                name = getattr(node, "name", None)
                if (
                    isinstance(name, str)
                    and SecretDetector().classify(name, target="browser") != "allow"
                ):
                    raise CloudDeniedError(
                        "sensitive_atspi", "sensitive AT-SPI text cannot be escalated"
                    )
    if text and SecretDetector().classify(redact_text(text), target="browser") != "allow":
        raise CloudDeniedError("sensitive_text", "sensitive text cannot be escalated")


def _redact_history_value(value: Any, *, depth: int = 0) -> Any:
    if depth > 8:
        raise ValueError("history nesting exceeds limit")
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("history contains non-finite number")
        return value
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, Mapping):
        cleaned: dict[str, Any] = {}
        for raw_key, entry in value.items():
            key = str(raw_key)
            if len(key) > 128 or _CONTROL_RE.search(key):
                raise ValueError("history key is invalid")
            safe_key = redact_text(key)
            if safe_key != key:
                cleaned[safe_key] = "<redacted-secret>"
            elif any(marker in key.lower() for marker in _SENSITIVE_KEY_MARKERS):
                cleaned[key] = "<redacted-secret>"
            else:
                cleaned[key] = _redact_history_value(entry, depth=depth + 1)
        return cleaned
    if isinstance(value, (list, tuple)):
        if len(value) > 64:
            raise ValueError("history list exceeds limit")
        return [_redact_history_value(item, depth=depth + 1) for item in value]
    raise ValueError(f"history contains unsupported type {type(value).__name__}")


def redact_history(history: Sequence[Mapping[str, Any]] | None) -> tuple[dict[str, Any], ...]:
    """Return bounded, recursively redacted history entries for cloud requests."""

    if history is None:
        return ()
    if isinstance(history, (str, bytes, bytearray)) or not isinstance(history, Sequence):
        raise ValueError("history must be a sequence of objects")
    if len(history) > 32:
        raise ValueError("history exceeds 32 entries")
    cleaned: list[dict[str, Any]] = []
    for entry in history:
        if not isinstance(entry, Mapping):
            raise ValueError("history entries must be objects")
        redacted = _redact_history_value(entry)
        assert isinstance(redacted, dict)
        cleaned.append(redacted)
    encoded = json.dumps(cleaned, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    if len(encoded) > 32 * 1024:
        raise ValueError("redacted history exceeds 32 KiB")
    return tuple(cleaned)


class ConsentStore:
    """Thread-safe per-session consent registry with bounded call accounting."""

    def __init__(
        self,
        *,
        max_calls: int = DEFAULT_MAX_CLOUD_CALLS,
        path: Path | None = None,
        reload_from_disk: bool = True,
        clock: Callable[[], float] | None = None,
    ) -> None:
        if type(max_calls) is not int or not 1 <= max_calls <= MAX_CLOUD_CALLS:
            raise ValueError(f"max_calls must be between 1 and {MAX_CLOUD_CALLS}")
        self._max_calls = max_calls
        self._path = path
        self._reload_from_disk = reload_from_disk
        self._clock = clock or time.time
        self._lock = threading.RLock()
        self._consents: dict[str, CloudConsent] = {}
        self._usage: dict[str, int] = {}
        self._revoked: set[str] = set()
        self._loaded_mtime_ns: int | None = None
        if path is not None and path.exists():
            self._load_locked(path)

    @property
    def max_calls(self) -> int:
        return self._max_calls

    @property
    def path(self) -> Path | None:
        return self._path

    def grant(self, session_id: str, consent: CloudConsent) -> None:
        session = _require_session_id(session_id)
        if not isinstance(consent, CloudConsent):
            raise ValueError("consent must be a CloudConsent")
        with self._lock:
            self._sync_from_disk_locked()
            self._consents[session] = consent
            self._usage[session] = 0
            self._revoked.discard(session)
            self._persist_locked()

    def revoke(self, session_id: str) -> bool:
        session = _require_session_id(session_id)
        with self._lock:
            self._sync_from_disk_locked()
            existed = session in self._consents or session in self._revoked
            self._consents.pop(session, None)
            self._revoked.add(session)
            self._usage.pop(session, None)
            self._persist_locked()
            return existed

    def is_revoked(self, session_id: str) -> bool:
        session = _require_session_id(session_id)
        with self._lock:
            self._sync_from_disk_locked()
            return session in self._revoked

    def has_live_consent(self, provider: str, model: str) -> bool:
        with self._lock:
            self._sync_from_disk_locked()
            return any(
                session not in self._revoked
                and consent.provider == provider
                and consent.model == model
                and consent.roi is not None
                and consent.expires_at > self._clock()
                and self._usage.get(session, 0) < min(consent.max_calls, self._max_calls)
                for session, consent in self._consents.items()
            )

    def usage(self, session_id: str) -> int:
        session = _require_session_id(session_id)
        with self._lock:
            self._sync_from_disk_locked()
            return self._usage.get(session, 0)

    def get(self, session_id: str) -> CloudConsent | None:
        session = _require_session_id(session_id)
        with self._lock:
            self._sync_from_disk_locked()
            return self._consents.get(session)

    def authorize(
        self,
        session_id: str,
        *,
        provider: str,
        model: str,
        scope: str,
        purpose: str,
        frame_sha256: str,
        image_bytes: int,
        roi: tuple[int, int, int, int],
        roi_reviewed: bool,
        now: float | None = None,
        consume: bool = True,
    ) -> ConsentAuthorization:
        """Validate exact consent scope/ROI/frame and consume one call slot."""

        session = _require_session_id(session_id)
        _require_text(provider, "provider")
        _require_text(model, "model")
        _require_text(scope, "scope")
        _require_text(purpose, "purpose")
        if not isinstance(frame_sha256, str) or not _SHA256_RE.fullmatch(frame_sha256):
            raise CloudDeniedError("frame_not_approved", "frame digest is malformed")
        if type(image_bytes) is not int or not 1 <= image_bytes <= MAX_CROP_BYTES:
            raise CloudDeniedError("invalid_image_size", "crop byte size is out of bounds")
        try:
            reviewed_roi = validate_roi(roi)
        except ValueError as exc:
            raise CloudDeniedError("roi_review_required", str(exc)) from exc
        if roi_reviewed is not True:
            raise CloudDeniedError(
                "roi_review_required", "explicit user-reviewed ROI is required before cloud upload"
            )
        with self._lock:
            self._sync_from_disk_locked()
            if session in self._revoked:
                raise CloudDeniedError("consent_revoked", "session cloud consent was revoked")
            consent = self._consents.get(session)
            if consent is None:
                raise CloudDeniedError("consent_missing", "no cloud consent for this session")
            current = self._clock() if now is None else now
            if current >= consent.expires_at:
                raise CloudDeniedError("consent_expired", "session cloud consent has expired")
            if consent.provider != provider:
                raise CloudDeniedError("provider_mismatch", "provider does not match consent")
            if consent.model != model:
                raise CloudDeniedError("model_mismatch", "model does not match consent")
            if consent.scope != scope:
                raise CloudDeniedError("scope_mismatch", "scope does not match consent")
            if consent.roi is None:
                raise CloudDeniedError("roi_not_approved", "consent has no user-reviewed ROI")
            if consent.roi != reviewed_roi:
                raise CloudDeniedError("roi_mismatch", "ROI does not match user-reviewed consent")
            if frame_sha256 not in consent.frames:
                raise CloudDeniedError("frame_not_approved", "crop bytes are not an approved frame")
            limit = min(consent.max_calls, self._max_calls)
            used = self._usage.get(session, 0)
            if used >= limit:
                raise CloudDeniedError(
                    "call_limit_exceeded", f"cloud call cap reached ({limit} calls/session)"
                )
            call_index = used + 1
            if consume:
                self._usage[session] = call_index
                self._persist_locked()
            return ConsentAuthorization(
                session_id=session,
                consent=consent,
                call_index=call_index,
                max_calls=limit,
                frame_sha256=frame_sha256,
                image_bytes=image_bytes,
                purpose=purpose,
            )

    def _sync_from_disk_locked(self) -> None:
        if self._path is None or not self._reload_from_disk:
            return
        try:
            info = self._path.lstat()
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.geteuid()
                or info.st_mode & 0o077
            ):
                raise CloudDeniedError("invalid_consent_file", "unsafe consent file")
            mtime = info.st_mtime_ns
        except FileNotFoundError:
            self._consents.clear()
            self._loaded_mtime_ns = None
            return
        if self._loaded_mtime_ns == mtime:
            return
        self._load_locked(self._path)

    def _load_locked(self, path: Path) -> None:
        try:
            info = path.lstat()
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
                raise ValueError("consent file must be a regular non-symlink file")
            if stat.S_IMODE(info.st_mode) & 0o077:
                raise ValueError("consent file permissions must be 0600")
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise CloudDeniedError(
                "invalid_consent_file", f"cannot load consent file: {exc}"
            ) from exc
        if not isinstance(raw, Mapping):
            raise CloudDeniedError("invalid_consent_file", "consent file must be an object")
        version = raw.get("version", 1)
        if version != 1:
            raise CloudDeniedError("invalid_consent_file", "unsupported consent file version")
        consents_raw = raw.get("consents", {})
        if not isinstance(consents_raw, Mapping):
            raise CloudDeniedError("invalid_consent_file", "consents must be an object")
        revoked_raw = raw.get("revoked", [])
        if not isinstance(revoked_raw, list):
            raise CloudDeniedError("invalid_consent_file", "revoked must be a list")
        usage_raw = raw.get("calls_used", {})
        if not isinstance(usage_raw, Mapping):
            raise CloudDeniedError("invalid_consent_file", "calls_used must be an object")
        consents: dict[str, CloudConsent] = {}
        usage: dict[str, int] = {}
        try:
            for session, payload in consents_raw.items():
                session_id = _require_session_id(session)
                if not isinstance(payload, Mapping):
                    raise ValueError("consent payload must be an object")
                consents[session_id] = CloudConsent.from_mapping(payload)
            revoked = {_require_session_id(item) for item in revoked_raw}
            for session, count in usage_raw.items():
                session_id = _require_session_id(session)
                if type(count) is not int or count < 0:
                    raise ValueError("calls_used values must be non-negative integers")
                usage[session_id] = count
        except ValueError as exc:
            raise CloudDeniedError("invalid_consent_file", str(exc)) from exc
        self._consents = consents
        self._usage = usage
        self._revoked = revoked
        try:
            self._loaded_mtime_ns = path.stat().st_mtime_ns
        except OSError:
            self._loaded_mtime_ns = None

    def _persist_locked(self) -> None:
        if self._path is None:
            return
        payload = {
            "version": 1,
            "consents": {
                session: consent.to_mapping() for session, consent in sorted(self._consents.items())
            },
            "revoked": sorted(self._revoked),
            "calls_used": {
                session: count for session, count in sorted(self._usage.items()) if count
            },
        }
        encoded = (json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n").encode()
        parent = self._path.parent
        parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            os.chmod(parent, 0o700)
        except OSError:
            pass
        tmp = self._path.with_name(f".{self._path.name}.{os.getpid()}.tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_CLOEXEC, 0o600)
        try:
            os.fchmod(fd, 0o600)
            os.write(fd, encoded)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, self._path)
        try:
            self._loaded_mtime_ns = self._path.stat().st_mtime_ns
        except OSError:
            self._loaded_mtime_ns = None


class CloudAuditLog:
    """Append-only JSONL metadata log for broker calls (mode 0600).

    The API accepts only fixed metadata fields, so callers cannot accidentally
    write crop bytes, instruction/history text, or credentials.
    """

    def __init__(self, path: Path) -> None:
        self._path = Path(path)
        self._lock = threading.Lock()

    @property
    def path(self) -> Path:
        return self._path

    def append(
        self,
        *,
        decision: str,
        session_id: str | None = None,
        provider: str | None = None,
        model: str | None = None,
        scope: str | None = None,
        purpose: str | None = None,
        image_bytes: int | None = None,
        frame_sha256: str | None = None,
        roi: tuple[int, int, int, int] | None = None,
        call_index: int | None = None,
        max_calls: int | None = None,
        reason: str | None = None,
    ) -> dict[str, Any]:
        if decision not in {"allowed", "denied", "failed"}:
            raise ValueError("audit decision must be allowed, denied, or failed")
        record: dict[str, Any] = {
            "v": 1,
            "kind": "cloud.call",
            "decision": decision,
            "ts": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        }
        optional: dict[str, Any] = {
            "session_id": session_id,
            "provider": provider,
            "model": model,
            "scope": scope,
            "purpose": purpose,
            "image_bytes": image_bytes,
            "frame_sha256": frame_sha256,
            "call_index": call_index,
            "max_calls": max_calls,
            "reason": reason,
        }
        for key, value in optional.items():
            if value is not None:
                if isinstance(value, str):
                    record[key] = _CONTROL_RE.sub("", redact_text(value))[:128]
                else:
                    record[key] = value
        if roi is not None:
            record["roi"] = list(validate_roi(roi))
        with self._lock:
            try:
                append_private_record(self._path, record)
            except (AuditError, OSError) as exc:
                raise CloudError("audit_write_failed", "cannot persist cloud audit") from exc
        return record

    def records(self) -> list[dict[str, Any]]:
        if not self._path.exists():
            return []
        records: list[dict[str, Any]] = []
        for line in self._path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                value = json.loads(line)
                if not isinstance(value, dict):
                    raise ValueError("audit record is not an object")
                records.append(value)
        return records


__all__ = [
    "CloudAuditLog",
    "CloudConsent",
    "CloudDeniedError",
    "CloudError",
    "CloudMode",
    "CloudProtocolError",
    "CloudTimeoutError",
    "CloudUnavailableError",
    "ConsentAuthorization",
    "ConsentStore",
    "DEFAULT_MAX_CLOUD_CALLS",
    "MAX_CLOUD_CALLS",
    "MAX_CONSENT_FRAMES",
    "MAX_CROP_BYTES",
    "assert_cloud_content_allowed",
    "assert_cloud_target_allowed",
    "classify_cloud_target",
    "redact_history",
    "sha256_hex",
    "validate_roi",
]
