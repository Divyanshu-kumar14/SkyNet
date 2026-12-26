"""Host-side evidence for the disposable-session benchmark."""

from __future__ import annotations

import os
import socket
import struct
import subprocess
import threading
from pathlib import Path
from typing import Any

from skynet_agent.eval.inference import gpu_sample
from skynet_agent.models.base import default_model_id, load_model_manifest, sha256_file
from skynet_agent.models.runtime import verify_runtime_version


def command(*argv: str) -> str | None:
    try:
        return subprocess.check_output(
            argv, text=True, stderr=subprocess.DEVNULL, timeout=5
        ).strip()
    except OSError, subprocess.SubprocessError:
        return None


def model_evidence(lock: Path) -> dict[str, Any]:
    model = load_model_manifest(lock, default_model_id(lock))
    result: dict[str, Any] = {
        "model_id": model.model_id,
        "repo": model.repo,
        "revision": model.revision,
        "weights_sha256": model.weights_sha256,
        "projector_sha256": model.mmproj_sha256,
        "runtime_commit": model.runtime_version,
        "prompt_convention": model.prompt_convention,
        "image_max_tokens": model.image_max_tokens,
        "max_output_tokens": model.max_output_tokens,
        "verified": False,
        "status": "socket_not_configured",
    }
    path = os.environ.get("SKYNET_EVAL_MODEL_SOCKET")
    if not path:
        return result
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as peer:
            peer.settimeout(3)
            peer.connect(path)
            pid, uid, _ = struct.unpack(
                "3i", peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
            )
        proc = Path(f"/proc/{pid}")
        if uid != os.getuid() or proc.joinpath("exe").resolve(strict=True).name != "llama-server":
            raise ValueError("unexpected server identity")
        args = proc.joinpath("cmdline").read_bytes().decode().rstrip("\0").split("\0")
        settings = {}
        for flag in ("-ngl", "-c", "-np", "-b", "-ub", "--image-max-tokens", "--flash-attn"):
            if flag in args:
                value = args[args.index(flag) + 1 : args.index(flag) + 2]
                settings[flag] = value[0] if value and not value[0].startswith("-") else True
        verify_runtime_version(proc / "exe", model.runtime_version)
        for flag, expected in (("-m", model.weights_sha256), ("--mmproj", model.mmproj_sha256)):
            artifact = Path(args[args.index(flag) + 1])
            if not artifact.is_absolute():
                artifact = proc / "cwd" / artifact
            if sha256_file(artifact) != expected:
                raise ValueError("artifact hash mismatch")
        result.update(
            verified=True,
            status="peer_runtime_and_artifact_files_verified",
            settings=settings,
        )
    except OSError, ValueError, IndexError, RuntimeError:
        result["status"] = "peer_verification_failed"
    return result


class VramSampler:
    """Sample whole-device VRAM during the trial matrix, including compositor use."""

    def __init__(self) -> None:
        self.device: dict[str, Any] | None = None
        self.samples: list[int] = []
        self.errors = 0
        self.stop = threading.Event()
        self.thread: threading.Thread | None = None

    def __enter__(self) -> VramSampler:
        try:
            self.device = gpu_sample()
        except OSError, ValueError, subprocess.SubprocessError:
            return self
        self.samples.append(self.device["used_mib"])
        self.thread = threading.Thread(target=self.sample, args=(self.device["uuid"],), daemon=True)
        self.thread.start()
        return self

    def sample(self, uuid: str) -> None:
        while not self.stop.wait(1):
            try:
                reading = gpu_sample()
                if reading["uuid"] != uuid:
                    raise ValueError("GPU identity changed")
                self.samples.append(reading["used_mib"])
            except OSError, ValueError, subprocess.SubprocessError:
                self.errors += 1

    def __exit__(self, *_: object) -> None:
        self.stop.set()
        if self.thread is not None:
            self.thread.join()

    def evidence(self) -> dict[str, Any]:
        return {
            "scope": "whole_device",
            "interval_seconds": 1,
            "device": self.device,
            "samples": len(self.samples),
            "sample_errors": self.errors,
            "peak_mib": max(self.samples, default=None),
        }
