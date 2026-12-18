"""Pinned llama.cpp runtime checks, GPU probing, and bounded command construction."""

from __future__ import annotations

import os
import re
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from skynet_agent.models.base import MAX_CONTEXT_TOKENS, ModelManifest, ModelRuntimeError

_NVIDIA_SMI_ARGS = [
    "nvidia-smi",
    "--query-gpu=name,memory.total,memory.free",
    "--format=csv,noheader,nounits",
]
_COMMIT_RE = re.compile(r"^[0-9a-f]{40}\Z")
_REPORTED_COMMIT_RE = re.compile(
    r"\bcommit[ :=\t]+([0-9a-f]{7,40})(?![0-9a-f])",
    re.IGNORECASE,
)
_MIN_COMMIT_PREFIX = 7

type Runner = Callable[[list[str]], subprocess.CompletedProcess[str]]


@dataclass(frozen=True)
class GpuInfo:
    """One CUDA-capable GPU reported by nvidia-smi."""

    name: str
    total_mb: int
    free_mb: int


def parse_network_interfaces(proc_net_dev: str) -> list[str]:
    """Return sorted interface names from `/proc/net/dev` contents."""

    names: list[str] = []
    for raw_line in proc_net_dev.splitlines()[2:]:
        if ":" not in raw_line:
            continue
        name = raw_line.split(":", 1)[0].strip()
        if name:
            names.append(name)
    return sorted(set(names))


def network_namespace_isolated(proc_net_dev: Path | None = None) -> bool:
    """Return True only when the caller sees loopback and no external interface."""

    path = proc_net_dev if proc_net_dev is not None else Path("/proc/net/dev")
    try:
        contents = path.read_text(encoding="utf-8")
    except OSError:
        return False
    return parse_network_interfaces(contents) == ["lo"]


def parse_nvidia_smi_output(output: str) -> GpuInfo:
    """Parse `nvidia-smi --query-gpu=... --format=csv,noheader,nounits` output."""

    for raw_line in output.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        parts = [part.strip() for part in line.split(",")]
        if len(parts) != 3 or not parts[0]:
            continue
        try:
            total_mb = int(parts[1])
            free_mb = int(parts[2])
        except ValueError:
            continue
        if total_mb <= 0 or free_mb < 0 or free_mb > total_mb:
            continue
        return GpuInfo(name=parts[0], total_mb=total_mb, free_mb=free_mb)
    raise ModelRuntimeError(
        "no usable CUDA GPU reported by nvidia-smi",
        code="gpu_unavailable",
    )


def _default_runner(args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        args,
        capture_output=True,
        text=True,
        timeout=5.0,
        check=False,
    )


def probe_gpu(runner: Runner | None = None) -> GpuInfo:
    """Probe the host for a CUDA GPU, failing clearly when none is available."""

    run = runner if runner is not None else _default_runner
    try:
        result = run(list(_NVIDIA_SMI_ARGS))
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ModelRuntimeError(
            f"GPU unavailable: cannot run nvidia-smi ({exc})",
            code="gpu_unavailable",
        ) from exc
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        suffix = f": {detail}" if detail else ""
        raise ModelRuntimeError(
            f"GPU unavailable: nvidia-smi exited {result.returncode}{suffix}",
            code="gpu_unavailable",
        )
    return parse_nvidia_smi_output(result.stdout)


def verify_runtime_version(binary: Path, pinned: str) -> str:
    """Require the installed llama-server binary to report the pinned commit."""

    if not binary.is_file():
        raise ModelRuntimeError(
            f"llama.cpp runtime is missing: {binary}",
            code="runtime_unavailable",
        )
    if not os.access(binary, os.X_OK):
        raise ModelRuntimeError(
            f"llama.cpp runtime is not executable: {binary}",
            code="runtime_unavailable",
        )
    commit = pinned.rsplit("@", 1)[-1]
    if _COMMIT_RE.fullmatch(commit) is None:
        raise ModelRuntimeError(
            "runtime_version must pin a 40-character lowercase commit SHA",
            code="runtime_invalid",
        )
    try:
        result = subprocess.run(
            [str(binary), "--version"],
            capture_output=True,
            text=True,
            timeout=10.0,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ModelRuntimeError(
            f"cannot run llama.cpp runtime version check: {exc}",
            code="runtime_unavailable",
        ) from exc
    output = f"{result.stdout or ''}\n{result.stderr or ''}".strip()
    if result.returncode != 0:
        raise ModelRuntimeError(
            f"llama.cpp runtime version check exited {result.returncode}",
            code="runtime_unavailable",
        )
    reported = [match.lower() for match in _REPORTED_COMMIT_RE.findall(output)]
    if not reported:
        raise ModelRuntimeError(
            f"llama.cpp runtime version mismatch: expected commit {commit}",
            code="runtime_version_mismatch",
        )
    if any(len(value) < _MIN_COMMIT_PREFIX or not commit.startswith(value) for value in reported):
        raise ModelRuntimeError(
            f"llama.cpp runtime version mismatch: expected commit {commit}",
            code="runtime_version_mismatch",
        )
    return output


def build_server_command(
    *,
    manifest: ModelManifest,
    weights: Path,
    mmproj: Path,
    llama_server: Path,
    socket_path: Path | None = None,
    context: int | None = None,
    dev_tcp: bool = False,
    port: int = 8081,
) -> list[str]:
    """Build a bounded llama-server invocation using a Unix socket by default."""

    effective_context = manifest.context if context is None else context
    if type(effective_context) is not int or not 1 <= effective_context <= MAX_CONTEXT_TOKENS:
        raise ModelRuntimeError(
            f"context {effective_context!r} exceeds bounded limit {MAX_CONTEXT_TOKENS}",
            code="context_invalid",
        )
    if not weights.is_file() or not mmproj.is_file():
        raise ModelRuntimeError(
            "model weights and mmproj must exist before starting llama-server",
            code="model_artifact_missing",
        )
    argv = [
        str(llama_server),
        "-m",
        str(weights),
        "--mmproj",
        str(mmproj),
        "-ngl",
        str(manifest.ngl),
        "-c",
        str(effective_context),
        "--image-max-tokens",
        str(manifest.image_max_tokens),
        "--image-min-tokens",
        "4",
        "-np",
        "1",
        "--no-webui",
        "--no-webui-mcp-proxy",
    ]
    if dev_tcp:
        argv.extend(["--host", "127.0.0.1", "--port", str(port)])
        return argv
    if socket_path is None:
        raise ModelRuntimeError(
            "a Unix socket path ending in .sock is required",
            code="socket_invalid",
        )
    if not str(socket_path).endswith(".sock"):
        raise ModelRuntimeError(
            f"model socket path must end in .sock: {socket_path}",
            code="socket_invalid",
        )
    argv.extend(["--host", str(socket_path)])
    return argv
