"""Pinned model manifests, lockfiles, file verification, and shared errors.

This module intentionally depends only on the standard library, PyYAML, and
platformdirs so that maintenance scripts can import it with the system Python
without loading the HTTP client stack.
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import platformdirs
import yaml

MAX_CONTEXT_TOKENS = 8192
MAX_IMAGE_TOKENS = 1280
MAX_OUTPUT_TOKENS = 120
MAX_IMAGE_BYTES = 8 * 1024 * 1024
MAX_RESPONSE_BYTES = 1024 * 1024
PROMPT_CONVENTIONS = frozenset({"qwen3-vl", "jedi-3b-1080p", "gui-owl-1.5"})

_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+\Z")
_REVISION_RE = re.compile(r"^[0-9a-f]{40}\Z")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}\Z")
_FILENAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]*\Z")
_RUNTIME_VERSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]*@[0-9a-f]{40}\Z")
_MUTABLE_REF_NAMES = frozenset({"latest", "main", "master", "head"})


class ModelError(RuntimeError):
    """Base class for classified local model errors."""

    default_code = "model_error"

    def __init__(self, message: str, *, code: str | None = None) -> None:
        super().__init__(message)
        self.code = code or self.default_code


class ModelManifestError(ModelError):
    default_code = "model_manifest_invalid"


class ModelUnavailableError(ModelError):
    default_code = "model_unavailable"


class ModelTimeoutError(ModelError):
    default_code = "model_timeout"


class ModelCancelledError(ModelError):
    default_code = "model_cancelled"


class ModelResponseError(ModelError):
    default_code = "model_response_invalid"


class ModelPlanFailure(ModelResponseError):
    default_code = "model_plan_failure"


class ModelRequestError(ModelError):
    default_code = "model_request_invalid"


class ModelRuntimeError(ModelError):
    default_code = "model_runtime_error"


@dataclass(frozen=True)
class ModelPaths:
    """Resolved on-disk model artifacts after verification."""

    weights: Path
    mmproj: Path


@dataclass(frozen=True)
class ModelManifest:
    """Immutable locked description of one local VLM artifact pair and runtime."""

    repo: str
    revision: str
    weights_file: str
    weights_sha256: str
    mmproj_file: str
    mmproj_sha256: str
    license: str
    runtime_version: str
    weights_size: int | None = None
    mmproj_size: int | None = None
    runtime: str = "llama.cpp"
    context: int = MAX_CONTEXT_TOKENS
    image_max_tokens: int = MAX_IMAGE_TOKENS
    ngl: int = 99
    max_output_tokens: int = MAX_OUTPUT_TOKENS
    prompt_convention: str = "gui-owl-1.5"
    model_id: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.repo, str) or not _REPO_RE.fullmatch(self.repo):
            raise ModelManifestError(f"invalid model repo: {self.repo!r}")
        if not isinstance(self.revision, str) or not _REVISION_RE.fullmatch(self.revision):
            raise ModelManifestError(
                "model revision must be an immutable 40-character lowercase commit SHA"
            )
        for label, filename in (
            ("weights_file", self.weights_file),
            ("mmproj_file", self.mmproj_file),
        ):
            if not isinstance(filename, str) or not _FILENAME_RE.fullmatch(filename):
                raise ModelManifestError(f"invalid {label}: {filename!r}")
            if "/" in filename or "\\" in filename or filename in {".", ".."}:
                raise ModelManifestError(f"{label} must be a basename without path traversal")
            if not filename.lower().endswith(".gguf"):
                raise ModelManifestError(f"{label} must be a .gguf file")
        if self.weights_file == self.mmproj_file:
            raise ModelManifestError("weights_file and mmproj_file must be distinct artifacts")
        for label, digest in (
            ("weights_sha256", self.weights_sha256),
            ("mmproj_sha256", self.mmproj_sha256),
        ):
            if not isinstance(digest, str) or not _SHA256_RE.fullmatch(digest):
                raise ModelManifestError(f"{label} must be a lowercase 64-character sha256")
            if digest == "0" * 64:
                raise ModelManifestError(f"{label} must not be an all-zero placeholder")
        if not isinstance(self.license, str) or not self.license.strip():
            raise ModelManifestError("license metadata is required")
        if (
            not isinstance(self.runtime_version, str)
            or not _RUNTIME_VERSION_RE.fullmatch(self.runtime_version)
            or self.runtime_version.rsplit("@", 1)[0].lower() in _MUTABLE_REF_NAMES
        ):
            raise ModelManifestError(
                "runtime_version must pin a version and a 40-character lowercase commit SHA"
            )
        if self.weights_size is not None and not _positive_int(self.weights_size):
            raise ModelManifestError("weights_size must be a positive integer")
        if self.mmproj_size is not None and not _positive_int(self.mmproj_size):
            raise ModelManifestError("mmproj_size must be a positive integer")
        if not isinstance(self.runtime, str) or not self.runtime.strip():
            raise ModelManifestError("runtime metadata is required")
        if not _positive_int(self.context) or self.context > MAX_CONTEXT_TOKENS:
            raise ModelManifestError(f"context must be between 1 and {MAX_CONTEXT_TOKENS} tokens")
        if not _positive_int(self.image_max_tokens) or self.image_max_tokens > MAX_IMAGE_TOKENS:
            raise ModelManifestError(f"image_max_tokens must be between 1 and {MAX_IMAGE_TOKENS}")
        if not _non_negative_int(self.ngl) or self.ngl > 999:
            raise ModelManifestError("ngl must be between 0 and 999")
        if not _positive_int(self.max_output_tokens) or self.max_output_tokens > MAX_OUTPUT_TOKENS:
            raise ModelManifestError(f"max_output_tokens must be between 1 and {MAX_OUTPUT_TOKENS}")
        if (
            not isinstance(self.prompt_convention, str)
            or self.prompt_convention not in PROMPT_CONVENTIONS
        ):
            allowed = ", ".join(sorted(PROMPT_CONVENTIONS))
            raise ModelManifestError(f"prompt_convention must be one of: {allowed}")
        if not isinstance(self.model_id, str):
            raise ModelManifestError("model_id must be a string")


def _positive_int(value: object) -> bool:
    return type(value) is int and value > 0


def _non_negative_int(value: object) -> bool:
    return type(value) is int and value >= 0


def repo_root() -> Path:
    """Return the source checkout/package root when running from the repo."""

    return Path(__file__).resolve().parents[3]


def default_models_dir() -> Path:
    """Return the user-local model cache directory (never auto-downloaded)."""

    override = os.environ.get("SKYNET_MODELS_DIR", "").strip()
    if override:
        return Path(override).expanduser()
    return Path(platformdirs.user_data_dir("skynet")) / "models"


def default_socket_path() -> Path:
    """Return the default UDS path for the local llama.cpp server."""

    override = os.environ.get("SKYNET_LLAMA_SOCKET", "").strip()
    if override:
        return Path(override).expanduser()
    runtime = os.environ.get("XDG_RUNTIME_DIR", "").strip()
    if not runtime:
        raise RuntimeError("XDG_RUNTIME_DIR is required for the default model socket")
    return Path(runtime) / "skynet" / "llama.sock"


def _sha256_fd(fd: int) -> str:
    digest = hashlib.sha256()
    while True:
        chunk = os.read(fd, 1024 * 1024)
        if not chunk:
            break
        digest.update(chunk)
    return digest.hexdigest()


def sha256_file(path: Path) -> str:
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags)
    try:
        return _sha256_fd(fd)
    finally:
        os.close(fd)


def _validate_models_dir(models_dir: Path) -> None:
    try:
        info = models_dir.lstat()
    except FileNotFoundError as exc:
        raise ModelUnavailableError(
            f"missing models directory: {models_dir}",
            code="model_artifact_missing",
        ) from exc
    except OSError as exc:
        raise ModelUnavailableError(
            f"cannot inspect models directory {models_dir}: {exc}",
            code="model_artifact_unreadable",
        ) from exc
    if stat.S_ISLNK(info.st_mode):
        raise ModelUnavailableError(
            f"refusing symlink models directory: {models_dir}",
            code="model_artifact_symlink",
        )
    if not stat.S_ISDIR(info.st_mode):
        raise ModelUnavailableError(
            f"models path is not a directory: {models_dir}",
            code="model_artifact_invalid",
        )
    if info.st_uid != os.getuid():
        raise ModelUnavailableError(
            f"models directory owned by another uid: {models_dir}",
            code="model_artifact_invalid",
        )


def verify_model_files(manifest: ModelManifest, models_dir: Path) -> ModelPaths:
    """Verify presence, size, non-symlink status, and SHA-256 of locked artifacts."""

    _validate_models_dir(models_dir)
    resolved: dict[str, Path] = {}
    for label, filename, expected_sha, expected_size in (
        ("weights", manifest.weights_file, manifest.weights_sha256, manifest.weights_size),
        ("mmproj", manifest.mmproj_file, manifest.mmproj_sha256, manifest.mmproj_size),
    ):
        path = models_dir / filename
        flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(path, flags)
        except FileNotFoundError as exc:
            raise ModelUnavailableError(
                f"missing {label} file: {path}",
                code="model_artifact_missing",
            ) from exc
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise ModelUnavailableError(
                    f"refusing symlink model artifact for {label}: {path}",
                    code="model_artifact_symlink",
                ) from exc
            raise ModelUnavailableError(
                f"cannot open {label} file {path}: {exc}",
                code="model_artifact_unreadable",
            ) from exc
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                raise ModelUnavailableError(
                    f"model {label} artifact is not a regular file: {path}",
                    code="model_artifact_invalid",
                )
            if expected_size is not None and info.st_size != expected_size:
                raise ModelUnavailableError(
                    f"{label} size mismatch for {path}: expected {expected_size}, "
                    f"got {info.st_size}",
                    code="model_artifact_size_mismatch",
                )
            actual_sha = _sha256_fd(fd)
        finally:
            os.close(fd)
        if actual_sha != expected_sha:
            raise ModelUnavailableError(
                f"{label} sha256 mismatch for {path}: expected {expected_sha}, got {actual_sha}",
                code="model_artifact_hash_mismatch",
            )
        resolved[label] = path
    return ModelPaths(weights=resolved["weights"], mmproj=resolved["mmproj"])


_MANIFEST_FIELDS = frozenset(
    {
        "repo",
        "revision",
        "weights_file",
        "weights_sha256",
        "mmproj_file",
        "mmproj_sha256",
        "license",
        "runtime_version",
        "weights_size",
        "mmproj_size",
        "runtime",
        "context",
        "image_max_tokens",
        "ngl",
        "max_output_tokens",
        "prompt_convention",
    }
)


def load_lock_document(lock_path: Path) -> dict[str, Any]:
    """Load and shape-check a versioned YAML lockfile."""

    try:
        raw = lock_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ModelManifestError(f"cannot read lockfile {lock_path}: {exc}") from exc
    try:
        document = yaml.safe_load(raw)
    except yaml.YAMLError as exc:
        raise ModelManifestError(f"invalid YAML in lockfile {lock_path}: {exc}") from exc
    if not isinstance(document, dict) or document.get("version") != 1:
        raise ModelManifestError("lockfile must be a version: 1 mapping")
    models = document.get("models")
    if not isinstance(models, dict) or not models:
        raise ModelManifestError("lockfile must define a non-empty models mapping")
    return document


def load_model_manifest(lock_path: Path, model_id: str) -> ModelManifest:
    """Load one pinned model manifest from a versioned YAML lockfile."""

    document = load_lock_document(lock_path)
    models = document["models"]
    if model_id not in models:
        raise ModelManifestError(f"model {model_id!r} is not pinned in {lock_path}")
    entry = models[model_id]
    if not isinstance(entry, dict):
        raise ModelManifestError(f"model {model_id!r} manifest must be a mapping")
    unknown = sorted(set(entry) - _MANIFEST_FIELDS)
    if unknown:
        raise ModelManifestError(f"unknown manifest fields for {model_id!r}: {', '.join(unknown)}")
    try:
        return ModelManifest(**entry, model_id=model_id)
    except TypeError as exc:
        raise ModelManifestError(f"invalid manifest for {model_id!r}: {exc}") from exc


def default_model_id(lock_path: Path) -> str:
    document = load_lock_document(lock_path)
    models = document.get("models")
    if not isinstance(models, dict) or not models:
        raise ModelManifestError("lockfile must define a non-empty models mapping")
    default = document.get("default_model")
    if not isinstance(default, str) or not default.strip():
        raise ModelManifestError("lockfile must define a non-empty string default_model")
    if default not in models:
        raise ModelManifestError(f"default_model {default!r} is not pinned in {lock_path}")
    return default


def resolve_models_lock() -> Path:
    """Resolve `config/models.lock` from env override, checkout, or installed path."""

    override = os.environ.get("SKYNET_MODELS_LOCK", "").strip()
    if override:
        explicit = Path(override).expanduser()
        if explicit.is_file():
            return explicit
        raise FileNotFoundError(f"models.lock not found at SKYNET_MODELS_LOCK={explicit}")
    for candidate in (
        repo_root() / "config" / "models.lock",
        Path("/usr/share/skynet/config/models.lock"),
    ):
        if candidate.is_file():
            return candidate
    raise FileNotFoundError("models.lock not found; set SKYNET_MODELS_LOCK")


def load_action_schema() -> dict[str, Any]:
    """Load the authored action JSON Schema from the installed or checkout path."""

    candidates: list[Path] = []
    override = os.environ.get("SKYNET_ACTION_SCHEMA", "").strip()
    if override:
        candidates.append(Path(override).expanduser())
    candidates.extend(
        [
            Path(__file__).resolve().parents[3] / "proto" / "v1" / "action.schema.json",
            Path("/usr/share/skynet/proto/action.schema.json"),
            Path("/usr/share/skynet/proto/v1/action.schema.json"),
        ]
    )
    for candidate in candidates:
        if candidate.is_file():
            loaded = json.loads(candidate.read_text(encoding="utf-8"))
            if not isinstance(loaded, dict):
                raise ModelManifestError(f"action schema {candidate} must be a JSON object")
            return loaded
    raise FileNotFoundError("action.schema.json not found; set SKYNET_ACTION_SCHEMA")
