"""Local diagnostics and redacted report generator for `skynet doctor`."""

from __future__ import annotations

import asyncio
import getpass
import importlib.util
import json
import os
import re
import shutil
import socket
import stat
import subprocess
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import yaml

from skynet_agent.audit import resolve_audit_path, resolve_journal_dir
from skynet_agent.models.base import (
    ModelError,
    ModelManifestError,
    default_model_id,
    default_models_dir,
    default_socket_path,
    load_model_manifest,
    resolve_models_lock,
    verify_model_files,
)
from skynet_agent.models.llama import VLMClient
from skynet_agent.protocol import ProtocolError
from skynet_agent.service import (
    AGENT_SOCKET_FILE,
    CONTROL_SOCKET_FILE,
    DAEMON_SOCKET_FILE,
    STOP_SOCKET_FILE,
    send_agent_request,
)
from skynet_agent.transport import verify_same_uid

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
VERIFIED_HYPRLAND_VERSION = "0.57.2"
MIN_RECOMMENDED_VRAM_MIB = 5120
_REQUIRED_CLI_TOOLS = ("grim", "hyprctl", "systemctl")
_PROXY_ENV_KEYS = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
)
_SECRET_PATTERNS = (
    (re.compile(r"sk-[A-Za-z0-9_-]{8,}"), "<redacted-secret>"),
    (re.compile(r"ghp_[A-Za-z0-9]{12,}"), "<redacted-secret>"),
    (re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._-]+"), r"\1<redacted-secret>"),
    (re.compile(r"(?i)(api_key|password|token|secret)=([^\s&]+)"), r"\1=<redacted>"),
)


def _find_binary(
    name: str,
    *,
    explicit: Path | None = None,
    env_var: str | None = None,
) -> Path | None:
    if explicit is not None:
        return explicit if explicit.exists() else None
    if env_var:
        raw = os.environ.get(env_var, "").strip()
        if raw:
            candidate = Path(raw)
            if candidate.exists():
                return candidate
    found = shutil.which(name)
    if found:
        return Path(found)
    repo_root = Path(__file__).resolve().parents[2]
    for profile in ("debug", "release"):
        candidate = repo_root / "target" / profile / name
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate
    return None


def _run_short(args: list[str], *, timeout: float = 3.0) -> tuple[int, str, str]:
    completed = subprocess.run(
        args,
        check=False,
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    return completed.returncode, completed.stdout, completed.stderr


def _check_wayland_hyprland() -> dict[str, Any]:
    wayland_display = os.environ.get("WAYLAND_DISPLAY", "").strip()
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR", "").strip()
    sig = os.environ.get("HYPRLAND_INSTANCE_SIGNATURE", "").strip()

    if not wayland_display:
        return {
            "status": "warn",
            "detail": (
                "WAYLAND_DISPLAY is not set; run from a Hyprland session or import "
                "WAYLAND_DISPLAY and HYPRLAND_INSTANCE_SIGNATURE into systemd --user"
            ),
            "wayland_display_set": False,
            "hyprland_signature_set": bool(sig),
            "verified_hyprland_version": VERIFIED_HYPRLAND_VERSION,
        }

    socket_ok = wayland_display.startswith("/") or bool(
        runtime_dir and (Path(runtime_dir) / wayland_display).exists()
    )
    if wayland_display.startswith("/"):
        socket_ok = Path(wayland_display).exists()

    version: str | None = None
    hyprctl = shutil.which("hyprctl")
    if hyprctl and sig:
        try:
            rc, stdout, _ = _run_short([hyprctl, "version", "-j"])
            if rc == 0 and stdout.strip():
                data = json.loads(stdout)
                version = str(data.get("version") or data.get("tag") or "detected")
        except OSError, subprocess.SubprocessError, json.JSONDecodeError:
            version = None

    hyprland_verified = version == VERIFIED_HYPRLAND_VERSION if version is not None else None
    ok = socket_ok and (not hyprctl or not sig or version is not None)
    detail: str | None = None
    if not socket_ok:
        detail = f"Wayland socket for WAYLAND_DISPLAY={wayland_display!r} not found"
    elif version is not None and not hyprland_verified:
        detail = (
            f"Hyprland {version} differs from verified profile {VERIFIED_HYPRLAND_VERSION}; "
            "confirm protocol support in docs/compatibility.md"
        )
    result: dict[str, Any] = {
        "status": "pass" if ok else "warn",
        "wayland_display_set": True,
        "wayland_socket_present": socket_ok,
        "hyprland_signature_set": bool(sig),
        "hyprland_version": version,
        "verified_hyprland_version": VERIFIED_HYPRLAND_VERSION,
        "hyprland_verified": hyprland_verified,
    }
    if detail is not None:
        result["detail"] = detail
    return result


def _check_probe_and_overlay(
    *,
    probe_bin: Path | None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    resolved_probe = _find_binary("skynet-probe", explicit=probe_bin, env_var="SKYNET_PROBE_BIN")
    resolved_overlay = _find_binary("skynet-overlay", env_var="SKYNET_OVERLAY_BIN")

    if resolved_probe is None:
        return (
            {
                "status": "warn",
                "detail": "skynet-probe binary not found",
                "probe_found": False,
            },
            {
                "status": "warn",
                "overlay_binary_found": resolved_overlay is not None,
                "layer_shell_available": False,
                "capture_available": False,
            },
        )

    wayland_set = bool(os.environ.get("WAYLAND_DISPLAY", "").strip())
    if not wayland_set:
        return (
            {
                "status": "warn",
                "detail": "WAYLAND_DISPLAY is unset; skipped live Wayland probe",
                "probe_found": True,
            },
            {
                "status": "warn",
                "overlay_binary_found": resolved_overlay is not None,
                "layer_shell_available": False,
                "capture_available": False,
            },
        )

    try:
        rc, stdout, stderr = _run_short([str(resolved_probe)])
    except (OSError, subprocess.SubprocessError) as exc:
        return (
            {
                "status": "fail",
                "detail": f"skynet-probe execution failed: {exc}",
                "probe_found": True,
            },
            {"status": "fail", "overlay_binary_found": resolved_overlay is not None},
        )

    parsed: dict[str, Any] = {}
    if stdout.strip():
        try:
            loaded = json.loads(stdout)
            if isinstance(loaded, dict):
                parsed = loaded
        except json.JSONDecodeError:
            parsed = {}

    capabilities = parsed.get("capabilities")
    caps_map = capabilities if isinstance(capabilities, dict) else {}
    globals_raw = parsed.get("globals")
    global_names: set[str] = set()
    if isinstance(globals_raw, dict):
        global_names = {str(k) for k in globals_raw}
    elif isinstance(globals_raw, list):
        global_names = {
            str(item.get("interface"))
            for item in globals_raw
            if isinstance(item, dict) and item.get("interface")
        }
    missing_native = parsed.get("missing_native_input")
    missing_list = (
        [str(item) for item in missing_native] if isinstance(missing_native, list) else []
    )

    if rc == 0 and not missing_list:
        probe_status = "pass"
        detail = "native Wayland protocols and input available"
    elif rc in {2, 3} or missing_list:
        probe_status = "fail"
        detail = (
            f"missing native input protocols: {', '.join(missing_list)}"
            if missing_list
            else (stderr.strip() or f"skynet-probe exited {rc}")
        )
    else:
        probe_status = "fail"
        detail = stderr.strip() or f"skynet-probe exited {rc}"

    capture_ok = bool(
        caps_map.get("screencopy")
        or caps_map.get("toplevel_export")
        or caps_map.get("hyprland_toplevel_export")
        or "zwlr_screencopy_manager_v1" in global_names
        or "hyprland_toplevel_export_manager_v1" in global_names
    )
    if caps_map.get("layer_shell") is False:
        layer_shell_ok = False
    else:
        layer_shell_ok = bool(caps_map.get("layer_shell") or "zwlr_layer_shell_v1" in global_names)
        if not layer_shell_ok:
            hyprctl = shutil.which("hyprctl")
            if hyprctl and os.environ.get("HYPRLAND_INSTANCE_SIGNATURE", "").strip():
                try:
                    l_rc, l_out, _ = _run_short([hyprctl, "layers", "-j"])
                    if l_rc == 0 and l_out.strip():
                        layer_shell_ok = isinstance(json.loads(l_out), dict)
                except OSError, subprocess.SubprocessError, json.JSONDecodeError:
                    layer_shell_ok = False

    protocols_check = {
        "status": probe_status,
        "detail": detail,
        "probe_exit_code": rc,
        "capabilities": caps_map,
        "missing_native_input": missing_list,
    }
    capture_overlay_status: str
    if not capture_ok or not layer_shell_ok:
        capture_overlay_status = "fail"
    elif resolved_overlay is None:
        capture_overlay_status = "warn"
    else:
        capture_overlay_status = "pass"
    capture_overlay_check = {
        "status": capture_overlay_status,
        "capture_available": capture_ok,
        "layer_shell_available": layer_shell_ok,
        "overlay_binary_found": resolved_overlay is not None,
    }
    return protocols_check, capture_overlay_check


def _resolve_models_lock_path() -> tuple[Path | None, bool]:
    explicit = os.environ.get("SKYNET_MODELS_LOCK", "").strip()
    if explicit:
        return Path(explicit), True
    try:
        return resolve_models_lock(), True
    except FileNotFoundError:
        return None, False


def _validate_models_lock(lock_path: Path) -> tuple[str | None, str | None]:
    if not lock_path.exists():
        return None, f"missing models lockfile: {lock_path}"
    try:
        default_id = default_model_id(lock_path)
        load_model_manifest(lock_path, default_id)
        raw = yaml.safe_load(lock_path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            models = raw.get("models")
            if isinstance(models, dict):
                for model_id in models:
                    load_model_manifest(lock_path, str(model_id))
    except (OSError, yaml.YAMLError, ModelManifestError) as exc:
        return None, f"invalid models lock {lock_path}: {exc}"
    return default_id, None


def _check_runtime_socket_file(sock_path: Path, label: str) -> str | None:
    if not (sock_path.exists() or sock_path.is_symlink()):
        return None
    try:
        st = sock_path.lstat()
    except OSError as exc:
        return f"cannot stat {label} ({sock_path}): {exc}"
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISSOCK(st.st_mode):
        return f"{label} must be a non-symlink Unix socket: {sock_path}"
    if st.st_uid != os.getuid():
        return f"{label} owned by uid {st.st_uid}, expected {os.getuid()}: {sock_path}"
    if (stat.S_IMODE(st.st_mode) & 0o077) != 0:
        return f"{label} has overly permissive mode {oct(stat.S_IMODE(st.st_mode))}: {sock_path}"
    return None


def _check_model() -> dict[str, Any]:
    endpoint = os.environ.get("SKYNET_MODEL_ENDPOINT", "").strip()
    model_path = os.environ.get("SKYNET_MODEL_PATH", "").strip()
    issues: list[str] = []

    lock_path, lock_expected = _resolve_models_lock_path()
    default_id: str | None = None
    if lock_expected and lock_path is not None:
        default_id, lock_issue = _validate_models_lock(lock_path)
        if lock_issue is not None:
            issues.append(lock_issue)

    llama_sock_path: Path | None = None
    llama_sock_override = os.environ.get("SKYNET_LLAMA_SOCKET", "").strip()
    if llama_sock_override:
        llama_sock_path = Path(llama_sock_override).expanduser()
        sock_issue = _check_runtime_socket_file(llama_sock_path, "SKYNET_LLAMA_SOCKET")
        if sock_issue is not None:
            issues.append(sock_issue)
    else:
        runtime_dir = os.environ.get("XDG_RUNTIME_DIR", "").strip()
        if runtime_dir:
            llama_sock_path = Path(runtime_dir) / "skynet" / "llama.sock"
            sock_issue = _check_runtime_socket_file(llama_sock_path, "llama.sock")
            if sock_issue is not None:
                issues.append(sock_issue)

    if not endpoint and not model_path:
        socket_present = bool(
            not issues and llama_sock_path is not None and llama_sock_path.is_socket()
        )
        return {
            "status": "fail" if issues else "pass",
            "mode": "invalid" if issues else "structured_only",
            "default_model": default_id,
            "models_lock": str(lock_path) if lock_path is not None else None,
            "socket_present": socket_present,
            "detail": (
                "; ".join(issues)
                if issues
                else (
                    "No client VLM override set; local llama.sock is present "
                    "(run skynet doctor --services or --verify-model for live validation)."
                    if socket_present
                    else "Structured tasks are available without a VLM."
                )
            ),
            "availability": (
                "invalid"
                if issues
                else ("local_socket_present" if socket_present else "structured_only")
            ),
        }

    if model_path and not Path(model_path).exists():
        issues.append(f"missing SKYNET_MODEL_PATH: {model_path}")
    if endpoint:
        try:
            parsed = urlsplit(endpoint)
            host = (parsed.hostname or "").lower()
            _ = parsed.port
        except ValueError:
            issues.append("invalid local model endpoint address")
        else:
            if parsed.username is not None or parsed.password is not None:
                issues.append("model endpoint must not embed credentials")
            elif parsed.scheme in {"http", "https"}:
                if host not in _LOOPBACK_HOSTS:
                    issues.append(f"model endpoint host {host!r} is not loopback")
            elif parsed.scheme == "unix":
                if not parsed.path:
                    issues.append("unix model endpoint requires a socket path")
                else:
                    sock_issue = _check_runtime_socket_file(
                        Path(parsed.path), "model endpoint socket"
                    )
                    if sock_issue is not None:
                        issues.append(sock_issue)
            else:
                issues.append(f"unsupported model endpoint scheme {parsed.scheme!r}")

    return {
        "status": "fail" if issues else "pass",
        "mode": "invalid" if issues else "local_vlm",
        "default_model": default_id,
        "models_lock": str(lock_path) if lock_path is not None else None,
        "availability": "invalid" if issues else "configured",
        "detail": (
            "; ".join(issues) + ". Check local model settings with skynet doctor --services."
            if issues
            else "Local model configured. Run skynet doctor --verify-model for live validation."
        ),
    }


def check_voice() -> dict[str, Any]:
    """Inspect optional voice prerequisites without opening audio or loading weights."""
    from skynet_agent.voice.asr import (  # noqa: PLC0415
        VoiceModelError,
        load_voice_model_spec,
        resolve_voice_model_dir,
    )

    missing: list[str] = []
    model_id = None
    capture = next((name for name in ("pw-record", "parec") if shutil.which(name)), None)
    if capture is None:
        missing.append("Install PipeWire's pw-record or PulseAudio's parec.")
    if importlib.util.find_spec("faster_whisper") is None:
        missing.append("Install SkyNet's Python voice dependencies.")
    try:
        spec = load_voice_model_spec()
        model_id = spec.model_id
        directory = resolve_voice_model_dir(spec)
        for name, artifact in spec.files.items():
            entry = (directory / name).lstat()
            if not stat.S_ISREG(entry.st_mode) or entry.st_size != artifact.size:
                raise OSError("voice artifact is incomplete")
    except VoiceModelError as exc:
        missing.append(f"Check the pinned voice model configuration ({exc}).")
    except OSError:
        missing.append("Run ./scripts/fetch-voice-model --yes from the SkyNet checkout.")
    return {
        "status": "warn" if missing else "pass",
        "required": False,
        "availability": "setup_required" if missing else "ready_to_initialize",
        "capture_adapter": capture,
        "model": model_id,
        "detail": (
            " ".join(missing)
            if missing
            else "Voice is off. The first recording verifies and initializes the local model."
        ),
    }


def _check_gpu() -> dict[str, Any]:
    """Inspect optional CUDA GPU and driver visibility without loading model weights."""
    nvidia_smi = shutil.which("nvidia-smi")
    if nvidia_smi is None:
        return {
            "status": "warn",
            "required": False,
            "available": False,
            "detail": (
                "nvidia-smi not found; install nvidia-utils for local GPU VLM inference. "
                "Structured tasks work without a GPU."
            ),
        }
    try:
        rc, stdout, stderr = _run_short(
            [
                nvidia_smi,
                "--query-gpu=name,driver_version,memory.total,memory.free",
                "--format=csv,noheader,nounits",
            ]
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return {
            "status": "warn",
            "required": False,
            "available": False,
            "detail": f"nvidia-smi failed ({exc}); check NVIDIA driver installation.",
        }
    if rc != 0:
        err = (stderr or stdout).strip() or f"exit {rc}"
        return {
            "status": "warn",
            "required": False,
            "available": False,
            "detail": f"NVIDIA driver error ({err}); verify kernel module and driver version.",
        }
    for raw in stdout.splitlines():
        parts = [item.strip() for item in raw.split(",")]
        if len(parts) != 4 or not parts[0]:
            continue
        try:
            total_mb = int(parts[2])
            free_mb = int(parts[3])
        except ValueError:
            continue
        if total_mb <= 0 or free_mb < 0 or free_mb > total_mb:
            continue
        if total_mb < MIN_RECOMMENDED_VRAM_MIB:
            return {
                "status": "warn",
                "required": False,
                "available": True,
                "name": parts[0],
                "driver_version": parts[1],
                "total_mb": total_mb,
                "free_mb": free_mb,
                "detail": (
                    f"{parts[0]} has {total_mb} MiB VRAM "
                    f"(below recommended {MIN_RECOMMENDED_VRAM_MIB} MiB for the default 4B VLM)."
                ),
            }
        return {
            "status": "pass",
            "required": False,
            "available": True,
            "name": parts[0],
            "driver_version": parts[1],
            "total_mb": total_mb,
            "free_mb": free_mb,
            "detail": f"{parts[0]}, driver {parts[1]}, {free_mb}/{total_mb} MiB free",
        }
    return {
        "status": "warn",
        "required": False,
        "available": False,
        "detail": "nvidia-smi returned no usable GPU row; check driver compatibility.",
    }


def _check_runtime_dependencies() -> dict[str, Any]:
    """Report missing required and optional host tools without importing them."""
    missing_required = [name for name in _REQUIRED_CLI_TOOLS if shutil.which(name) is None]
    optional = {
        "wpctl": shutil.which("wpctl") is not None,
        "audio_capture": any(shutil.which(name) for name in ("pw-record", "parec")),
        "llama_server": (
            shutil.which("llama-server") is not None
            or (Path.home() / ".local/bin/llama-server").is_file()
        ),
    }
    return {
        "status": "warn" if missing_required else "pass",
        "missing_required": missing_required,
        "optional": optional,
        "detail": (
            f"Missing required host tools: {', '.join(missing_required)}."
            if missing_required
            else "Required host tools available."
        ),
    }


def _check_socket_permissions(agent_socket: Path | None) -> dict[str, Any]:
    runtime_raw = os.environ.get("XDG_RUNTIME_DIR", "").strip()
    if not runtime_raw and agent_socket is None:
        return {"status": "warn", "detail": "XDG_RUNTIME_DIR is not set", "entries": {}}

    runtime_skynet = (
        agent_socket.parent if agent_socket is not None else Path(runtime_raw) / "skynet"
    )
    entries: dict[str, dict[str, Any]] = {}
    uid = os.getuid()
    failed = False

    if not runtime_skynet.exists():
        return {
            "status": "warn",
            "detail": "runtime skynet directory does not exist yet",
            "dir_present": False,
            "entries": {},
        }

    if runtime_skynet.is_symlink():
        return {
            "status": "fail",
            "detail": "runtime directory must not be a symlink",
            "entries": {},
        }
    dir_stat = runtime_skynet.lstat()
    dir_mode = stat.S_IMODE(dir_stat.st_mode)
    dir_ok = stat.S_ISDIR(dir_stat.st_mode) and dir_stat.st_uid == uid and dir_mode == 0o700
    if not dir_ok:
        failed = True

    sock_paths = {
        "agent": agent_socket or (runtime_skynet / AGENT_SOCKET_FILE),
        "daemon": runtime_skynet / DAEMON_SOCKET_FILE,
        "control": runtime_skynet / CONTROL_SOCKET_FILE,
        "stop": Path(os.environ["SKYNET_STOP_SOCKET"])
        if os.environ.get("SKYNET_STOP_SOCKET", "").strip()
        else (runtime_skynet / STOP_SOCKET_FILE),
    }

    for name, path in sock_paths.items():
        if path.is_symlink():
            entries[name] = {"present": True, "ok": False, "reason": "symlink"}
            failed = True
            continue
        if not path.exists():
            entries[name] = {"present": False, "ok": True}
            continue
        info = path.lstat()
        mode = stat.S_IMODE(info.st_mode)
        ok = stat.S_ISSOCK(info.st_mode) and info.st_uid == uid and mode == 0o600
        entries[name] = {
            "present": True,
            "ok": ok,
            "mode": f"0o{mode:03o}",
            "same_uid": info.st_uid == uid,
            "path": str(path),
        }
        if not ok:
            failed = True

    return {
        "status": "fail" if failed else "pass",
        "dir_present": True,
        "dir_mode": f"0o{dir_mode:03o}",
        "dir_same_uid": dir_stat.st_uid == uid,
        "entries": entries,
    }


def _check_isolation() -> dict[str, Any]:
    no_new_privs: str | None = None
    seccomp: str | None = None
    try:
        for line in Path("/proc/self/status").read_text(encoding="utf-8").splitlines():
            if line.startswith("NoNewPrivs:"):
                no_new_privs = line.split(":", 1)[1].strip()
            elif line.startswith("Seccomp:"):
                seccomp = line.split(":", 1)[1].strip()
    except OSError:
        pass

    proxy_violations: list[str] = []
    for key in _PROXY_ENV_KEYS:
        val = os.environ.get(key, "").strip()
        if not val:
            continue
        parsed = urlsplit(val if "://" in val else f"http://{val}")
        host = (parsed.hostname or "").lower()
        if host not in _LOOPBACK_HOSTS:
            proxy_violations.append(key)

    unit_load_state: str | None = None
    unit_ip_deny: str | None = None
    unit_private_network: str | None = None
    unit_protect_system: str | None = None
    systemctl = shutil.which("systemctl")
    if systemctl:
        try:
            rc, stdout, _ = _run_short(
                [
                    systemctl,
                    "--user",
                    "show",
                    "skynet-agent-local.service",
                    "-p",
                    "LoadState",
                    "-p",
                    "IPAddressDeny",
                    "-p",
                    "PrivateNetwork",
                    "-p",
                    "ProtectSystem",
                ],
                timeout=2.0,
            )
            if rc == 0:
                for line in stdout.splitlines():
                    if line.startswith("LoadState="):
                        unit_load_state = line.split("=", 1)[1].strip() or None
                    elif line.startswith("IPAddressDeny="):
                        unit_ip_deny = line.split("=", 1)[1].strip() or None
                    elif line.startswith("PrivateNetwork="):
                        unit_private_network = line.split("=", 1)[1].strip() or None
                    elif line.startswith("ProtectSystem="):
                        unit_protect_system = line.split("=", 1)[1].strip() or None
        except OSError, subprocess.SubprocessError:
            pass

    issues: list[str] = []
    if proxy_violations:
        issues.append(f"non-loopback proxy env: {', '.join(proxy_violations)}")
    if unit_load_state == "loaded" and unit_private_network != "yes":
        issues.append(
            f"skynet-agent-local.service PrivateNetwork={unit_private_network!r} (expected 'yes')"
        )

    return {
        "status": "fail" if issues else "pass",
        "no_new_privs": no_new_privs,
        "seccomp": seccomp,
        "non_loopback_proxy_env": proxy_violations,
        "systemd_load_state": unit_load_state,
        "systemd_ip_address_deny": unit_ip_deny,
        "systemd_private_network": unit_private_network,
        "systemd_protect_system": unit_protect_system,
        "issues": issues,
    }


def _redact_string(text: str, replacements: list[tuple[str, str]]) -> str:
    out = text
    for needle, tag in replacements:
        if needle:
            out = out.replace(needle, tag)
    for pattern, repl in _SECRET_PATTERNS:
        out = pattern.sub(repl, out)
    return out


def _redact_value(value: Any, replacements: list[tuple[str, str]]) -> Any:
    if isinstance(value, str):
        return _redact_string(value, replacements)
    if isinstance(value, list):
        return [_redact_value(item, replacements) for item in value]
    if isinstance(value, dict):
        return {k: _redact_value(v, replacements) for k, v in value.items()}
    return value


def _build_redaction_replacements() -> list[tuple[str, str]]:
    pairs: list[tuple[str, str]] = []
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR", "").strip()
    home_dir = os.environ.get("HOME", "").strip() or str(Path.home())
    repo_root = str(Path(__file__).resolve().parents[2])
    for key in ("XDG_STATE_HOME", "XDG_CONFIG_HOME", "STATE_DIRECTORY"):
        for directory in os.environ.get(key, "").split(":"):
            if directory.rstrip("/"):
                pairs.append((directory.rstrip("/"), "<state>" if "STATE" in key else "<config>"))
    if runtime_dir:
        pairs.append((runtime_dir.rstrip("/"), "<runtime>"))
    if repo_root:
        pairs.append((repo_root.rstrip("/"), "<workspace>"))
    if home_dir:
        pairs.append((home_dir.rstrip("/"), "<home>"))
    try:
        username = getpass.getuser()
    except Exception:
        username = os.environ.get("USER", "").strip()
    if username and len(username) >= 3:
        pairs.append((f"/{username}/", "/<user>/"))
        pairs.append((f"/{username}", "/<user>"))
    hostname = socket.gethostname().strip()
    if hostname and len(hostname) >= 3:
        pairs.append((hostname, "<host>"))
    pairs.sort(key=lambda item: len(item[0]), reverse=True)
    return pairs


_LOCAL_SOCKETS = {
    "skynetd.service": (DAEMON_SOCKET_FILE, CONTROL_SOCKET_FILE),
    "skynet-agent-local.service": (AGENT_SOCKET_FILE,),
    "llama-server.service": ("llama.sock",),
}
_BROKER = "skynet-cloud-broker.service"
_UNIT_PROPERTIES = (
    "LoadState,ActiveState,SubState,MainPID,FragmentPath,DropInPaths,NeedDaemonReload,"
    "UnitFileState,InvocationID,NRestarts,PrivateNetwork,NoNewPrivileges,ProtectSystem,"
    "ProtectHome,RestrictAddressFamilies,IPAddressDeny,IPAddressAllow,NetworkNamespacePath,"
    "StateDirectory,RuntimeDirectory"
)


def _unit_snapshot(unit: str) -> dict[str, str]:
    rc, raw, _ = _run_short(
        ["systemctl", "--user", "show", "--all", unit, f"--property={_UNIT_PROPERTIES}"]
    )
    if rc:
        raise ValueError("cannot inspect service")
    allowed = _UNIT_PROPERTIES.split(",")
    return {
        key: value
        for line in raw.splitlines()
        for key, sep, value in [line.partition("=")]
        if sep and key in allowed
    }


def _installed_fragment(unit: str, fields: dict[str, str]) -> bool:
    config = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    fragment = Path(fields.get("FragmentPath", ""))
    return (
        fields.get("LoadState") == "loaded"
        and fields.get("NeedDaemonReload") == "no"
        and fields.get("DropInPaths") == ""
        and fragment in (Path("/usr/lib/systemd/user") / unit, config / "systemd/user" / unit)
        and fragment.is_file()
        and fragment.resolve() == fragment
        and fragment.stat().st_uid in {0, os.getuid()}
        and not fragment.stat().st_mode & 0o022
    )


def _installed_agent_issues(response: dict[str, Any], *, state: Path, journal: Path) -> list[str]:
    result = response.get("result")
    if response.get("ok") is not True or not isinstance(result, dict):
        return ["agent status reply was invalid"]

    issues = []
    if result.get("stopped") is True:
        issues.append("emergency stop active; review the stop state before resuming")
    if result.get("in_doubt") is True:
        issues.append("agent has an unresolved action; review recovery status")
    if result.get("running") is not True:
        issues.append("agent service is not running")
    elif result.get("healthy") is not True and not issues:
        if result.get("state") == "paused":
            issues.append("agent runtime is paused")
        else:
            issues.append("agent runtime is unhealthy")
    if result.get("journal_dir") != str(journal) or result.get("state_dir") != str(state):
        issues.append("agent state or journal path disagrees with the CLI")
    return issues


def _check_installation(*, strict: bool) -> dict[str, Any]:
    """Report installed fragments without dumping service arguments or environment."""
    state = resolve_audit_path().parent
    journal = resolve_journal_dir()
    issues: list[str] = []
    units: dict[str, dict[str, str]] = {}
    binaries = [
        Path("/usr/bin") / name
        for name in ("skynetd", "skynet", "skynet-probe", "skynet-overlay", "skynet-model-check")
    ]
    binaries.append(Path.home() / ".local/bin/llama-server")
    broker_binary = Path("/usr/bin/skynet-cloud-broker")
    broker_binary_present = broker_binary.is_file() and os.access(broker_binary, os.X_OK)
    missing = [path.name for path in binaries if not path.is_file() or not os.access(path, os.X_OK)]
    if missing:
        issues.append("missing installed executables")
    for unit in (*_LOCAL_SOCKETS, _BROKER):
        try:
            fields = _unit_snapshot(unit)
            units[unit] = fields
            if unit == _BROKER:
                broker_unit_absent = fields.get("LoadState") == "not-found" and fields.get(
                    "ActiveState", "inactive"
                ) in {"", "inactive"}
                if broker_unit_absent and not broker_binary_present:
                    continue
                if not broker_binary_present:
                    missing.append(broker_binary.name)
                    if "missing installed executables" not in issues:
                        issues.append("missing installed executables")
            if not _installed_fragment(unit, fields):
                issues.append(f"{unit} missing, stale or overridden fragment")
            if any(
                fields.get(key) != value
                for key, value in (
                    ("NoNewPrivileges", "yes"),
                    ("ProtectSystem", "strict"),
                    ("ProtectHome", "read-only"),
                )
            ):
                issues.append(f"{unit} sandbox exposure")
            if unit == _BROKER:
                if (
                    fields.get("UnitFileState") != "static"
                    or fields.get("NetworkNamespacePath") != "/run/netns/skynet-cloud"
                    or fields.get("ActiveState") != "inactive"
                ):
                    issues.append("local mode requires the isolated opt-in broker to be inactive")
                continue
            pid = int(fields.get("MainPID", "0"))
            if (
                pid <= 0
                or fields.get("ActiveState") != "active"
                or fields.get("SubState") != "running"
                or fields.get("PrivateNetwork") != "yes"
                or not fields.get("InvocationID")
            ):
                issues.append(f"{unit} requires a running private service")
                continue
            if strict:
                for name in _LOCAL_SOCKETS[unit]:
                    with socket.socket(socket.AF_UNIX) as client:
                        client.settimeout(1)
                        client.connect(str(Path(os.environ["XDG_RUNTIME_DIR"]) / "skynet" / name))
                        if verify_same_uid(client).pid != pid:
                            issues.append(f"{name} does not belong to {unit}")
        except OSError, KeyError, ValueError, ProtocolError, subprocess.SubprocessError:
            issues.append(f"{unit} could not be verified")
    if strict:
        try:
            path = Path(os.environ["XDG_RUNTIME_DIR"]) / "skynet" / AGENT_SOCKET_FILE
            response = send_agent_request(path, "agent.status", timeout=2)
            issues.extend(_installed_agent_issues(response, state=state, journal=journal))
        except OSError, EOFError, KeyError, ValueError, RuntimeError, ProtocolError:
            issues.append("agent status request failed")
        for path in (state, journal):
            try:
                info = path.lstat()
                if (
                    not stat.S_ISDIR(info.st_mode)
                    or info.st_uid != os.getuid()
                    or stat.S_IMODE(info.st_mode) != 0o700
                ):
                    issues.append(f"unsafe {path.name} directory")
            except OSError:
                issues.append(f"missing {path.name} directory")
    report: dict[str, Any] = {
        "status": ("fail" if strict else "warn") if issues else "pass",
        "units": units,
        "missing_binaries": missing,
        "state_dir": str(state),
        "journal_dir": str(journal),
        "issues": issues,
    }
    if issues:
        report["detail"] = "; ".join(issues)
    return report


def _unit_network(unit: str, proc: Path = Path("/proc")) -> str:
    """Inspect the running unit, including its actual network namespace."""
    cmd = [
        "systemctl",
        "--user",
        "show",
        unit,
        "--property=ActiveState,MainPID,PrivateNetwork",
    ]
    rc, snapshot, _ = _run_short(cmd)
    fields = dict(line.split("=", 1) for line in snapshot.splitlines() if "=" in line)
    pid = int(fields.get("MainPID", "0"))
    if rc or pid <= 0 or fields.get("ActiveState") != "active":
        raise ValueError("unit is not active")
    if fields.get("PrivateNetwork") != "yes":
        raise ValueError("PrivateNetwork is disabled")
    root = proc / str(pid)
    namespace = os.readlink(root / "ns/net")
    devices = (root / "net/dev").read_text(encoding="ascii").splitlines()[2:]
    if {line.split(":", 1)[0].strip() for line in devices} != {"lo"}:
        raise ValueError("expected only loopback")
    rc, after, _ = _run_short(cmd)
    if rc or snapshot != after or os.readlink(root / "ns/net") != namespace:
        raise ValueError("service changed during inspection")
    return namespace


def _model_peer_snapshot(path: Path) -> tuple[int, bytes]:
    if not path.is_socket() or _check_runtime_socket_file(path, "llama.sock"):
        raise ValueError("missing or insecure socket")
    with socket.socket(socket.AF_UNIX) as peer:
        peer.settimeout(1.0)
        peer.connect(str(path))
        pid = verify_same_uid(peer).pid
        if pid <= 0:
            raise ValueError("missing peer PID")
        return pid, Path(f"/proc/{pid}/cmdline").read_bytes()


def _check_model_identity() -> dict[str, Any]:
    """Check the server's declared files, without claiming in-memory attestation."""
    try:
        lock = resolve_models_lock()
        name = os.environ.get("SKYNET_MODEL_ID", "").strip() or default_model_id(lock)
        manifest = load_model_manifest(lock, name)
        path = default_socket_path()
        before = _model_peer_snapshot(path)
        argv = os.fsdecode(before[1]).rstrip("\0").split("\0")
        if Path(argv[0]).name != "llama-server":
            raise ValueError("unexpected model executable")
        directory = default_models_dir()
        for flag, filename in (("-m", manifest.weights_file), ("--mmproj", manifest.mmproj_file)):
            if argv.count(flag) != 1 or argv.index(flag) + 1 >= len(argv):
                raise ValueError("missing or duplicate argument")
            if argv[argv.index(flag) + 1] != str(directory / filename):
                raise ValueError("model argument mismatch")
        if any(
            arg == "--model" or arg.startswith(("--model=", "--mmproj=", "-m=")) for arg in argv
        ):
            raise ValueError("ambiguous model arguments")
        verify_model_files(manifest, directory)
        if before != _model_peer_snapshot(path):
            raise ValueError("server changed during verification")
    except OSError, RuntimeError, ValueError, ProtocolError:
        return {"status": "fail", "detail": "Cannot verify local model peer and pinned artifacts"}
    return {
        "status": "pass",
        "detail": "Peer arguments and on-disk hashes match the manifest",
        "weights_sha256": manifest.weights_sha256,
        "projector_sha256": manifest.mmproj_sha256,
        "in_memory_verified": False,
    }


def _check_services() -> dict[str, Any]:
    """Strict installed-service check. Missing evidence fails closed."""
    seen = {os.readlink("/proc/self/ns/net")}
    issues = []
    for unit in _LOCAL_SOCKETS:
        try:
            namespace = _unit_network(unit)
            if namespace in seen:
                issues.append(f"{unit} shares a network namespace")
            seen.add(namespace)
        except OSError, ValueError, subprocess.SubprocessError:
            issues.append(f"{unit} requires a running, inspectable loopback-only PrivateNetwork")
    journal_dir = None
    try:
        rc, raw, _ = _run_short(["/usr/bin/skynetd", "status"])
        status = json.loads(raw)
        if (
            rc
            or not isinstance(status, dict)
            or status.get("ok") is not True
            or status.get("desktop_actionable") is not True
            or status.get("stopped") is not False
            or status.get("paused") is not None
        ):
            issues.append("daemon is paused or the graphical login is unavailable")
        else:
            journal_dir = status.get("journal_dir")
    except OSError, ValueError, subprocess.SubprocessError:
        issues.append("daemon control check failed")
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    for name in (AGENT_SOCKET_FILE, DAEMON_SOCKET_FILE):
        try:
            if not runtime:
                raise ValueError("missing runtime directory")
            with socket.socket(socket.AF_UNIX) as client:
                client.settimeout(1)
                client.connect(str(Path(runtime) / "skynet" / name))
        except OSError, ValueError:
            issues.append(f"{name} is unreachable")
    try:
        if not runtime:
            raise ValueError("missing runtime directory")
        path = Path(runtime) / "skynet" / "llama.sock"
        if not path.is_socket() or _check_runtime_socket_file(path, "llama.sock"):
            raise ValueError("missing or insecure model socket")
        # A listening llama.cpp process may still be loading weights (HTTP 503).
        model = VLMClient(path, timeout=2.0, max_response_bytes=4096)
        asyncio.run(model.health())
    except ModelError, OSError, ValueError:
        issues.append("llama.sock did not report a healthy local model")
    return {"status": "fail" if issues else "pass", "issues": issues, "journal_dir": journal_dir}


def _check_hardening() -> dict[str, Any]:
    binary = _find_binary("skynetd")
    if binary is None:
        return {"status": "warn", "detail": "skynetd binary not found"}
    rc, raw, err = _run_short([str(binary), "attest-hardening", "--json"])
    if rc != 0:
        return {"status": "fail", "detail": err.strip() or f"exit {rc}"}
    try:
        payload = json.loads(raw)
    except ValueError:
        return {"status": "fail", "detail": "invalid hardening attestation JSON"}
    ok = (
        payload.get("ok") is True
        and payload.get("dumpable") == 0
        and payload.get("rlimit_core_soft") == 0
        and payload.get("rlimit_core_hard") == 0
    )
    return {
        "status": "pass" if ok else "fail",
        "dumpable": payload.get("dumpable"),
        "rlimit_core_soft": payload.get("rlimit_core_soft"),
        "rlimit_core_hard": payload.get("rlimit_core_hard"),
        "memlock_soft": payload.get("memlock_soft"),
        "memlock_hard": payload.get("memlock_hard"),
        "sensitive_mlock_ok": payload.get("sensitive_mlock_ok"),
    }


def run_doctor(
    *,
    agent_socket: Path | None = None,
    probe_bin: Path | None = None,
    redact: bool = False,
    services: bool = False,
    verify_model: bool = False,
) -> dict[str, Any]:
    """Run local Wayland, native input/capture, overlay, model, socket, and isolation checks."""

    protocols_check, capture_overlay_check = _check_probe_and_overlay(probe_bin=probe_bin)
    checks: dict[str, dict[str, Any]] = {
        "wayland_hyprland": _check_wayland_hyprland(),
        "protocols_and_input": protocols_check,
        "capture_and_overlay": capture_overlay_check,
        "model": _check_model(),
        "gpu": _check_gpu(),
        "voice": check_voice(),
        "runtime_dependencies": _check_runtime_dependencies(),
        "sockets": _check_socket_permissions(agent_socket),
        "isolation": _check_isolation(),
        "hardening": _check_hardening(),
        "installation": _check_installation(strict=services),
    }

    if verify_model:
        checks["model_identity"] = _check_model_identity()
    if services:
        try:
            live = checks["services"] = _check_services()
            installation = checks["installation"]
            if live["journal_dir"] != installation["journal_dir"]:
                live["issues"].append("daemon journal directory disagrees with resolved state")
            for unit, before in installation["units"].items():
                if before != _unit_snapshot(unit):
                    live["issues"].append(f"{unit} changed during checks")
            if live["issues"]:
                live["status"] = "fail"
        except OSError, ValueError, subprocess.SubprocessError:
            checks["services"] = {"status": "fail", "detail": "cannot inspect network namespaces"}
        for check in checks.values():
            if check.get("status") == "warn" and check.get("required", True):
                check["status"] = "fail"

    counts = {"pass": 0, "warn": 0, "fail": 0}
    for item in checks.values():
        status = str(item.get("status", "warn"))
        counts[status if status in counts else "warn"] += 1

    report: dict[str, Any] = {
        "ok": counts["fail"] == 0,
        "redacted": redact,
        "summary": counts,
        "checks": checks,
    }
    if redact:
        report = _redact_value(report, _build_redaction_replacements())
    return report
