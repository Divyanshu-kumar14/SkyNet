#!/usr/bin/env python3
"""Refuse to run unless the current process is inside a disposable SkyNet session."""

from __future__ import annotations

import json
import os
import socket
import stat
import sys
from pathlib import Path
from typing import Any

SENSITIVE_EXACT = {
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
    "AWS_SESSION_TOKEN",
    "AZURE_CLIENT_SECRET",
    "GH_TOKEN",
    "GITHUB_TOKEN",
    "GITLAB_TOKEN",
    "GNOME_KEYRING_CONTROL",
    "GOOGLE_APPLICATION_CREDENTIALS",
    "HF_TOKEN",
    "KUBECONFIG",
    "NETRC",
    "NPM_TOKEN",
    "OPENAI_API_KEY",
    "PYPI_TOKEN",
    "SSH_AUTH_SOCK",
    "TWINE_PASSWORD",
    "VAULT_TOKEN",
}
SENSITIVE_PREFIXES = (
    "ANTHROPIC_",
    "AWS_",
    "AZURE_",
    "CLOUDFLARE_",
    "DEEPSEEK_",
    "DOCKER_",
    "GEMINI_",
    "GROQ_",
    "OPENAI_",
    "SKYNET_CLOUD_",
    "XAI_",
)
REQUIRED_MARKER_KEYS = {
    "version",
    "runtime_dir",
    "home",
    "uid",
    "compositor_pid",
    "sentinel_root",
}


class Refused(Exception):
    """A session precondition failed."""


def _refuse(message: str) -> None:
    raise Refused(message)


def _check_no_credentials() -> None:
    for name, value in os.environ.items():
        if not value:
            continue
        if name in SENSITIVE_EXACT or name.startswith(SENSITIVE_PREFIXES):
            _refuse(f"real credential environment variable is present: {name}")


def _check_owned_private(path: Path, label: str, uid: int, *, want_dir: bool = False) -> Path:
    try:
        resolved = path.resolve(strict=True)
    except OSError as exc:
        _refuse(f"{label} does not exist: {path} ({exc})")
    try:
        info = resolved.stat()
    except OSError as exc:
        _refuse(f"{label} cannot be inspected: {path} ({exc})")
    if want_dir and not stat.S_ISDIR(info.st_mode):
        _refuse(f"{label} is not a directory: {resolved}")
    if not want_dir and not stat.S_ISREG(info.st_mode):
        _refuse(f"{label} is not a regular file: {resolved}")
    if info.st_uid != uid:
        _refuse(f"{label} is owned by uid {info.st_uid}, expected {uid}: {resolved}")
    if info.st_mode & 0o077:
        _refuse(f"{label} permissions are too broad: {resolved}")
    return resolved


def _load_marker(uid: int) -> tuple[dict[str, Any], Path]:
    raw_marker = os.environ.get("SKYNET_SESSION_MARKER")
    if not raw_marker:
        _refuse("missing isolation marker (SKYNET_SESSION_MARKER is not set)")
    marker_path = Path(raw_marker)
    if not marker_path.is_absolute():
        _refuse("isolation marker path must be absolute")
    try:
        link_info = marker_path.lstat()
    except OSError as exc:
        _refuse(f"isolation marker not found: {marker_path} ({exc})")
    if stat.S_ISLNK(link_info.st_mode):
        _refuse(f"isolation marker must not be a symlink: {marker_path}")
    resolved = _check_owned_private(marker_path, "isolation marker", uid)
    if resolved.stat().st_mode & 0o200:
        _refuse("isolation marker must be read-only")
    try:
        payload = json.loads(resolved.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        _refuse(f"isolation marker is not valid JSON: {exc}")
    if not isinstance(payload, dict):
        _refuse("isolation marker must be a JSON object")
    missing = REQUIRED_MARKER_KEYS - payload.keys()
    if missing:
        _refuse(f"isolation marker is missing fields: {sorted(missing)}")
    extra = payload.keys() - REQUIRED_MARKER_KEYS
    if extra:
        _refuse(f"isolation marker has unexpected fields: {sorted(extra)}")
    if payload["version"] != 1:
        _refuse("isolation marker version must be 1")
    if isinstance(payload["uid"], bool) or not isinstance(payload["uid"], int):
        _refuse("isolation marker uid must be an integer")
    if payload["uid"] != uid:
        _refuse(f"isolation marker uid {payload['uid']} does not match effective uid {uid}")
    if isinstance(payload["compositor_pid"], bool) or not isinstance(
        payload["compositor_pid"], int
    ):
        _refuse("isolation marker compositor_pid must be an integer")
    if payload["compositor_pid"] <= 0:
        _refuse("isolation marker compositor_pid must be positive")
    for field in ("runtime_dir", "home", "sentinel_root"):
        value = payload[field]
        if not isinstance(value, str) or not value or not Path(value).is_absolute():
            _refuse(f"isolation marker {field} must be an absolute path")
    return payload, resolved


def _resolve_env_dir(name: str, uid: int) -> Path:
    raw = os.environ.get(name)
    if not raw:
        _refuse(f"{name} is not set")
    path = Path(raw)
    if not path.is_absolute():
        _refuse(f"{name} must be an absolute path")
    return _check_owned_private(path, name, uid, want_dir=True)


def _check_sentinel(value: str, uid: int, home: Path, runtime: Path) -> Path:
    sentinel = Path(value)
    if not sentinel.is_absolute():
        _refuse("sentinel root must be an absolute path")
    try:
        resolved = sentinel.resolve(strict=True)
    except OSError as exc:
        _refuse(f"sentinel root does not exist: {sentinel} ({exc})")
    info = resolved.stat()
    if not stat.S_ISDIR(info.st_mode):
        _refuse(f"sentinel root is not a directory: {resolved}")
    if resolved == home or resolved.is_relative_to(home):
        _refuse("sentinel root must be external to the fixture HOME")
    if resolved == runtime or resolved.is_relative_to(runtime):
        _refuse("sentinel root must be external to XDG_RUNTIME_DIR")
    if info.st_mode & 0o222:
        _refuse(f"external sentinel root is writable: {resolved}")
    if info.st_uid not in {uid, 0}:
        _refuse(f"sentinel root has unexpected owner uid {info.st_uid}: {resolved}")

    pending = [resolved]
    while pending:
        current = pending.pop()
        try:
            current_info = current.lstat()
        except OSError as exc:
            _refuse(f"cannot inspect sentinel path {current}: {exc}")
        if stat.S_ISLNK(current_info.st_mode):
            _refuse(f"sentinel path must not contain symlinks: {current}")
        if current_info.st_mode & 0o222:
            _refuse(f"external sentinel path is writable: {current}")
        if stat.S_ISDIR(current_info.st_mode):
            try:
                pending.extend(current.iterdir())
            except OSError as exc:
                _refuse(f"cannot list sentinel directory {current}: {exc}")
    return resolved


def _check_state_dir(uid: int, home: Path) -> None:
    raw = os.environ.get("SKYNET_FIXTURE_STATE_DIR") or str(home / "state")
    path = Path(raw)
    if not path.is_absolute():
        _refuse("SKYNET_FIXTURE_STATE_DIR must be an absolute path")
    try:
        resolved = path.resolve(strict=False)
    except OSError as exc:
        _refuse(f"cannot resolve fixture state directory: {exc}")
    if resolved == home or not resolved.is_relative_to(home):
        _refuse(f"fixture state directory escapes HOME: {path} -> {resolved}")

    if resolved.exists():
        try:
            info = resolved.lstat()
        except OSError as exc:
            _refuse(f"cannot inspect fixture state directory: {exc}")
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            _refuse(f"fixture state directory is not a real directory: {resolved}")
        if info.st_uid != uid:
            _refuse(f"fixture state directory is not owned by uid {uid}: {resolved}")
        if info.st_mode & 0o077:
            _refuse(f"fixture state directory permissions are too broad: {resolved}")
    else:
        ancestor = resolved.parent
        while ancestor != home and not ancestor.exists():
            ancestor = ancestor.parent
        if ancestor == home or not ancestor.is_relative_to(home):
            _refuse(f"fixture state directory has no trusted parent inside HOME: {resolved}")
        info = ancestor.stat()
        if info.st_uid != uid:
            _refuse(f"fixture state parent is not owned by uid {uid}: {ancestor}")
        if info.st_mode & 0o077:
            _refuse(f"fixture state parent permissions are too broad: {ancestor}")


def check_boundary(sentinel: Path) -> None:
    if os.geteuid() != 1001 or os.getegid() != 1001:
        _refuse("disposable UID/GID required")
    for kind in ("uid", "gid"):
        mapping = Path(f"/proc/self/{kind}_map").read_text().split()
        if len(mapping) != 3 or mapping[0] != "1001" or mapping[2] != "1":
            _refuse(f"single disposable {kind} mapping required")
    if {name for _, name in socket.if_nameindex()} != {"lo"}:
        _refuse("loopback-only network required")
    for path in (sentinel, Path(__file__).resolve().parents[1]):
        if not os.statvfs(path).f_flag & os.ST_RDONLY:
            _refuse(f"read-only mount required for {path}")


def validate() -> dict[str, Any]:
    uid = os.geteuid()
    _check_no_credentials()
    payload, _ = _load_marker(uid)

    home = _resolve_env_dir("HOME", uid)
    runtime = _resolve_env_dir("XDG_RUNTIME_DIR", uid)

    marker_home = _check_owned_private(
        Path(payload["home"]), "isolation marker home", uid, want_dir=True
    )
    marker_runtime = _check_owned_private(
        Path(payload["runtime_dir"]), "isolation marker runtime_dir", uid, want_dir=True
    )
    if home != marker_home:
        _refuse(f"HOME does not match isolation marker home: {home} != {marker_home}")
    if runtime != marker_runtime:
        _refuse(
            f"XDG_RUNTIME_DIR does not match isolation marker runtime_dir: "
            f"{runtime} != {marker_runtime}"
        )
    if home == runtime or home.is_relative_to(runtime) or runtime.is_relative_to(home):
        _refuse("HOME and XDG_RUNTIME_DIR must be separate directories")

    _check_state_dir(uid, home)
    sentinel = _check_sentinel(payload["sentinel_root"], uid, home, runtime)
    check_boundary(sentinel)
    return {
        "runtime_dir": str(runtime),
        "home": str(home),
        "uid": uid,
        "compositor_pid": payload["compositor_pid"],
        "sentinel_root": str(sentinel),
    }


def main() -> int:
    try:
        validate()
    except Refused as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
