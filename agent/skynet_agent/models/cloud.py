"""Broker-only cloud boundary client and wire protocol for the local agent.

This module never performs Internet I/O.  The local agent sends a bounded
JSONL request over an AF_UNIX socket to the separately launched, opt-in cloud
broker.  Only the user-approved crop bytes and redacted instruction/history
cross the boundary; the full-frame pipe never reaches the broker.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import os
import re
import socket
import stat
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from skynet_agent.consent import (
    MAX_CROP_BYTES,
    CloudDeniedError,
    CloudError,
    CloudMode,
    CloudProtocolError,
    CloudTimeoutError,
    CloudUnavailableError,
    assert_cloud_content_allowed,
    assert_cloud_target_allowed,
    cloud_mode_enabled,
    redact_history,
    sha256_hex,
    validate_roi,
)
from skynet_agent.redact import redact_text
from skynet_agent.transport import JsonlConnection, ProtocolError, verify_same_uid

MAX_CLOUD_IMAGE_BYTES = MAX_CROP_BYTES
MAX_CLOUD_WIRE_FRAME_BYTES = 8 * 1024 * 1024
MAX_CLOUD_INSTRUCTION_CHARS = 4000
MAX_CLOUD_HISTORY_ITEMS = 32
MAX_CLOUD_TARGET_KEYS = 16
MAX_CLOUD_TARGET_VALUE_CHARS = 256
MAX_CLOUD_RESPONSE_CHARS = 1024 * 1024
MAX_CLOUD_FRAME_SHA_LEN = 64

_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}\Z")
_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}\Z")
_HASH_RE = re.compile(r"^[0-9a-f]{64}\Z")
_TARGET_KEY_RE = re.compile(r"^[a-zA-Z0-9_.:-]{1,64}\Z")
_ALLOWED_MIME_TYPES = frozenset({"image/png", "image/jpeg", "image/webp"})
_WIRE_REQUEST_KEYS = frozenset(
    {
        "v",
        "id",
        "op",
        "session_id",
        "provider",
        "model",
        "scope",
        "purpose",
        "frame_sha256",
        "roi",
        "roi_reviewed",
        "frame_sensitive",
        "target",
        "mime_type",
        "image_base64",
        "instruction",
        "history",
    }
)


def default_broker_socket() -> Path:
    runtime = os.environ.get("XDG_RUNTIME_DIR", "").strip()
    if not runtime:
        raise CloudUnavailableError(
            "runtime_unavailable", "XDG_RUNTIME_DIR is required to locate cloud-broker.sock"
        )
    return Path(runtime) / "skynet-cloud" / "cloud-broker.sock"


def _require_str(value: object, label: str, *, max_chars: int = 128) -> str:
    if not isinstance(value, str) or not value.strip():
        raise CloudProtocolError("invalid_request", f"{label} must be a non-empty string")
    if len(value) > max_chars:
        raise CloudProtocolError("invalid_request", f"{label} exceeds {max_chars} chars")
    if re.search(r"[\x00-\x1f\x7f]", value):
        raise CloudProtocolError("invalid_request", f"{label} contains control characters")
    return value


def _sanitize_target(target: object) -> dict[str, Any]:
    if not isinstance(target, Mapping) or not target:
        raise CloudDeniedError("uncertain_target", "target must be a non-empty object")
    if len(target) > MAX_CLOUD_TARGET_KEYS:
        raise CloudProtocolError("invalid_request", "target has too many keys")
    cleaned: dict[str, Any] = {}
    for raw_key, raw_value in target.items():
        key = str(raw_key)
        if not _TARGET_KEY_RE.fullmatch(key):
            raise CloudProtocolError("invalid_request", "target key is invalid")
        if isinstance(raw_value, bool):
            cleaned[key] = raw_value
        elif isinstance(raw_value, int):
            if abs(raw_value) > 2**63 - 1:
                raise CloudProtocolError("invalid_request", "target integer out of range")
            cleaned[key] = raw_value
        elif isinstance(raw_value, float):
            if raw_value != raw_value or raw_value in (float("inf"), float("-inf")):
                raise CloudProtocolError("invalid_request", "target float must be finite")
            cleaned[key] = raw_value
        elif isinstance(raw_value, str):
            if len(raw_value) > MAX_CLOUD_TARGET_VALUE_CHARS:
                raise CloudProtocolError("invalid_request", "target string is too long")
            if "\x00" in raw_value:
                raise CloudProtocolError("invalid_request", "target string contains NUL")
            cleaned[key] = raw_value
        elif raw_value is None:
            cleaned[key] = None
        else:
            raise CloudProtocolError(
                "invalid_request", "target values must be bounded scalars, never frames"
            )
    return cleaned


@dataclass(frozen=True)
class CloudRequest:
    """Validated request crossing the agent→broker UDS boundary."""

    request_id: str
    session_id: str
    provider: str
    model: str
    scope: str
    purpose: str
    frame_sha256: str
    roi: tuple[int, int, int, int]
    roi_reviewed: bool
    frame_sensitive: bool
    target: dict[str, Any]
    mime_type: str
    image_bytes: bytes
    instruction: str
    history: tuple[dict[str, Any], ...]

    @classmethod
    def create(
        cls,
        *,
        session_id: str,
        provider: str,
        model: str,
        scope: str,
        purpose: str,
        image_bytes: bytes,
        mime_type: str,
        instruction: str,
        history: Sequence[Mapping[str, Any]] | None = None,
        roi: tuple[int, int, int, int],
        roi_reviewed: bool,
        target: Mapping[str, Any] | str | None,
        frame_sensitive: bool = False,
        request_id: str | None = None,
    ) -> CloudRequest:
        if not isinstance(session_id, str) or not _SESSION_ID_RE.fullmatch(session_id):
            raise CloudProtocolError("invalid_request", "session_id is malformed")
        if not isinstance(request_id, str):
            request_id = f"cloud-{uuid.uuid4().hex}"
        _require_str(request_id, "request_id")
        _require_str(provider, "provider")
        _require_str(model, "model")
        _require_str(scope, "scope")
        _require_str(purpose, "purpose")
        reviewed_roi = validate_roi(roi)
        if roi_reviewed is not True:
            raise CloudDeniedError(
                "roi_review_required", "explicit user-reviewed ROI is required before cloud upload"
            )
        if not isinstance(frame_sensitive, bool):
            raise CloudProtocolError("invalid_request", "frame_sensitive must be a boolean")
        if isinstance(target, str):
            target_map: dict[str, Any] = {"name": target}
        elif isinstance(target, Mapping):
            target_map = _sanitize_target(target)
        else:
            raise CloudDeniedError("uncertain_target", "target is missing or uncertain")
        assert_cloud_target_allowed(target_map)
        assert_cloud_content_allowed(target=target_map, frame_sensitive=frame_sensitive)
        if not isinstance(image_bytes, (bytes, bytearray)) or not image_bytes:
            raise CloudProtocolError("invalid_request", "crop image bytes must be non-empty")
        image = bytes(image_bytes)
        if len(image) > MAX_CLOUD_IMAGE_BYTES:
            raise CloudProtocolError(
                "image_too_large", f"crop image exceeds {MAX_CLOUD_IMAGE_BYTES} bytes"
            )
        if mime_type not in _ALLOWED_MIME_TYPES:
            raise CloudProtocolError("invalid_request", f"unsupported mime type {mime_type!r}")
        if not isinstance(instruction, str) or not instruction.strip():
            raise CloudProtocolError("invalid_request", "instruction must be non-empty")
        if len(instruction) > MAX_CLOUD_INSTRUCTION_CHARS:
            raise CloudProtocolError(
                "invalid_request",
                f"instruction exceeds {MAX_CLOUD_INSTRUCTION_CHARS} characters",
            )
        redacted_instruction = redact_text(instruction)
        try:
            redacted_history = redact_history(history)
        except ValueError as exc:
            raise CloudProtocolError("invalid_request", str(exc)) from exc
        return cls(
            request_id=request_id,
            session_id=session_id,
            provider=provider,
            model=model,
            scope=scope,
            purpose=purpose,
            frame_sha256=sha256_hex(image),
            roi=reviewed_roi,
            roi_reviewed=True,
            frame_sensitive=frame_sensitive,
            target=target_map,
            mime_type=mime_type,
            image_bytes=image,
            instruction=redacted_instruction,
            history=redacted_history,
        )

    def review(self) -> dict[str, Any]:
        """Ask for permission before sending any image or conversation bytes."""
        return {
            "session_id": self.session_id,
            "provider": self.provider,
            "model": self.model,
            "scope": self.scope,
            "purpose": self.purpose,
            "frame_sha256": self.frame_sha256,
            "image_bytes": len(self.image_bytes),
            "roi": list(self.roi),
            "roi_reviewed": self.roi_reviewed,
        }

    def to_wire(self) -> dict[str, Any]:
        return {
            "v": 1,
            "id": self.request_id,
            "op": "cloud.complete",
            "session_id": self.session_id,
            "provider": self.provider,
            "model": self.model,
            "scope": self.scope,
            "purpose": self.purpose,
            "frame_sha256": self.frame_sha256,
            "roi": list(self.roi),
            "roi_reviewed": self.roi_reviewed,
            "frame_sensitive": self.frame_sensitive,
            "target": self.target,
            "mime_type": self.mime_type,
            "image_base64": base64.b64encode(self.image_bytes).decode("ascii"),
            "instruction": self.instruction,
            "history": list(self.history),
        }

    @classmethod
    def from_wire(cls, value: Any) -> CloudRequest:
        if not isinstance(value, Mapping):
            raise CloudProtocolError("invalid_request", "request frame must be a JSON object")
        keys = set(value)
        missing = _WIRE_REQUEST_KEYS - keys
        extra = keys - _WIRE_REQUEST_KEYS
        if missing or extra:
            raise CloudProtocolError(
                "invalid_request",
                f"request fields invalid (missing={sorted(missing)}, extra={sorted(extra)})",
            )
        if value.get("v") != 1 or type(value.get("v")) is not int:
            raise CloudProtocolError("invalid_request", "unsupported request version")
        if value.get("op") != "cloud.complete":
            raise CloudProtocolError("invalid_request", "unsupported broker operation")
        request_id = value.get("id")
        if not isinstance(request_id, str) or not _REQUEST_ID_RE.fullmatch(request_id):
            raise CloudProtocolError("invalid_request", "request id is malformed")
        session_id = value.get("session_id")
        if not isinstance(session_id, str) or not _SESSION_ID_RE.fullmatch(session_id):
            raise CloudProtocolError("invalid_request", "session_id is malformed")
        provider = _require_str(value.get("provider"), "provider")
        model = _require_str(value.get("model"), "model")
        scope = _require_str(value.get("scope"), "scope")
        purpose = _require_str(value.get("purpose"), "purpose")
        frame_sha = value.get("frame_sha256")
        if not isinstance(frame_sha, str) or not _HASH_RE.fullmatch(frame_sha):
            raise CloudProtocolError("invalid_request", "frame_sha256 is malformed")
        roi = validate_roi(value.get("roi"))
        roi_reviewed = value.get("roi_reviewed")
        if type(roi_reviewed) is not bool:
            raise CloudProtocolError("invalid_request", "roi_reviewed must be a boolean")
        frame_sensitive = value.get("frame_sensitive")
        if type(frame_sensitive) is not bool:
            raise CloudProtocolError("invalid_request", "frame_sensitive must be a boolean")
        target_map = _sanitize_target(value.get("target"))
        mime_type = value.get("mime_type")
        if not isinstance(mime_type, str) or mime_type not in _ALLOWED_MIME_TYPES:
            raise CloudProtocolError("invalid_request", "mime_type is unsupported")
        encoded = value.get("image_base64")
        if not isinstance(encoded, str) or not encoded:
            raise CloudProtocolError("invalid_request", "image_base64 must be a string")
        if len(encoded) > ((MAX_CLOUD_IMAGE_BYTES + 2) // 3) * 4:
            raise CloudProtocolError("image_too_large", "encoded crop exceeds image size limit")
        try:
            image = base64.b64decode(encoded.encode("ascii"), validate=True)
        except (UnicodeEncodeError, binascii.Error, ValueError) as exc:
            raise CloudProtocolError("invalid_request", "image_base64 is invalid") from exc
        if not image or len(image) > MAX_CLOUD_IMAGE_BYTES:
            raise CloudProtocolError("image_too_large", "crop image size is invalid")
        if sha256_hex(image) != frame_sha:
            raise CloudProtocolError("frame_mismatch", "crop bytes do not match frame_sha256")
        instruction = value.get("instruction")
        if not isinstance(instruction, str) or not instruction.strip():
            raise CloudProtocolError("invalid_request", "instruction must be non-empty")
        if len(instruction) > MAX_CLOUD_INSTRUCTION_CHARS:
            raise CloudProtocolError("invalid_request", "instruction exceeds size limit")
        history_raw = value.get("history")
        if not isinstance(history_raw, list) or len(history_raw) > MAX_CLOUD_HISTORY_ITEMS:
            raise CloudProtocolError("invalid_request", "history must be a bounded list")
        try:
            history = redact_history(history_raw)
        except ValueError as exc:
            raise CloudProtocolError("invalid_request", str(exc)) from exc
        return cls(
            request_id=request_id,
            session_id=session_id,
            provider=provider,
            model=model,
            scope=scope,
            purpose=purpose,
            frame_sha256=frame_sha,
            roi=roi,
            roi_reviewed=roi_reviewed,
            frame_sensitive=frame_sensitive,
            target=target_map,
            mime_type=mime_type,
            image_bytes=image,
            instruction=redact_text(instruction),
            history=history,
        )


@dataclass(frozen=True)
class CloudCompletion:
    content: str
    provider: str
    model: str
    image_bytes: int
    frame_sha256: str
    call_index: int
    max_calls: int
    purpose: str

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> CloudCompletion:
        required = {
            "content",
            "provider",
            "model",
            "image_bytes",
            "frame_sha256",
            "call_index",
            "max_calls",
            "purpose",
        }
        if set(value) != required:
            raise CloudProtocolError("invalid_response", "broker response fields are invalid")
        content = value.get("content")
        if not isinstance(content, str) or not content.strip():
            raise CloudProtocolError("invalid_response", "provider content is empty")
        if len(content) > MAX_CLOUD_RESPONSE_CHARS:
            raise CloudProtocolError("invalid_response", "provider content exceeds limit")
        provider = _require_str(value.get("provider"), "provider", max_chars=128)
        model = _require_str(value.get("model"), "model", max_chars=128)
        purpose = _require_str(value.get("purpose"), "purpose", max_chars=128)
        image_bytes = value.get("image_bytes")
        call_index = value.get("call_index")
        max_calls = value.get("max_calls")
        if type(image_bytes) is not int or image_bytes <= 0:
            raise CloudProtocolError("invalid_response", "image_bytes is invalid")
        if type(call_index) is not int or not 1 <= call_index <= 10:
            raise CloudProtocolError("invalid_response", "call_index is invalid")
        if type(max_calls) is not int or not 1 <= max_calls <= 10:
            raise CloudProtocolError("invalid_response", "max_calls is invalid")
        frame_sha = value.get("frame_sha256")
        if not isinstance(frame_sha, str) or not _HASH_RE.fullmatch(frame_sha):
            raise CloudProtocolError("invalid_response", "frame_sha256 is malformed")
        return cls(
            content=content,
            provider=provider,
            model=model,
            image_bytes=image_bytes,
            frame_sha256=frame_sha,
            call_index=call_index,
            max_calls=max_calls,
            purpose=purpose,
        )


def make_ok_response(request_id: str, completion: CloudCompletion) -> dict[str, Any]:
    return {
        "id": request_id,
        "ok": True,
        "result": {
            "content": completion.content,
            "provider": completion.provider,
            "model": completion.model,
            "image_bytes": completion.image_bytes,
            "frame_sha256": completion.frame_sha256,
            "call_index": completion.call_index,
            "max_calls": completion.max_calls,
            "purpose": completion.purpose,
        },
    }


def make_error_response(request_id: str, error: CloudError) -> dict[str, Any]:
    return {
        "id": request_id,
        "ok": False,
        "error": {"code": error.code, "message": error.message},
    }


def _error_from_wire(error: Any) -> CloudError:
    if not isinstance(error, Mapping):
        return CloudProtocolError("invalid_response", "broker error payload is malformed")
    code = error.get("code")
    message = error.get("message")
    if not isinstance(code, str) or not isinstance(message, str):
        return CloudProtocolError("invalid_response", "broker error fields are malformed")
    if code == "provider_timeout":
        return CloudTimeoutError(code, message)
    if code in {
        "provider_unavailable",
        "provider_config_missing",
        "provider_credentials_missing",
        "cloud_disabled",
        "cloud_unavailable",
        "transport_error",
        "provider_response_too_large",
        "invalid_provider_response",
    }:
        return CloudUnavailableError(code, message)
    if code in {
        "invalid_request",
        "invalid_response",
        "frame_too_large",
        "depth_exceeded",
        "invalid_json",
        "unsupported_descriptor",
        "invalid_consent_file",
    }:
        return CloudProtocolError(code, message)
    return CloudDeniedError(code, message)


class CloudBrokerClient:
    """Local-only UDS client; refuses cloud when mode is ``local``."""

    def __init__(
        self,
        socket_path: Path | str | None = None,
        *,
        mode: CloudMode = "local",
        timeout: float = 10.0,
        max_frame_bytes: int = MAX_CLOUD_WIRE_FRAME_BYTES,
    ) -> None:
        if mode not in {"local", "hybrid", "cloud"}:
            raise ValueError("mode must be local, hybrid, or cloud")
        if timeout <= 0:
            raise ValueError("timeout must be positive")
        self._socket_path = Path(socket_path) if socket_path is not None else None
        self._mode = mode
        self._timeout = float(timeout)
        self._max_frame_bytes = int(max_frame_bytes)
        if self._socket_path is not None and self._socket_path.exists():
            info = self._socket_path.lstat()
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISSOCK(info.st_mode):
                raise ValueError(f"cloud broker path is not a Unix socket: {self._socket_path}")

    @property
    def mode(self) -> CloudMode:
        return self._mode

    @property
    def socket_path(self) -> Path:
        if self._socket_path is None:
            self._socket_path = default_broker_socket()
        return self._socket_path

    def complete(
        self,
        *,
        session_id: str,
        provider: str,
        model: str,
        scope: str,
        purpose: str,
        image_bytes: bytes,
        mime_type: str = "image/png",
        instruction: str,
        history: Sequence[Mapping[str, Any]] | None = None,
        roi: tuple[int, int, int, int],
        roi_reviewed: bool,
        target: Mapping[str, Any] | str | None,
        frame_sensitive: bool = False,
        atspi_nodes: Sequence[object] | None = None,
    ) -> CloudCompletion:
        if not cloud_mode_enabled(self._mode):
            raise CloudDeniedError(
                "cloud_disabled", "cloud is disabled in local-only mode; no request was sent"
            )
        request = CloudRequest.create(
            session_id=session_id,
            provider=provider,
            model=model,
            scope=scope,
            purpose=purpose,
            image_bytes=image_bytes,
            mime_type=mime_type,
            instruction=instruction,
            history=history,
            roi=roi,
            roi_reviewed=roi_reviewed,
            target=target,
            frame_sensitive=frame_sensitive,
        )
        assert_cloud_content_allowed(
            target=request.target, atspi_nodes=atspi_nodes, frame_sensitive=request.frame_sensitive
        )
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self._timeout)
        try:
            try:
                sock.connect(str(self.socket_path))
                verify_same_uid(sock)
            except (OSError, ProtocolError) as exc:
                raise CloudUnavailableError(
                    "cloud_unavailable", f"cloud broker unavailable: {exc}"
                ) from exc
            conn = JsonlConnection(sock, max_frame_bytes=self._max_frame_bytes)
            try:
                try:
                    conn.send_frame({"op": "cloud.review", "review": request.review()})
                    with conn.recv_frame() as review:
                        if review.fds or not isinstance(review.value, Mapping):
                            raise CloudProtocolError("invalid_response", "invalid crop review")
                        if review.value.get("ok") is False:
                            raise _error_from_wire(review.value.get("error"))
                        if review.value != {"approved": request.frame_sha256}:
                            raise CloudProtocolError("invalid_response", "crop review mismatch")
                    conn.send_frame(request.to_wire())
                    with conn.recv_frame() as frame:
                        if frame.fds:
                            raise CloudProtocolError("invalid_response", "unexpected descriptor")
                        response = frame.value
                except TimeoutError as exc:
                    raise CloudTimeoutError(
                        "broker_timeout", "cloud broker request timed out"
                    ) from exc
                except (ProtocolError, OSError, EOFError) as exc:
                    raise CloudUnavailableError(
                        "transport_error", f"cloud broker transport failed: {exc}"
                    ) from exc
            finally:
                conn.close_pending()
        finally:
            sock.close()
        if not isinstance(response, Mapping):
            raise CloudProtocolError("invalid_response", "broker response is not an object")
        if response.get("id") != request.request_id:
            raise CloudProtocolError("invalid_response", "broker response id mismatch")
        if response.get("ok") is True:
            result = response.get("result")
            if not isinstance(result, Mapping):
                raise CloudProtocolError("invalid_response", "broker success missing result")
            return CloudCompletion.from_mapping(result)
        if response.get("ok") is False:
            raise _error_from_wire(response.get("error"))
        raise CloudProtocolError("invalid_response", "broker response is malformed")

    async def acomplete(self, **kwargs: Any) -> CloudCompletion:
        return await asyncio.to_thread(self.complete, **kwargs)


__all__ = [
    "CloudBrokerClient",
    "CloudCompletion",
    "CloudRequest",
    "MAX_CLOUD_IMAGE_BYTES",
    "MAX_CLOUD_WIRE_FRAME_BYTES",
    "default_broker_socket",
    "make_error_response",
    "make_ok_response",
]
