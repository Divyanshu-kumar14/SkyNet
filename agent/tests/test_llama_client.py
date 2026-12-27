"""Task 10 tests: pinned model supply chain, UDS llama.cpp client, and isolation."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import os
import random
import socket
import subprocess
import threading
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml
from PIL import Image

from skynet_agent.action import ActionProposal, Target
from skynet_agent.audit import AgentAudit
from skynet_agent.models.base import (
    MAX_CONTEXT_TOKENS,
    MAX_IMAGE_TOKENS,
    MAX_OUTPUT_TOKENS,
    ModelCancelledError,
    ModelError,
    ModelManifest,
    ModelManifestError,
    ModelRequestError,
    ModelResponseError,
    ModelTimeoutError,
    ModelUnavailableError,
    default_model_id,
    load_action_schema,
    load_model_manifest,
    verify_model_files,
)
from skynet_agent.models.gbnf import compact_json_schema_grammar, jedi_tool_call_grammar
from skynet_agent.models.llama import VLMClient, _await_cancellable
from skynet_agent.models.prompts import jedi_tool_descriptions
from skynet_agent.models.runtime import (
    ModelRuntimeError,
    build_server_command,
    network_namespace_isolated,
    parse_network_interfaces,
    parse_nvidia_smi_output,
    probe_gpu,
    verify_runtime_version,
)
from skynet_agent.service import AgentService, send_agent_request

ROOT = Path(__file__).resolve().parents[2]
MODELS_LOCK = ROOT / "config" / "models.lock"
VOICE_LOCK = ROOT / "config" / "voice.lock"
VALID_ACTION = json.loads((ROOT / "proto" / "fixtures" / "valid-action.json").read_text())
SCHEMA = load_action_schema()

REQUEST_CAPTURE: list[dict[str, Any]] = []
HandlerResult = tuple[int, Any]
AsyncHandler = Callable[[str, str, dict[str, str], bytes], Awaitable[HandlerResult]]
SyncHandler = Callable[[str, str, dict[str, str], bytes], HandlerResult]


def _http_response(status: int, payload: Any, content_type: str = "application/json") -> bytes:
    if isinstance(payload, (dict, list)):
        body = json.dumps(payload).encode("utf-8")
    elif isinstance(payload, bytes):
        body = payload
    else:
        body = str(payload).encode("utf-8")
    reasons = {
        200: "OK",
        400: "Bad Request",
        500: "Internal Server Error",
        503: "Service Unavailable",
    }
    reason = reasons.get(status, "Error")
    headers = [
        f"HTTP/1.1 {status} {reason}",
        f"Content-Type: {content_type}",
        f"Content-Length: {len(body)}",
        "Connection: close",
        "",
        "",
    ]
    return "\r\n".join(headers).encode("utf-8") + body


def _read_http_request(sock: socket.socket) -> tuple[str, str, dict[str, str], bytes]:
    data = bytearray()
    while b"\r\n\r\n" not in data:
        chunk = sock.recv(65536)
        if not chunk:
            raise ConnectionError("connection closed before headers")
        data.extend(chunk)
        if len(data) > 2 * 1024 * 1024:
            raise ValueError("header too large")
    to_bytes = bytes(data)
    head, rest = to_bytes.split(b"\r\n\r\n", 1)
    lines = head.decode("latin-1").split("\r\n")
    method, path, _version = lines[0].split(" ", 2)
    headers: dict[str, str] = {}
    for line in lines[1:]:
        if ":" in line:
            key, value = line.split(":", 1)
            headers[key.strip().lower()] = value.strip()
    length = int(headers.get("content-length", "0"))
    body = bytearray(rest)
    while len(body) < length:
        chunk = sock.recv(min(65536, length - len(body)))
        if not chunk:
            break
        body.extend(chunk)
    return method, path, headers, bytes(body[:length])


class AsyncUnixHTTPServer:
    """Minimal HTTP/1.1 server on an AF_UNIX socket for real client tests."""

    def __init__(self, handler: AsyncHandler) -> None:
        self.handler = handler
        self.requests: list[dict[str, Any]] = []
        self.path = Path("/tmp/unused.sock")
        self._server: asyncio.AbstractServer | None = None

    async def __aenter__(self) -> AsyncUnixHTTPServer:
        directory = Path(os.environ.get("TMPDIR", "/tmp"))
        self.path = directory / f"skynet-llama-test-{os.getpid()}-{id(self)}.sock"
        self.path.unlink(missing_ok=True)
        self._server = await asyncio.start_unix_server(self._handle, path=str(self.path))
        os.chmod(self.path, 0o600)
        return self

    async def __aexit__(self, *_exc: object) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
        self.path.unlink(missing_ok=True)

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            request_line = await reader.readline()
            if not request_line:
                return
            method, path, _version = request_line.decode("latin-1").strip().split(" ", 2)
            headers: dict[str, str] = {}
            while True:
                line = await reader.readline()
                if line in (b"\n", b"\r\n", b""):
                    break
                key, _, value = line.decode("latin-1").partition(":")
                headers[key.strip().lower()] = value.strip()
            length = int(headers.get("content-length", "0"))
            body = await reader.readexactly(length) if length else b""
            self.requests.append({"method": method, "path": path, "headers": headers, "body": body})
            status, payload = await self.handler(method, path, headers, body)
            writer.write(_http_response(status, payload))
            await writer.drain()
        except ConnectionError, asyncio.IncompleteReadError, ValueError:
            pass
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except ConnectionError:
                pass


class SyncUnixHTTPServer:
    """Threaded HTTP/1.1 server on AF_UNIX for synchronous service integration tests."""

    def __init__(self, handler: SyncHandler) -> None:
        self.handler = handler
        self.requests: list[dict[str, Any]] = []
        self._sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.path = Path("/tmp/unused.sock")

    def __enter__(self) -> SyncUnixHTTPServer:
        directory = Path(os.environ.get("TMPDIR", "/tmp"))
        self.path = directory / f"skynet-llama-sync-{os.getpid()}-{id(self)}.sock"
        self.path.unlink(missing_ok=True)
        self._sock.bind(str(self.path))
        os.chmod(self.path, 0o600)
        self._sock.listen(8)
        self._sock.settimeout(0.1)
        self._thread = threading.Thread(target=self._accept_loop, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self._stop.set()
        self._sock.close()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
        self.path.unlink(missing_ok=True)

    def _accept_loop(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            with conn:
                try:
                    method, path, headers, body = _read_http_request(conn)
                    self.requests.append(
                        {"method": method, "path": path, "headers": headers, "body": body}
                    )
                    status, payload = self.handler(method, path, headers, body)
                    conn.sendall(_http_response(status, payload))
                except ConnectionError, ValueError, OSError:
                    pass


def valid_manifest_kwargs() -> dict[str, Any]:
    return {
        "repo": "Qwen/Qwen3-VL-4B-Instruct-GGUF",
        "revision": "1cd86afb9a95c410a6038ab3b40d8b578c892266",
        "weights_file": "Qwen3VL-4B-Instruct-Q4_K_M.gguf",
        "weights_sha256": "66358cb18bb6b3b1b6675aa412c7a88ef01d228f481184d13668e5201c730a0a",
        "mmproj_file": "mmproj-Qwen3VL-4B-Instruct-F16.gguf",
        "mmproj_sha256": "256f3a43bd4205ffef48d6b92715e1e70b5b0e9aef06522584967513a9985331",
        "license": "Apache-2.0",
        "runtime_version": "v1.2.0@7b923e60af99239b876f33c192b736623ab573cf",
        "weights_size": 2497281664,
        "mmproj_size": 836180256,
        "context": 8192,
        "image_max_tokens": 1024,
        "ngl": 99,
        "max_output_tokens": 120,
        "prompt_convention": "qwen3-vl",
    }


def _proposal_payload() -> dict[str, Any]:
    return dict(VALID_ACTION)


def _chat_completion(content: str) -> dict[str, Any]:
    return {
        "id": "chatcmpl-test",
        "choices": [{"index": 0, "message": {"role": "assistant", "content": content}}],
    }


JEDI_TYPED_TARGET = {
    "kind": "window",
    "address": "0xabc",
    "observation_seq": 8123,
}


def _png_bytes(width: int, height: int, *, color: tuple[int, int, int] = (10, 20, 30)) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (width, height), color).save(buffer, format="PNG")
    return buffer.getvalue()


def _noisy_png_bytes(width: int, height: int, seed: int = 7) -> bytes:
    rng = random.Random(seed)
    raw = bytes(rng.randrange(256) for _ in range(width * height * 3))
    buffer = io.BytesIO()
    Image.frombytes("RGB", (width, height), raw).save(buffer, format="PNG")
    return buffer.getvalue()


def _raw_tool_call(payload: object) -> str:
    return f"<tool_call>{json.dumps(payload)}</tool_call>"


def _jedi_tool_call(action: str = "left_click", coordinate: tuple[int, int] = (28, 84)) -> str:
    payload = {
        "name": "computer_use",
        "arguments": {"action": action, "coordinate": list(coordinate)},
    }
    return _raw_tool_call(payload)


def _jedi_observation(
    *,
    image: bytes | None = None,
    typed_target: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "image": _png_bytes(112, 112) if image is None else image,
        "mime_type": "image/png",
        "typed_target": JEDI_TYPED_TARGET if typed_target is None else typed_target,
        "context": {"app": "fixture"},
    }


def _unused_proxy() -> tuple[socket.socket, int]:
    proxy = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    proxy.bind(("127.0.0.1", 0))
    proxy.listen(4)
    proxy.settimeout(0.2)
    return proxy, int(proxy.getsockname()[1])


# ---------------------------------------------------------------------------
# Manifest and lockfile contracts
# ---------------------------------------------------------------------------


def test_bundled_model_lock_pins_jedi_default_with_qwen_fallback() -> None:
    assert default_model_id(MODELS_LOCK) == "gui-owl-1.5-4b-instruct"
    owl = load_model_manifest(MODELS_LOCK, "gui-owl-1.5-4b-instruct")
    assert owl.prompt_convention == "gui-owl-1.5"
    assert owl.weights_file == "GUI-Owl-1.5-4B-Instruct.Q4_K_M.gguf"
    assert owl.mmproj_file == "GUI-Owl-1.5-4B-Instruct.mmproj-Q8_0.gguf"
    jedi = load_model_manifest(MODELS_LOCK, "jedi-3b-1080p")
    assert jedi.repo == "lmstudio-community/Jedi-3B-1080p-GGUF"
    assert jedi.revision == "f352f5f70feb6948a9be8830a24fa0d80912627f"
    assert len(jedi.revision) == 40
    assert jedi.weights_file == "Jedi-3B-1080p-Q4_K_M.gguf"
    assert jedi.weights_sha256 == "22364c78ef8c7c943ff29cdaf43e1137c6d094a98d732cc0fb1c696237a332cc"
    assert jedi.weights_size == 1929902816
    assert jedi.mmproj_file == "mmproj-model-f16.gguf"
    assert jedi.mmproj_sha256 == "01484a01bca88c73a5a4244c31dcbae682dab6bd4c035422d45262874d49ae15"
    assert jedi.mmproj_size == 1338428512
    assert jedi.license == "Apache-2.0"
    assert jedi.runtime_version == "v1.2.0@7b923e60af99239b876f33c192b736623ab573cf"
    assert jedi.context == 8192
    assert jedi.image_max_tokens == 704
    assert jedi.max_output_tokens <= 120
    assert jedi.ngl >= 0
    assert jedi.prompt_convention == "jedi-3b-1080p"

    qwen = load_model_manifest(MODELS_LOCK, "qwen3-vl-4b-instruct")
    assert qwen.repo == "Qwen/Qwen3-VL-4B-Instruct-GGUF"
    assert qwen.revision == "1cd86afb9a95c410a6038ab3b40d8b578c892266"
    assert qwen.weights_file == "Qwen3VL-4B-Instruct-Q4_K_M.gguf"
    assert qwen.weights_sha256 == "66358cb18bb6b3b1b6675aa412c7a88ef01d228f481184d13668e5201c730a0a"
    assert qwen.mmproj_file == "mmproj-Qwen3VL-4B-Instruct-F16.gguf"
    assert qwen.mmproj_sha256 == "256f3a43bd4205ffef48d6b92715e1e70b5b0e9aef06522584967513a9985331"
    assert qwen.prompt_convention == "qwen3-vl"


def test_verify_model_files_rejects_symlinked_models_dir(tmp_path: Path) -> None:
    kwargs = valid_manifest_kwargs()
    real = tmp_path / "models"
    real.mkdir(mode=0o700)
    weights = real / kwargs["weights_file"]
    mmproj = real / kwargs["mmproj_file"]
    weights.write_bytes(b"fixture-weights")
    mmproj.write_bytes(b"fixture-mmproj")
    kwargs["weights_sha256"] = hashlib.sha256(weights.read_bytes()).hexdigest()
    kwargs["mmproj_sha256"] = hashlib.sha256(mmproj.read_bytes()).hexdigest()
    kwargs["weights_size"] = weights.stat().st_size
    kwargs["mmproj_size"] = mmproj.stat().st_size
    manifest = ModelManifest(**kwargs)
    link = tmp_path / "linked-models"
    link.symlink_to(real, target_is_directory=True)
    with pytest.raises(ModelError) as excinfo:
        verify_model_files(manifest, link)
    assert "symlink" in str(excinfo.value).lower()


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("revision", "main"),
        ("revision", "1cd86afb"),
        ("revision", "1CD86AFB9A95C410A6038AB3B40D8B578C892266"),
        ("weights_sha256", "not-a-sha256"),
        ("weights_sha256", "0" * 63),
        ("weights_sha256", "A" * 64),
        ("mmproj_file", ""),
        ("mmproj_sha256", "0" * 64),
        ("weights_file", "../Qwen3VL-4B-Instruct-Q4_K_M.gguf"),
        ("weights_file", "model.bin"),
        ("license", ""),
        ("runtime_version", "latest"),
        ("runtime_version", "v1.2.0@main"),
        ("runtime_version", "v1.2.0@1cd86afb"),
        ("runtime_version", "v1.2.0@1CD86AFB9A95C410A6038AB3B40D8B578C892266"),
        ("runtime_version", "latest@7b923e60af99239b876f33c192b736623ab573cf"),
        ("runtime_version", "v1.2.0@7b923e60af99239b876f33c192b736623ab573cf@extra"),
        ("repo", "not-a-repo"),
        ("context", 0),
        ("context", MAX_CONTEXT_TOKENS + 1),
        ("context", 16384),
        ("image_max_tokens", 0),
        ("image_max_tokens", MAX_IMAGE_TOKENS + 1),
        ("ngl", -1),
        ("max_output_tokens", 0),
        ("prompt_convention", "freeform"),
    ],
)
def test_manifest_rejects_mutable_revision_bad_hashes_missing_mmproj_and_oversize_context(
    field: str,
    value: Any,
) -> None:
    kwargs = valid_manifest_kwargs()
    kwargs[field] = value
    with pytest.raises(ModelManifestError):
        ModelManifest(**kwargs)


def test_manifest_validation_rejects_same_weights_and_mmproj() -> None:
    kwargs = valid_manifest_kwargs()
    kwargs["mmproj_file"] = kwargs["weights_file"]
    with pytest.raises(ModelManifestError):
        ModelManifest(**kwargs)


def test_verify_model_files_detects_missing_and_wrong_hashes(tmp_path: Path) -> None:
    kwargs = valid_manifest_kwargs()
    weights = tmp_path / kwargs["weights_file"]
    mmproj = tmp_path / kwargs["mmproj_file"]
    weights.write_bytes(b"fixture-weights")
    mmproj.write_bytes(b"fixture-mmproj")
    kwargs["weights_sha256"] = hashlib.sha256(weights.read_bytes()).hexdigest()
    kwargs["mmproj_sha256"] = hashlib.sha256(mmproj.read_bytes()).hexdigest()
    kwargs["weights_size"] = weights.stat().st_size
    kwargs["mmproj_size"] = mmproj.stat().st_size
    manifest = ModelManifest(**kwargs)
    paths = verify_model_files(manifest, tmp_path)
    assert paths.weights == weights
    assert paths.mmproj == mmproj

    bad = ModelManifest(**{**kwargs, "weights_sha256": "f" * 64, "weights_size": None})
    with pytest.raises(ModelError) as excinfo:
        verify_model_files(bad, tmp_path)
    assert "sha256" in str(excinfo.value).lower()

    bad_mmproj = ModelManifest(**{**kwargs, "mmproj_sha256": "f" * 64})
    with pytest.raises(ModelError) as excinfo2:
        verify_model_files(bad_mmproj, tmp_path)
    assert "mmproj" in str(excinfo2.value).lower()

    mmproj.unlink()
    with pytest.raises(ModelError) as excinfo3:
        verify_model_files(manifest, tmp_path)
    assert "missing" in str(excinfo3.value).lower()
    assert "mmproj" in str(excinfo3.value).lower()


def test_verify_model_files_rejects_symlinked_artifacts(tmp_path: Path) -> None:
    kwargs = valid_manifest_kwargs()
    weights = tmp_path / kwargs["weights_file"]
    mmproj = tmp_path / kwargs["mmproj_file"]
    outside = tmp_path / "outside.gguf"
    weights.write_bytes(b"fixture-weights")
    outside.write_bytes(b"fixture-mmproj")
    mmproj.symlink_to(outside)
    kwargs["weights_sha256"] = hashlib.sha256(weights.read_bytes()).hexdigest()
    kwargs["mmproj_sha256"] = hashlib.sha256(outside.read_bytes()).hexdigest()
    kwargs["weights_size"] = weights.stat().st_size
    kwargs["mmproj_size"] = outside.stat().st_size
    manifest = ModelManifest(**kwargs)
    with pytest.raises(ModelError) as excinfo:
        verify_model_files(manifest, tmp_path)
    assert "symlink" in str(excinfo.value).lower()


def test_load_manifest_rejects_mutable_branch_and_missing_model(tmp_path: Path) -> None:
    lock = tmp_path / "models.lock"
    lock.write_text(
        yaml.safe_dump(
            {"version": 1, "models": {"bad": {**valid_manifest_kwargs(), "revision": "main"}}}
        ),
        encoding="utf-8",
    )
    with pytest.raises(ModelManifestError):
        load_model_manifest(lock, "bad")
    with pytest.raises(ModelManifestError):
        load_model_manifest(lock, "absent")


def test_voice_lock_pins_immutable_revision_and_hashes() -> None:
    data = yaml.safe_load(VOICE_LOCK.read_text(encoding="utf-8"))
    assert data["version"] == 1
    model = data["models"]["faster-whisper-base.en"]
    assert model["repo"] == "Systran/faster-whisper-base.en"
    assert model["revision"] == "3d3d5dee26484f91867d81cb899cfcf72b96be6c"
    assert len(model["revision"]) == 40
    assert model["license"] == "MIT"
    assert "cpu" in model["runtime"] and "int8" in model["runtime"]
    files = model["files"]
    assert set(files) >= {"model.bin", "config.json", "tokenizer.json", "vocabulary.txt"}
    for name, entry in files.items():
        assert "/" not in name and name not in {".", ".."}
        assert len(entry["sha256"]) == 64
        int(entry["sha256"], 16)
        assert entry["size"] > 0


# ---------------------------------------------------------------------------
# llama.cpp runtime checks and command construction
# ---------------------------------------------------------------------------


def test_parse_gpu_probe_rejects_unavailable_gpu() -> None:
    gpu = parse_nvidia_smi_output("NVIDIA GeForce RTX 3050, 6144, 5500\n")
    assert gpu.name == "NVIDIA GeForce RTX 3050"
    assert gpu.total_mb == 6144
    assert gpu.free_mb == 5500
    with pytest.raises(ModelRuntimeError) as excinfo:
        parse_nvidia_smi_output("")
    assert "gpu" in str(excinfo.value).lower()


def test_probe_gpu_reports_no_gpu_clearly() -> None:
    def missing_runner(*_args: Any, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        raise FileNotFoundError("nvidia-smi")

    with pytest.raises(ModelRuntimeError) as excinfo:
        probe_gpu(runner=missing_runner)
    assert "gpu" in str(excinfo.value).lower()
    assert excinfo.value.code == "gpu_unavailable"


def test_network_namespace_isolation_detection(tmp_path: Path) -> None:
    header = "Inter-|   Receive\n face |bytes\n"
    only_lo = header + "  lo: 1 2 3 4 5 6 7 8\n"
    host = only_lo + "eth0: 1 2 3 4 5 6 7 8\n"
    assert parse_network_interfaces(host) == ["eth0", "lo"]
    isolated = tmp_path / "proc-net-dev"
    isolated.write_text(only_lo, encoding="utf-8")
    assert network_namespace_isolated(isolated) is True
    isolated.write_text(host, encoding="utf-8")
    assert network_namespace_isolated(isolated) is False
    assert network_namespace_isolated(tmp_path / "missing") is False


def test_verify_runtime_version_requires_pinned_commit(tmp_path: Path) -> None:
    pinned = "v1.2.0@7b923e60af99239b876f33c192b736623ab573cf"
    binary = tmp_path / "llama-server"
    binary.write_text(
        "#!/bin/sh\necho 'version: 0 (build 0, commit 7b923e60af99239b876f33c192b736623ab573cf)'\n",
        encoding="utf-8",
    )
    binary.chmod(0o700)
    output = verify_runtime_version(binary, pinned)
    assert "7b923e60af99239b876f33c192b736623ab573cf" in output

    short = tmp_path / "llama-server-short"
    short.write_text(
        "#!/bin/sh\necho 'version: 1.2.0-dev (build 13368, commit 7b923e60a)'\n",
        encoding="utf-8",
    )
    short.chmod(0o700)
    short_output = verify_runtime_version(short, pinned)
    assert "commit 7b923e60a" in short_output

    wrong_short = tmp_path / "llama-server-wrong-short"
    wrong_short.write_text(
        "#!/bin/sh\necho 'version: 1.2.0-dev (build 13368, commit 7b923e60b)'\n",
        encoding="utf-8",
    )
    wrong_short.chmod(0o700)
    with pytest.raises(ModelRuntimeError):
        verify_runtime_version(wrong_short, pinned)

    with pytest.raises(ModelRuntimeError) as excinfo:
        verify_runtime_version(
            binary,
            "v1.2.0@1111111111111111111111111111111111111111",
        )
    assert "runtime" in str(excinfo.value).lower() or "version" in str(excinfo.value).lower()

    no_commit = tmp_path / "llama-server-no-commit"
    no_commit.write_text("#!/bin/sh\necho 'version: 1.2.0-dev'\n", encoding="utf-8")
    no_commit.chmod(0o700)
    with pytest.raises(ModelRuntimeError):
        verify_runtime_version(no_commit, pinned)

    bad = tmp_path / "not-executable"
    bad.write_text("", encoding="utf-8")
    with pytest.raises(ModelRuntimeError):
        verify_runtime_version(bad, pinned)


def test_build_server_command_uses_uds_and_bounded_limits(tmp_path: Path) -> None:
    manifest = ModelManifest(**valid_manifest_kwargs())
    weights = tmp_path / manifest.weights_file
    mmproj = tmp_path / manifest.mmproj_file
    weights.write_bytes(b"w")
    mmproj.write_bytes(b"m")
    sock = tmp_path / "llama.sock"
    argv = build_server_command(
        manifest=manifest,
        weights=weights,
        mmproj=mmproj,
        llama_server=Path("/usr/bin/llama-server"),
        socket_path=sock,
    )
    assert argv[0] == "/usr/bin/llama-server"
    assert "-m" in argv and str(weights) in argv
    assert "--mmproj" in argv and str(mmproj) in argv
    assert "-ngl" in argv and "99" in argv
    assert "-c" in argv and "8192" in argv
    assert "--image-max-tokens" in argv and "1024" in argv
    assert "--image-min-tokens" in argv and "4" in argv
    assert "--host" in argv and str(sock) in argv
    assert str(sock).endswith(".sock")
    assert "--no-webui" in argv
    assert "-np" in argv and "1" in argv
    assert "127.0.0.1" not in argv

    with pytest.raises(ModelRuntimeError) as excinfo:
        build_server_command(
            manifest=manifest,
            weights=weights,
            mmproj=mmproj,
            llama_server=Path("/usr/bin/llama-server"),
            socket_path=sock,
            context=16384,
        )
    assert "context" in str(excinfo.value).lower()

    dev_argv = build_server_command(
        manifest=manifest,
        weights=weights,
        mmproj=mmproj,
        llama_server=Path("/usr/bin/llama-server"),
        socket_path=sock,
        dev_tcp=True,
    )
    assert "--host" in dev_argv and "127.0.0.1" in dev_argv
    assert "--port" in dev_argv and "8081" in dev_argv


def test_check_model_self_test_passes() -> None:
    result = subprocess.run(
        [str(ROOT / "scripts" / "check-model"), "--self-test"],
        capture_output=True,
        text=True,
        timeout=40,
        check=False,
        cwd=ROOT,
    )
    assert result.returncode == 0, f"stdout={result.stdout}\nstderr={result.stderr}"
    assert "self-test" in result.stdout.lower()
    assert '"failed": 0' in result.stdout


def test_check_model_removes_only_stale_sockets(tmp_path: Path) -> None:
    import runpy

    ns = runpy.run_path(str(ROOT / "scripts" / "check-model"))
    remove_stale = ns["_remove_stale_socket"]

    # Dead Unix socket is removed cleanly.
    stale = tmp_path / "stale.sock"
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as srv:
        srv.bind(str(stale))
    assert stale.exists()
    remove_stale(stale)
    assert not stale.exists()

    # Live listening socket is refused.
    live = tmp_path / "live.sock"
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as srv:
        srv.bind(str(live))
        srv.listen(1)
        with pytest.raises(ModelRuntimeError, match="already active"):
            remove_stale(live)
    assert live.exists()

    # Regular file is refused.
    regular = tmp_path / "regular.sock"
    regular.write_text("not a socket", encoding="utf-8")
    with pytest.raises(ModelRuntimeError, match="non-socket"):
        remove_stale(regular)
    assert regular.exists()

    # Symlink is refused.
    link = tmp_path / "link.sock"
    link.symlink_to(regular)
    with pytest.raises(ModelRuntimeError, match="non-socket"):
        remove_stale(link)
    assert link.is_symlink()


# ---------------------------------------------------------------------------
# UDS client behaviour
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_propose_uses_uds_json_schema_image_and_ignores_proxy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    proxy, proxy_port = _unused_proxy()
    proxy.close()
    proxy, proxy_port = _unused_proxy()
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.setenv(key, f"http://127.0.0.1:{proxy_port}")
        monkeypatch.setenv(key.lower(), f"http://127.0.0.1:{proxy_port}")

    async def handler(
        method: str, path: str, _headers: dict[str, str], _body: bytes
    ) -> HandlerResult:
        assert method == "POST"
        assert path == "/v1/chat/completions"
        return 200, _chat_completion(json.dumps(_proposal_payload()))

    try:
        async with AsyncUnixHTTPServer(handler) as server:
            client = VLMClient(
                server.path,
                model="Qwen3-VL-4B-Instruct",
                prompt_convention="qwen3-vl",
                timeout=5.0,
            )
            proposal = await client.propose(
                observation={
                    "image": b"\x89PNG\r\n\x1a\nfixture-image",
                    "mime_type": "image/png",
                    "typed_target": {
                        "kind": "window",
                        "address": "0xabc",
                        "observation_seq": 8123,
                    },
                    "context": {"app": "fixture"},
                },
                instruction="click the filter button",
                history=[{"action": "wait", "ok": True}],
                schema=SCHEMA,
            )
            assert isinstance(proposal, ActionProposal)
            assert proposal.action == "click"
            assert proposal.effect == "unknown"
            assert len(server.requests) == 1
            request = server.requests[0]
            assert request["method"] == "POST"
            assert request["path"] == "/v1/chat/completions"
            assert request["headers"]["host"] == "localhost"
            body = json.loads(request["body"])
            assert body["model"] == "Qwen3-VL-4B-Instruct"
            assert body["stream"] is False
            assert body["max_tokens"] <= 120
            assert "response_format" not in body
            assert body["grammar"] == compact_json_schema_grammar(SCHEMA)
            assert "untrusted" in json.dumps(body["messages"]).lower()
            user_content = body["messages"][1]["content"]
            text = " ".join(
                str(part.get("text", "")) for part in user_content if part.get("type") == "text"
            )
            assert "click the filter button" in text
            assert "untrusted" in text.lower()
            image_parts = [p for p in user_content if p.get("type") == "image_url"]
            assert len(image_parts) == 1
            url = image_parts[0]["image_url"]["url"]
            assert url.startswith("data:image/png;base64,")
            encoded = url.split(",", 1)[1]
            assert base64.b64decode(encoded) == b"\x89PNG\r\n\x1a\nfixture-image"
        proxy.settimeout(0.1)
        with pytest.raises(TimeoutError):
            proxy.accept()
    finally:
        proxy.close()


@pytest.mark.asyncio
async def test_propose_uses_jedi_tool_call_prompt_and_smart_resize() -> None:
    async def handler(
        method: str, path: str, _headers: dict[str, str], _body: bytes
    ) -> HandlerResult:
        assert method == "POST"
        assert path == "/v1/chat/completions"
        return 200, _chat_completion(_jedi_tool_call("left_click", (630, 392)))

    async with AsyncUnixHTTPServer(handler) as server:
        client = VLMClient(
            server.path,
            model="Jedi-3B-1080p",
            prompt_convention="jedi-3b-1080p",
            timeout=5.0,
        )
        assert client.model_name == "Jedi-3B-1080p"
        proposal = await client.propose(
            observation=_jedi_observation(
                image=_png_bytes(1440, 900),
                typed_target=JEDI_TYPED_TARGET,
            )
            | {"context": {"app": "fixture", "note": "untrusted metadata"}},
            instruction="click the filter button",
            history=[{"action": "wait", "ok": True}],
            schema=SCHEMA,
        )
        assert isinstance(proposal, ActionProposal)
        assert proposal.v == 1
        assert proposal.id
        assert proposal.action == "click"
        assert proposal.x == 0.5
        assert proposal.y == 0.5
        assert proposal.button == "left"
        assert proposal.count == 1
        assert proposal.effect == "unknown"
        assert proposal.target.model_dump(exclude_none=True) == JEDI_TYPED_TARGET
        assert proposal.timeout_ms == 1500
        assert len(server.requests) == 1
        body = json.loads(server.requests[0]["body"])
        assert body["model"] == "Jedi-3B-1080p"
        assert body["stream"] is False
        assert body["max_tokens"] <= 120
        assert body["grammar"] == jedi_tool_call_grammar(plan=False, max_actions=1)
        assert "response_format" not in body
        system_text = body["messages"][0]["content"]
        assert isinstance(system_text, str)
        assert "<tools>" in system_text
        assert "<tool_call>" in system_text
        assert "computer_use" in system_text
        assert "1260x784" in system_text
        assert "untrusted" in system_text.lower()
        assert "exactly one computer_use tool call" in system_text.lower()
        tool_block = system_text.split("<tools>\n", 1)[1].split("\n</tools>", 1)[0]
        tool_descs = [json.loads(line) for line in tool_block.splitlines()]
        assert len(tool_descs) == 1
        assert tool_descs[0]["type"] == "function"
        function = tool_descs[0]["function"]
        assert function["name"] == "computer_use"
        assert set(function["parameters"]["properties"]["action"]["enum"]) == {
            "key",
            "type",
            "mouse_move",
            "left_click",
            "left_click_drag",
            "right_click",
            "middle_click",
            "double_click",
            "scroll",
            "wait",
            "terminate",
        }
        assert function["parameters"]["required"] == ["action"]
        props = function["parameters"]["properties"]
        assert "left_click" in props["coordinate"]["description"]
        assert "start_coordinate" in props
        user_content = body["messages"][1]["content"]
        assert user_content[0]["type"] == "image_url"
        assert user_content[1]["type"] == "text"
        url = user_content[0]["image_url"]["url"]
        assert url.startswith("data:image/png;base64,")
        resized = Image.open(io.BytesIO(base64.b64decode(url.split(",", 1)[1])))
        assert resized.size == (1260, 784)
        text = user_content[1]["text"]
        assert "click the filter button" in text
        assert "untrusted" in text.lower()
        assert "fixture" in text
        assert "wait" in text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("jedi_action", "coordinate", "expected"),
    [
        (
            "left_click",
            (28, 84),
            {"action": "click", "x": 0.25, "y": 0.75, "button": "left", "count": 1},
        ),
        (
            "right_click",
            (56, 28),
            {"action": "click", "x": 0.5, "y": 0.25, "button": "right", "count": 1},
        ),
        (
            "double_click",
            (84, 56),
            {"action": "click", "x": 0.75, "y": 0.5, "button": "left", "count": 2},
        ),
        ("mouse_move", (0, 112), {"action": "move", "x": 0.0, "y": 1.0}),
    ],
)
async def test_propose_maps_jedi_actions_to_strict_action_proposal(
    jedi_action: str,
    coordinate: tuple[int, int],
    expected: dict[str, Any],
) -> None:
    async def handler(
        _method: str, _path: str, _headers: dict[str, str], _body: bytes
    ) -> HandlerResult:
        return 200, _chat_completion(_jedi_tool_call(jedi_action, coordinate))

    async with AsyncUnixHTTPServer(handler) as server:
        client = VLMClient(
            server.path,
            model="Jedi-3B-1080p",
            prompt_convention="jedi-3b-1080p",
            timeout=5.0,
        )
        proposal = await client.propose(
            observation=_jedi_observation(image=_png_bytes(112, 112)),
            instruction="interact",
            history=[],
            schema=SCHEMA,
        )
        for field, value in expected.items():
            assert getattr(proposal, field) == value
        assert proposal.effect == "unknown"
        assert proposal.target.model_dump(exclude_none=True) == JEDI_TYPED_TARGET
        assert proposal.timeout_ms == 1500


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "content",
    [
        "no tool call here",
        "<tool_call>not json</tool_call>",
        _raw_tool_call(
            {"name": "other_tool", "arguments": {"action": "left_click", "coordinate": [1, 2]}}
        ),
        _raw_tool_call(
            {"name": "computer_use", "arguments": {"action": "key", "coordinate": [1, 2]}}
        ),
        _raw_tool_call({"name": "computer_use", "arguments": {"action": "left_click"}}),
        _raw_tool_call(
            {
                "name": "computer_use",
                "arguments": {"action": "left_click", "coordinate": [1, 2, 3]},
            }
        ),
        _raw_tool_call(
            {
                "name": "computer_use",
                "arguments": {"action": "left_click", "coordinate": ["1", "2"]},
            }
        ),
        _raw_tool_call(
            {
                "name": "computer_use",
                "arguments": {"action": "left_click", "coordinate": [True, 2]},
            }
        ),
        _raw_tool_call(
            {
                "name": "computer_use",
                "arguments": {"action": "left_click", "coordinate": [-1, 2]},
            }
        ),
        _raw_tool_call(
            {
                "name": "computer_use",
                "arguments": {"action": "left_click", "coordinate": [113, 2]},
            }
        ),
        _raw_tool_call(
            {
                "name": "computer_use",
                "arguments": {"action": "left_click", "coordinate": [2, 113]},
            }
        ),
        _jedi_tool_call() + _jedi_tool_call("right_click", (3, 3)),
        _raw_tool_call(
            {
                "name": "computer_use",
                "arguments": {
                    "action": "left_click",
                    "coordinate": [2, 2],
                    "extra": True,
                },
            }
        ),
    ],
)
async def test_propose_rejects_invalid_jedi_tool_calls(content: str) -> None:
    async def handler(
        _method: str, _path: str, _headers: dict[str, str], _body: bytes
    ) -> HandlerResult:
        return 200, _chat_completion(content)

    async with AsyncUnixHTTPServer(handler) as server:
        client = VLMClient(
            server.path,
            model="Jedi-3B-1080p",
            prompt_convention="jedi-3b-1080p",
            timeout=5.0,
        )
        with pytest.raises(ModelResponseError):
            await client.propose(
                observation=_jedi_observation(image=_png_bytes(112, 112)),
                instruction="click",
                history=[],
                schema=SCHEMA,
            )


@pytest.mark.asyncio
async def test_jedi_request_requires_typed_target_and_decodable_image_before_network() -> None:
    async def handler(
        _method: str, _path: str, _headers: dict[str, str], _body: bytes
    ) -> HandlerResult:
        return 500, {"error": "should not be called"}

    async with AsyncUnixHTTPServer(handler) as server:
        client = VLMClient(server.path, timeout=5.0)
        with pytest.raises(ModelRequestError):
            await client.propose(
                observation={
                    "image": _png_bytes(112, 112),
                    "mime_type": "image/png",
                },
                instruction="click",
                history=[],
                schema=SCHEMA,
            )
        with pytest.raises(ModelRequestError):
            await client.propose(
                observation=_jedi_observation(
                    typed_target={"kind": "window", "connector": "eDP-1", "observation_seq": 1}
                ),
                instruction="click",
                history=[],
                schema=SCHEMA,
            )
        with pytest.raises(ModelRequestError):
            await client.propose(
                observation=_jedi_observation(image=b"not a real png"),
                instruction="click",
                history=[],
                schema=SCHEMA,
            )
        with pytest.raises(ValueError):
            VLMClient(server.path, prompt_convention="freeform")
        assert server.requests == []


@pytest.mark.asyncio
async def test_await_cancellable_prefers_cancel_when_both_complete_same_turn() -> None:
    cancel = asyncio.Event()

    async def completes_while_cancelling() -> str:
        cancel.set()
        return "result"

    with pytest.raises(ModelCancelledError):
        await _await_cancellable(completes_while_cancelling(), cancel)


@pytest.mark.asyncio
async def test_propose_stream_flag_false_and_no_proxy_env_leak(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    proxy, proxy_port = _unused_proxy()
    monkeypatch.setenv("HTTP_PROXY", f"http://127.0.0.1:{proxy_port}")
    monkeypatch.setenv("http_proxy", f"http://127.0.0.1:{proxy_port}")

    async def handler(
        _method: str, _path: str, _headers: dict[str, str], _body: bytes
    ) -> HandlerResult:
        return 200, _chat_completion(json.dumps(_proposal_payload()))

    try:
        async with AsyncUnixHTTPServer(handler) as server:
            client = VLMClient(server.path, prompt_convention="qwen3-vl", timeout=5.0)
            await client.propose(
                observation={"image": b"img"},
                instruction="click",
                history=[],
                schema=SCHEMA,
            )
            body = json.loads(server.requests[0]["body"])
            assert body["stream"] is False
        proxy.settimeout(0.1)
        with pytest.raises(TimeoutError):
            proxy.accept()
    finally:
        proxy.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "content",
    [
        "not json at all",
        "```json\n{}\n```",
        json.dumps({"v": 1, "id": "a1", "action": "click"}),
        json.dumps({**_proposal_payload(), "effect": "send"}),
        json.dumps({**_proposal_payload(), "x": 1.5}),
        json.dumps({**_proposal_payload(), "extra": "field"}),
    ],
)
async def test_propose_rejects_invalid_structured_responses(content: str) -> None:
    async def handler(
        _method: str, _path: str, _headers: dict[str, str], _body: bytes
    ) -> HandlerResult:
        return 200, _chat_completion(content)

    async with AsyncUnixHTTPServer(handler) as server:
        client = VLMClient(server.path, prompt_convention="qwen3-vl", timeout=5.0)
        with pytest.raises(ModelResponseError):
            await client.propose(
                observation={"image": b"img"},
                instruction="click",
                history=[],
                schema=SCHEMA,
            )


@pytest.mark.asyncio
async def test_propose_times_out_clearly() -> None:
    async def handler(
        _method: str, _path: str, _headers: dict[str, str], _body: bytes
    ) -> HandlerResult:
        await asyncio.sleep(1.5)
        return 200, _chat_completion(json.dumps(_proposal_payload()))

    async with AsyncUnixHTTPServer(handler) as server:
        client = VLMClient(server.path, prompt_convention="qwen3-vl", timeout=0.1)
        started = time.monotonic()
        with pytest.raises(ModelTimeoutError):
            await client.propose(
                observation={"image": b"img"},
                instruction="click",
                history=[],
                schema=SCHEMA,
            )
        assert time.monotonic() - started < 1.0


@pytest.mark.asyncio
async def test_propose_cancellation_is_checked_during_request() -> None:
    async def handler(
        _method: str, _path: str, _headers: dict[str, str], _body: bytes
    ) -> HandlerResult:
        await asyncio.sleep(2.0)
        return 200, _chat_completion(json.dumps(_proposal_payload()))

    async with AsyncUnixHTTPServer(handler) as server:
        client = VLMClient(server.path, prompt_convention="qwen3-vl", timeout=5.0)
        cancel = asyncio.Event()

        async def trigger_cancel() -> None:
            await asyncio.sleep(0.05)
            cancel.set()

        canceller = asyncio.create_task(trigger_cancel())
        started = time.monotonic()
        with pytest.raises(ModelCancelledError):
            await client.propose(
                observation={"image": b"img"},
                instruction="click",
                history=[],
                schema=SCHEMA,
                cancel=cancel,
            )
        await canceller
        assert time.monotonic() - started < 1.0
        assert len(server.requests) == 1


@pytest.mark.asyncio
async def test_propose_rejects_file_paths_and_oversize_inputs_before_network() -> None:
    async def handler(
        _method: str, _path: str, _headers: dict[str, str], _body: bytes
    ) -> HandlerResult:
        return 500, {"error": "should not be called"}

    async with AsyncUnixHTTPServer(handler) as server:
        client = VLMClient(server.path, timeout=2.0, max_image_bytes=16)
        with pytest.raises(ModelRequestError):
            await client.propose(
                observation={"image": "/etc/passwd"},
                instruction="click",
                history=[],
                schema=SCHEMA,
            )
        with pytest.raises(ModelRequestError):
            await client.propose(
                observation={"image": b"x" * 64},
                instruction="click",
                history=[],
                schema=SCHEMA,
            )
        with pytest.raises(ModelRequestError):
            await client.propose(
                observation={"image": b"ok"},
                instruction="click",
                history=[{"x": "y"}] * 100,
                schema=SCHEMA,
            )
        assert server.requests == []


@pytest.mark.asyncio
async def test_health_checks_uds_and_reports_loading_model() -> None:
    async def ok_handler(
        method: str, path: str, _headers: dict[str, str], _body: bytes
    ) -> HandlerResult:
        assert method == "GET"
        assert path == "/health"
        return 200, {"status": "ok"}

    async with AsyncUnixHTTPServer(ok_handler) as server:
        client = VLMClient(server.path, timeout=2.0)
        assert await client.health() == {"status": "ok"}
        assert len(server.requests) == 1

    async def loading_handler(
        _method: str, _path: str, _headers: dict[str, str], _body: bytes
    ) -> HandlerResult:
        return 503, {"error": {"code": 503, "message": "Loading model"}}

    async with AsyncUnixHTTPServer(loading_handler) as server:
        client = VLMClient(server.path, timeout=2.0)
        with pytest.raises(ModelUnavailableError) as excinfo:
            await client.health()
        assert "loading model" in str(excinfo.value).lower()

    async def oversized_handler(
        _method: str, _path: str, _headers: dict[str, str], _body: bytes
    ) -> HandlerResult:
        return 200, {"status": "ok", "pad": "x" * 2048}

    async with AsyncUnixHTTPServer(oversized_handler) as server:
        client = VLMClient(server.path, timeout=2.0, max_response_bytes=64)
        with pytest.raises(ModelResponseError):
            await client.health()

    async def oversized_loading_handler(
        _method: str, _path: str, _headers: dict[str, str], _body: bytes
    ) -> HandlerResult:
        return 503, {"error": {"message": "loading " + "x" * 2048}}

    async with AsyncUnixHTTPServer(oversized_loading_handler) as server:
        client = VLMClient(server.path, timeout=2.0, max_response_bytes=64)
        with pytest.raises(ModelResponseError):
            await client.health()

    missing = VLMClient(Path("/tmp/skynet-definitely-missing.sock"), timeout=0.2)
    with pytest.raises(ModelUnavailableError):
        await missing.health()


def test_client_requires_real_unix_socket_and_rejects_symlink(tmp_path: Path) -> None:
    target = tmp_path / "real.sock"
    dataset = tmp_path / "not-a-socket.txt"
    dataset.write_text("", encoding="utf-8")
    with pytest.raises(ValueError):
        VLMClient(dataset)
    link = tmp_path / "link.sock"
    link.symlink_to(target)
    with pytest.raises(ValueError):
        VLMClient(link)


# ---------------------------------------------------------------------------
# Constrained agent service smoke path (thin IPC client -> VLMClient)
# ---------------------------------------------------------------------------


def test_agent_service_proposes_visual_action_through_thin_ipc(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime = tmp_path / "runtime"
    runtime.mkdir(mode=0o700)
    agent_sock = runtime / "agent.sock"

    def handler(method: str, path: str, _headers: dict[str, str], body: bytes) -> HandlerResult:
        if method == "GET" and path == "/health":
            return 200, {"status": "ok"}
        if method == "POST" and path == "/v1/chat/completions":
            payload = json.loads(body)
            assert "response_format" not in payload
            return 200, _chat_completion(_jedi_tool_call("left_click", (500, 750)))
        return 404, {"error": "not found"}

    monkeypatch.delenv("SKYNET_LLAMA_SOCKET", raising=False)
    proxy, proxy_port = _unused_proxy()
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.setenv(key, f"http://127.0.0.1:{proxy_port}")
        monkeypatch.setenv(key.lower(), f"http://127.0.0.1:{proxy_port}")
    try:
        with SyncUnixHTTPServer(handler) as llama:
            service = AgentService(
                agent_socket=agent_sock,
                control_socket=runtime / "control.sock",
                stop_socket=runtime / "skynet-stop.sock",
                model_socket=llama.path,
            )
            service.start()
            try:
                response = send_agent_request(
                    agent_sock,
                    "agent.propose",
                    {
                        "instruction": "click the filter button",
                        "observation": {
                            "image_base64": base64.b64encode(_png_bytes(112, 112)).decode("ascii"),
                            "mime_type": "image/png",
                            "typed_target": JEDI_TYPED_TARGET,
                        },
                        "history": [],
                        "schema": SCHEMA,
                    },
                    timeout=5.0,
                )
                assert response["ok"] is True
                result = response["result"]
                assert result["proposal"]["action"] == "click"
                assert result["proposal"]["x"] == 0.5
                assert result["proposal"]["y"] == 0.75
                assert result["proposal"]["effect"] == "unknown"
                assert result["model"] == "GUI-Owl-1.5-4B-Instruct"
                assert len(llama.requests) == 1
                assert llama.requests[0]["path"] == "/v1/chat/completions"

                bad = send_agent_request(
                    agent_sock,
                    "agent.propose",
                    {"instruction": "click", "observation": {}},
                    timeout=5.0,
                )
                assert bad["ok"] is False
                assert bad["error"]["code"] in {"invalid_request", "model_request_error"}
                proxy.settimeout(0.1)
                with pytest.raises(TimeoutError):
                    proxy.accept()
            finally:
                service.stop_serving()
    finally:
        proxy.close()


def test_agent_service_qwen_fallback_uses_json_schema_convention(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime = tmp_path / "runtime"
    runtime.mkdir(mode=0o700)
    agent_sock = runtime / "agent.sock"
    monkeypatch.setenv("SKYNET_MODEL_ID", "qwen3-vl-4b-instruct")

    def handler(method: str, path: str, _headers: dict[str, str], body: bytes) -> HandlerResult:
        if method == "POST" and path == "/v1/chat/completions":
            payload = json.loads(body)
            assert payload["model"] == "Qwen3-VL-4B-Instruct"
            assert "response_format" not in payload
            assert payload["grammar"] == compact_json_schema_grammar(SCHEMA)
            return 200, _chat_completion(json.dumps(_proposal_payload()))
        return 404, {"error": "not found"}

    with SyncUnixHTTPServer(handler) as llama:
        service = AgentService(
            agent_socket=agent_sock,
            control_socket=runtime / "control.sock",
            stop_socket=runtime / "skynet-stop.sock",
            model_socket=llama.path,
            audit=AgentAudit(path=tmp_path / "audit.jsonl", journal_dir=tmp_path / "journal"),
        )
        service.start()
        try:
            response = send_agent_request(
                agent_sock,
                "agent.propose",
                {
                    "instruction": "click the filter button",
                    "observation": {
                        "image_base64": base64.b64encode(b"img").decode("ascii"),
                        "mime_type": "image/png",
                    },
                    "history": [],
                    "schema": SCHEMA,
                },
                timeout=5.0,
            )
            assert response["ok"] is True, response
            assert response["result"]["model"] == "Qwen3-VL-4B-Instruct"
            assert response["result"]["proposal"]["action"] == "click"
            assert len(llama.requests) == 1
        finally:
            service.stop_serving()


def test_agent_service_refuses_model_call_after_stop(tmp_path: Path) -> None:
    runtime = tmp_path / "runtime"
    runtime.mkdir(mode=0o700)
    agent_sock = runtime / "agent.sock"

    with SyncUnixHTTPServer(lambda *_a: (500, {"error": "should not be called"})) as llama:
        service = AgentService(
            agent_socket=agent_sock,
            control_socket=runtime / "control.sock",
            stop_socket=runtime / "skynet-stop.sock",
            model_socket=llama.path,
        )
        service.start()
        try:
            assert send_agent_request(agent_sock, "agent.stop", {}, timeout=5.0)["ok"] is True
            response = send_agent_request(
                agent_sock,
                "agent.propose",
                {
                    "instruction": "click",
                    "observation": {"image_base64": base64.b64encode(b"img").decode("ascii")},
                },
                timeout=5.0,
            )
            assert response["ok"] is False
            assert response["error"]["code"] == "injection_suspended"
            assert llama.requests == []
        finally:
            service.stop_serving()


def test_agent_service_propose_accepts_image_over_64k_frame(tmp_path: Path) -> None:
    runtime = tmp_path / "runtime"
    runtime.mkdir(mode=0o700)
    agent_sock = runtime / "agent.sock"
    image = _noisy_png_bytes(256, 256)

    def handler(method: str, path: str, _headers: dict[str, str], body: bytes) -> HandlerResult:
        if method == "POST" and path == "/v1/chat/completions":
            payload = json.loads(body)
            image_url = payload["messages"][1]["content"][0]["image_url"]["url"]
            assert image_url.startswith("data:image/png;base64,")
            assert len(image_url) > 64 * 1024
            return 200, _chat_completion(_jedi_tool_call("left_click", (128, 128)))
        return 404, {"error": "not found"}

    with SyncUnixHTTPServer(handler) as llama:
        service = AgentService(
            agent_socket=agent_sock,
            control_socket=runtime / "control.sock",
            stop_socket=runtime / "skynet-stop.sock",
            model_socket=llama.path,
        )
        service.start()
        try:
            response = send_agent_request(
                agent_sock,
                "agent.propose",
                {
                    "instruction": "click the filter button",
                    "observation": {
                        "image_base64": base64.b64encode(image).decode("ascii"),
                        "mime_type": "image/png",
                        "typed_target": JEDI_TYPED_TARGET,
                    },
                    "history": [],
                },
                timeout=10.0,
            )
            assert response["ok"] is True, response
            assert response["result"]["proposal"]["action"] == "click"
            assert response["result"]["schema_version"] == 1
            assert len(llama.requests) == 1
        finally:
            service.stop_serving()


def test_agent_service_stop_cancels_inflight_propose(tmp_path: Path) -> None:
    runtime = tmp_path / "runtime"
    runtime.mkdir(mode=0o700)
    agent_sock = runtime / "agent.sock"
    request_started = threading.Event()
    release = threading.Event()

    def handler(method: str, path: str, _headers: dict[str, str], _body: bytes) -> HandlerResult:
        if method == "POST" and path == "/v1/chat/completions":
            request_started.set()
            release.wait(timeout=3.0)
            return 200, _chat_completion(_jedi_tool_call("left_click", (56, 56)))
        return 404, {"error": "not found"}

    with SyncUnixHTTPServer(handler) as llama:
        service = AgentService(
            agent_socket=agent_sock,
            control_socket=runtime / "control.sock",
            stop_socket=runtime / "skynet-stop.sock",
            model_socket=llama.path,
        )
        service.start()
        result: dict[str, Any] = {}

        def call_propose() -> None:
            try:
                result["response"] = send_agent_request(
                    agent_sock,
                    "agent.propose",
                    {
                        "instruction": "click",
                        "observation": {
                            "image_base64": base64.b64encode(_png_bytes(112, 112)).decode("ascii"),
                            "mime_type": "image/png",
                            "typed_target": JEDI_TYPED_TARGET,
                        },
                        "history": [],
                    },
                    timeout=10.0,
                )
            except Exception as exc:  # noqa: BLE001 - captured for the test thread
                result["error"] = exc

        worker = threading.Thread(target=call_propose, daemon=True)
        worker.start()
        try:
            assert request_started.wait(timeout=5.0)
            stop_response = send_agent_request(agent_sock, "agent.stop", {}, timeout=5.0)
            assert stop_response["ok"] is True
            worker.join(timeout=5.0)
            assert not worker.is_alive()
            assert "error" not in result, result
            response = result["response"]
            assert response["ok"] is False
            assert response["error"]["code"] == "injection_suspended"
        finally:
            release.set()
            service.stop_serving()


def test_agent_service_stop_serving_cancels_inflight_propose(tmp_path: Path) -> None:
    runtime = tmp_path / "runtime"
    runtime.mkdir(mode=0o700)
    agent_sock = runtime / "agent.sock"
    request_started = threading.Event()
    release = threading.Event()

    def handler(method: str, path: str, _headers: dict[str, str], _body: bytes) -> HandlerResult:
        if method == "POST" and path == "/v1/chat/completions":
            request_started.set()
            release.wait(timeout=3.0)
            return 200, _chat_completion(json.dumps(_proposal_payload()))
        return 404, {"error": "not found"}

    with SyncUnixHTTPServer(handler) as llama:
        service = AgentService(
            agent_socket=agent_sock,
            control_socket=runtime / "control.sock",
            stop_socket=runtime / "skynet-stop.sock",
            model_socket=llama.path,
        )
        service.start()
        result: dict[str, Any] = {}

        def call_propose() -> None:
            try:
                result["response"] = send_agent_request(
                    agent_sock,
                    "agent.propose",
                    {
                        "instruction": "click",
                        "observation": {
                            "image_base64": base64.b64encode(_png_bytes(112, 112)).decode("ascii"),
                            "mime_type": "image/png",
                            "typed_target": JEDI_TYPED_TARGET,
                        },
                        "history": [],
                    },
                    timeout=10.0,
                )
            except Exception as exc:  # noqa: BLE001 - captured for the test thread
                result["error"] = exc

        worker = threading.Thread(target=call_propose, daemon=True)
        worker.start()
        assert request_started.wait(timeout=5.0)
        service.stop_serving()
        release.set()
        worker.join(timeout=5.0)
        assert not worker.is_alive()
        assert "error" not in result, result
        response = result["response"]
        assert response["ok"] is False
        assert response["error"]["code"] in {"model_cancelled", "injection_suspended"}
        assert llama.requests


# ---------------------------------------------------------------------------
# Systemd unit, scripts, and privacy invariants
# ---------------------------------------------------------------------------


def test_llama_server_unit_is_uds_only_and_network_isolated() -> None:
    unit = (ROOT / "config" / "llama-server.service").read_text(encoding="utf-8")
    for required in (
        "PrivateNetwork=yes",
        "IPAddressDeny=any",
        "RestrictAddressFamilies=AF_UNIX",
        "NoNewPrivileges=yes",
        "ProtectSystem=strict",
        "ProtectHome=read-only",
        "RuntimeDirectory=skynet",
        "RuntimeDirectoryMode=0700",
        "RuntimeDirectoryPreserve=yes",
        "Environment=SKYNET_MODELS_DIR=%h/.local/share/skynet/models",
        "ExecStart=%h/.local/bin/skynet-model-check --serve %h/.local/bin/llama-server",
        "--host %t/skynet/llama.sock",
        "--mmproj",
        "GUI-Owl-1.5-4B-Instruct.Q4_K_M.gguf",
        "GUI-Owl-1.5-4B-Instruct.mmproj-Q8_0.gguf",
        "-ngl 99",
        "-c 8192",
        "--image-max-tokens 704",
        "--image-min-tokens 4",
        "-np 1",
        "--no-webui",
    ):
        assert required in unit, f"missing llama-server.service setting: {required}"
    assert "--host 127.0.0.1" not in unit
    assert "8081" not in unit


def test_agent_unit_network_check_rejects_lost_private_network(tmp_path: Path) -> None:
    original = (ROOT / "config" / "llama-server.service").read_text(encoding="utf-8")
    assert "PrivateNetwork=yes" in original
    mutated = tmp_path / "llama-server.service"
    mutated.write_text(original.replace("PrivateNetwork=yes\n", ""), encoding="utf-8")
    env = os.environ.copy()
    env.pop("SKYNET_SESSION_MARKER", None)
    result = subprocess.run(
        [str(ROOT / "scripts" / "test-agent-unit-network"), "--unit", str(mutated)],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
        env=env,
    )
    assert result.returncode != 0
    assert "PrivateNetwork" in (result.stderr + result.stdout)


def test_model_scripts_are_executable_and_do_not_use_trust_remote_code() -> None:
    for name in (
        "fetch-model",
        "check-model",
        "start-model",
        "fetch-voice-model",
    ):
        path = ROOT / "scripts" / name
        assert path.exists(), f"missing script {name}"
        assert os.access(path, os.X_OK), f"script {name} is not executable"
        text = path.read_text(encoding="utf-8")
        assert "trust_remote_code" not in text
        assert "hf_hub_download" not in text
    for path in (
        ROOT / "agent" / "skynet_agent" / "models",
        ROOT / "config",
        ROOT / "scripts",
    ):
        for child in path.rglob("*"):
            if child.is_file() and child.suffix in {".py", ".lock", ".service", ""}:
                if child.name.endswith((".pyc",)):
                    continue
                try:
                    text = child.read_text(encoding="utf-8")
                except UnicodeDecodeError:
                    continue
                assert "trust_remote_code" not in text, f"forbidden reference in {child}"


def test_fetch_model_requires_explicit_action_and_does_not_download_by_default() -> None:
    result = subprocess.run(
        [str(ROOT / "scripts" / "fetch-model"), "--dry-run"],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
        cwd=ROOT,
    )
    assert result.returncode == 0, result.stderr
    assert "mradermacher/GUI-Owl-1.5-4B-Instruct-GGUF" in result.stdout
    assert "f77e8a457158e773d9f3135ff0cac5811878d3b7" in result.stdout
    assert "MIT" in result.stdout


def test_start_model_print_command_validates_and_pins_runtime(tmp_path: Path) -> None:
    weights = tmp_path / "Qwen3VL-4B-Instruct-Q4_K_M.gguf"
    mmproj = tmp_path / "mmproj-Qwen3VL-4B-Instruct-F16.gguf"
    weights.write_bytes(b"fixture-weights")
    mmproj.write_bytes(b"fixture-mmproj")
    lock = tmp_path / "models.lock"
    kwargs = valid_manifest_kwargs()
    kwargs["weights_sha256"] = hashlib.sha256(weights.read_bytes()).hexdigest()
    kwargs["mmproj_sha256"] = hashlib.sha256(mmproj.read_bytes()).hexdigest()
    kwargs["weights_size"] = weights.stat().st_size
    kwargs["mmproj_size"] = mmproj.stat().st_size
    lock.write_text(
        yaml.safe_dump({"version": 1, "default_model": "fixture", "models": {"fixture": kwargs}}),
        encoding="utf-8",
    )
    runtime = tmp_path / "llama-server"
    runtime.write_text(
        "#!/bin/sh\necho 'version: 0 (build 0, commit 7b923e60af99239b876f33c192b736623ab573cf)'\n",
        encoding="utf-8",
    )
    runtime.chmod(0o700)
    socket_path = tmp_path / "run" / "llama.sock"
    socket_path.parent.mkdir(mode=0o700)
    result = subprocess.run(
        [
            str(ROOT / "scripts" / "start-model"),
            "--manifest",
            str(lock),
            "--model",
            "fixture",
            "--models-dir",
            str(tmp_path),
            "--llama-server",
            str(runtime),
            "--socket",
            str(socket_path),
            "--print-command",
        ],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
        cwd=ROOT,
    )
    assert result.returncode == 0, f"stdout={result.stdout}\nstderr={result.stderr}"
    assert str(socket_path) in result.stdout
    assert "--mmproj" in result.stdout
    assert "-c 8192" in result.stdout

    dev_env = os.environ.copy()
    dev_env.pop("XDG_RUNTIME_DIR", None)
    dev_env.pop("SKYNET_LLAMA_SOCKET", None)
    dev_result = subprocess.run(
        [
            str(ROOT / "scripts" / "start-model"),
            "--manifest",
            str(lock),
            "--model",
            "fixture",
            "--models-dir",
            str(tmp_path),
            "--llama-server",
            str(runtime),
            "--dev-tcp",
            "--print-command",
        ],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
        cwd=ROOT,
        env=dev_env,
    )
    assert dev_result.returncode == 0, f"stdout={dev_result.stdout}\nstderr={dev_result.stderr}"
    assert "127.0.0.1" in dev_result.stdout and "8081" in dev_result.stdout


def test_fetch_model_requires_pinned_sizes_before_download(tmp_path: Path) -> None:
    kwargs = valid_manifest_kwargs()
    kwargs.pop("weights_size")
    kwargs.pop("mmproj_size")
    lock = tmp_path / "models.lock"
    lock.write_text(
        yaml.safe_dump({"version": 1, "default_model": "fixture", "models": {"fixture": kwargs}}),
        encoding="utf-8",
    )
    models_dir = tmp_path / "models"
    result = subprocess.run(
        [
            str(ROOT / "scripts" / "fetch-model"),
            "--manifest",
            str(lock),
            "--model",
            "fixture",
            "--models-dir",
            str(models_dir),
            "--yes",
        ],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
        cwd=ROOT,
    )
    assert result.returncode == 1
    assert "size" in result.stderr.lower()
    assert not models_dir.exists()


@pytest.mark.asyncio
async def test_jedi_propose_plan_maps_native_action_sequence() -> None:
    async def handler(
        _method: str, _path: str, _headers: dict[str, str], _body: bytes
    ) -> HandlerResult:
        content = "".join(
            [
                _jedi_tool_call("left_click", (28, 84)),
                _raw_tool_call(
                    {
                        "name": "computer_use",
                        "arguments": {"action": "type", "text": "Quarterly update"},
                    }
                ),
                _raw_tool_call(
                    {
                        "name": "computer_use",
                        "arguments": {"action": "key", "keys": ["ctrl", "a"]},
                    }
                ),
                _raw_tool_call(
                    {
                        "name": "computer_use",
                        "arguments": {"action": "scroll", "pixels": 100},
                    }
                ),
                _raw_tool_call(
                    {
                        "name": "computer_use",
                        "arguments": {"action": "left_click_drag", "coordinate": [84, 84]},
                    }
                ),
            ]
        )
        return 200, _chat_completion(content)

    async with AsyncUnixHTTPServer(handler) as server:
        client = VLMClient(
            server.path,
            model="Jedi-3B-1080p",
            prompt_convention="jedi-3b-1080p",
            timeout=5.0,
        )
        plan = await client.propose_plan(
            observation=_jedi_observation(image=_png_bytes(112, 112)),
            instruction="complete the form",
            history=[],
            schema=SCHEMA,
        )
        assert [proposal.action for proposal in plan] == [
            "click",
            "type",
            "key",
            "scroll",
            "drag",
        ]
        assert plan[0].target == Target.model_validate(JEDI_TYPED_TARGET)
        assert plan[0].x == 0.25 and plan[0].y == 0.75
        assert plan[1].text == "Quarterly update"
        assert plan[2].keys == ["ctrl", "a"]
        assert plan[3].x == 0.25 and plan[3].y == 0.75
        assert plan[3].dy is not None and -15 <= plan[3].dy < 0
        assert plan[4].from_ is not None and plan[4].to is not None
        assert plan[4].from_.x == 0.25 and plan[4].from_.y == 0.75
        assert plan[4].to.x == 0.75 and plan[4].to.y == 0.75
        assert plan[4].duration_ms is not None and plan[4].duration_ms > 0
        assert len(server.requests) == 1
        body = json.loads(server.requests[0]["body"])
        system_text = body["messages"][0]["content"]
        user_text = body["messages"][1]["content"][1]["text"]
        assert "ordered sequence" in system_text.lower()
        assert "exactly one computer_use tool call" not in system_text.lower()
        assert "output rules" not in user_text.lower()
        assert body["max_tokens"] <= MAX_OUTPUT_TOKENS
        assert body["grammar"] == jedi_tool_call_grammar(
            plan=True, max_actions=8, require_drag_start=True
        )
        assert "response_format" not in body


@pytest.mark.asyncio
async def test_jedi_pointer_persists_across_proposals_for_scroll_and_drag() -> None:
    contents = [
        _jedi_tool_call("mouse_move", (28, 84)),
        _raw_tool_call(
            {
                "name": "computer_use",
                "arguments": {"action": "scroll", "pixels": -5},
            }
        ),
        _raw_tool_call(
            {
                "name": "computer_use",
                "arguments": {"action": "left_click_drag", "coordinate": [84, 84]},
            }
        ),
    ]

    async def handler(
        _method: str, _path: str, _headers: dict[str, str], _body: bytes
    ) -> HandlerResult:
        return 200, _chat_completion(contents.pop(0))

    async with AsyncUnixHTTPServer(handler) as server:
        client = VLMClient(
            server.path,
            model="Jedi-3B-1080p",
            prompt_convention="jedi-3b-1080p",
            timeout=5.0,
        )
        observation = _jedi_observation(image=_png_bytes(112, 112))
        moved = await client.propose(
            observation=observation,
            instruction="move to the list",
            history=[],
            schema=SCHEMA,
        )
        client.commit_jedi_state()
        assert moved.action == "move"
        assert moved.x == 0.25 and moved.y == 0.75

        scrolled = await client.propose(
            observation=observation,
            instruction="scroll the list",
            history=[],
            schema=SCHEMA,
        )
        client.commit_jedi_state()
        assert scrolled.action == "scroll"
        assert scrolled.x == 0.25 and scrolled.y == 0.75
        assert scrolled.dy is not None and scrolled.dy > 0

        dragged = await client.propose(
            observation=observation,
            instruction="drag from the list",
            history=[],
            schema=SCHEMA,
        )
        client.commit_jedi_state()
        assert dragged.action == "drag"
        assert dragged.from_ is not None
        assert dragged.from_.x == 0.25 and dragged.from_.y == 0.75
        assert dragged.to is not None and dragged.to.x == 0.75 and dragged.to.y == 0.75


@pytest.mark.asyncio
async def test_qwen_rejects_zero_delta_scroll_before_daemon() -> None:
    payload = _proposal_payload()
    payload["action"] = "scroll"
    payload["x"] = 0.5
    payload["y"] = 0.5
    payload["dx"] = 0.0
    payload["dy"] = 0.0
    for key in ("button", "count"):
        payload.pop(key, None)

    async def handler(
        _method: str, _path: str, _headers: dict[str, str], _body: bytes
    ) -> HandlerResult:
        return 200, _chat_completion(json.dumps(payload))

    async with AsyncUnixHTTPServer(handler) as server:
        client = VLMClient(
            server.path,
            model="Qwen3-VL-4B-Instruct",
            prompt_convention="qwen3-vl",
            timeout=5.0,
        )
        with pytest.raises(ModelResponseError, match="scroll"):
            await client.propose(
                observation=_jedi_observation(image=_png_bytes(64, 64)),
                instruction="scroll down",
                history=[],
                schema=SCHEMA,
            )


def test_prompt_uses_general_guidance_without_hardcoded_slider_math() -> None:
    from skynet_agent.models.prompts import jedi_system_prompt, provenance_user_prompt

    prompt = jedi_system_prompt(980, 532, plan_mode=True, max_actions=2)
    lowered = prompt.lower()
    assert "input area" in lowered
    assert "scroll" in lowered
    assert "slider" in lowered
    assert "x=686" not in lowered
    assert "marks 50%" not in lowered
    assert "blue focus border" not in lowered
    assert "white input box" not in lowered
    assert "already succeeded" not in lowered
    continued = provenance_user_prompt(
        metadata={},
        history=[{"action": {"action": "click"}, "verification": "mismatch"}],
        instruction="type hello",
    )
    continued_lower = continued.lower()
    assert "[continuation]" in continued_lower
    assert "do not repeat" in continued_lower
    assert "already succeeded" not in continued_lower


@pytest.mark.asyncio
async def test_jedi_request_includes_truthful_continuation_with_history() -> None:
    captured: list[bytes] = []

    async def handler(
        _method: str, _path: str, _headers: dict[str, str], body: bytes
    ) -> HandlerResult:
        captured.append(body)
        return 200, _chat_completion(_jedi_tool_call("left_click", (28, 84)))

    async with AsyncUnixHTTPServer(handler) as server:
        client = VLMClient(server.path, timeout=5.0)
        await client.propose(
            observation=_jedi_observation(image=_png_bytes(112, 112)),
            instruction="click the next field",
            history=[
                {
                    "action": {"id": "a1", "action": "click", "target_seq": 1},
                    "result": {"decision": "allow", "executed": True},
                    "verification": "mismatch",
                }
            ],
            schema=SCHEMA,
        )
    user_text = json.loads(captured[0])["messages"][1]["content"][1]["text"]
    assert "[continuation]" in user_text
    assert "already succeeded" not in user_text.lower()


@pytest.mark.asyncio
async def test_jedi_pointer_reset_clears_remembered_position() -> None:
    contents = [
        _jedi_tool_call("mouse_move", (28, 84)),
        _raw_tool_call(
            {
                "name": "computer_use",
                "arguments": {"action": "scroll", "pixels": -5},
            }
        ),
    ]

    async def handler(
        _method: str, _path: str, _headers: dict[str, str], _body: bytes
    ) -> HandlerResult:
        return 200, _chat_completion(contents.pop(0))

    async with AsyncUnixHTTPServer(handler) as server:
        client = VLMClient(
            server.path,
            model="Jedi-3B-1080p",
            prompt_convention="jedi-3b-1080p",
            timeout=5.0,
        )
        observation = _jedi_observation(image=_png_bytes(112, 112))
        await client.propose(
            observation=observation,
            instruction="move to list",
            history=[],
            schema=SCHEMA,
        )
        client.commit_jedi_state()
        client.reset_jedi_pointer()
        with pytest.raises(ModelResponseError, match="coordinate or prior pointer"):
            await client.propose(
                observation=observation,
                instruction="scroll without coordinate",
                history=[],
                schema=SCHEMA,
            )


@pytest.mark.asyncio
async def test_model_metadata_omits_bulky_compositor_context() -> None:
    captured: list[bytes] = []

    async def handler(
        _method: str, _path: str, _headers: dict[str, str], body: bytes
    ) -> HandlerResult:
        captured.append(body)
        return 200, _chat_completion(_jedi_tool_call("left_click", (28, 84)))

    async with AsyncUnixHTTPServer(handler) as server:
        client = VLMClient(server.path, timeout=5.0)
        observation = _jedi_observation(image=_png_bytes(112, 112)) | {
            "context": {
                "app": "fixture",
                "note": "untrusted metadata",
                "active": {"title": "ACTIVE_CONTEXT_MARKER"},
                "clients": [{"title": "CLIENT_CONTEXT_MARKER"}],
                "monitors": [{"name": "MONITOR_CONTEXT_MARKER"}],
                "observation": {
                    "seq": 1,
                    "target": {
                        "kind": "window",
                        "address": "0xabc",
                        "observation_seq": 1,
                    },
                },
            }
        }
        await client.propose(
            observation=observation,
            instruction="click the filter button",
            history=[],
            schema=SCHEMA,
        )
    body = json.loads(captured[0])
    user_text = body["messages"][1]["content"][1]["text"]
    assert "ACTIVE_CONTEXT_MARKER" not in user_text
    assert "CLIENT_CONTEXT_MARKER" not in user_text
    assert "MONITOR_CONTEXT_MARKER" not in user_text
    assert "fixture" in user_text
    assert "untrusted metadata" in user_text
    assert '"typed_target"' in user_text


@pytest.mark.asyncio
async def test_jedi_propose_plan_grammar_bounds_max_actions() -> None:
    async def handler(
        _method: str, _path: str, _headers: dict[str, str], _body: bytes
    ) -> HandlerResult:
        return 200, _chat_completion(_jedi_tool_call("left_click", (28, 84)))

    async with AsyncUnixHTTPServer(handler) as server:
        client = VLMClient(
            server.path,
            model="Jedi-3B-1080p",
            prompt_convention="jedi-3b-1080p",
            timeout=5.0,
        )
        plan = await client.propose_plan(
            observation=_jedi_observation(image=_png_bytes(112, 112)),
            instruction="click the filter button",
            history=[],
            schema=SCHEMA,
            max_actions=3,
        )
        assert len(plan) == 1
        body = json.loads(server.requests[0]["body"])
        assert "tool-call{1,3}" in body["grammar"]
        assert body["grammar"] == jedi_tool_call_grammar(
            plan=True, max_actions=3, require_drag_start=True
        )


@pytest.mark.asyncio
async def test_jedi_plan_supports_native_middle_click_scroll_aliases_wait_and_terminate() -> None:
    content = "".join(
        [
            _jedi_tool_call("mouse_move", (14, 42)),
            _jedi_tool_call("middle_click", (14, 42)),
            _raw_tool_call(
                {"name": "computer_use", "arguments": {"action": "scroll", "pixels": -100}}
            ),
            _raw_tool_call(
                {"name": "computer_use", "arguments": {"action": "hscroll", "pixels": 3}}
            ),
            _raw_tool_call({"name": "computer_use", "arguments": {"action": "wait", "time": 0.25}}),
            _raw_tool_call(
                {
                    "name": "computer_use",
                    "arguments": {"action": "terminate", "status": "success"},
                }
            ),
        ]
    )

    async def handler(
        _method: str, _path: str, _headers: dict[str, str], _body: bytes
    ) -> HandlerResult:
        return 200, _chat_completion(content)

    async with AsyncUnixHTTPServer(handler) as server:
        client = VLMClient(server.path, timeout=5.0)
        plan = await client.propose_plan(
            observation=_jedi_observation(image=_png_bytes(112, 112)),
            instruction="scroll and interact",
            history=[],
            schema=SCHEMA,
        )
        assert [proposal.action for proposal in plan] == [
            "move",
            "click",
            "scroll",
            "scroll",
            "wait",
        ]
        assert plan[1].button == "middle" and plan[1].count == 1
        assert plan[2].dx == 0.0 and plan[2].dy is not None and 0 < plan[2].dy <= 15
        assert plan[3].dy == 0.0 and plan[3].dx is not None and plan[3].dx > 0
        assert plan[4].ms == 250


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "content",
    [
        "",
        "plain prose with no tool calls",
        _raw_tool_call(
            {
                "name": "computer_use",
                "arguments": {"action": "terminate", "status": "success"},
            }
        ),
        _jedi_tool_call()
        + _raw_tool_call(
            {
                "name": "computer_use",
                "arguments": {"action": "left_click", "coordinate": [1, 2], "extra": True},
            }
        ),
        _raw_tool_call({"name": "computer_use", "arguments": {"action": "type", "text": ""}}),
        _raw_tool_call({"name": "computer_use", "arguments": {"action": "key", "keys": []}}),
        _raw_tool_call({"name": "computer_use", "arguments": {"action": "scroll", "pixels": 0}}),
        _raw_tool_call({"name": "computer_use", "arguments": {"action": "wait", "time": 9}}),
        _raw_tool_call(
            {"name": "computer_use", "arguments": {"action": "terminate", "status": "nope"}}
        ),
        _raw_tool_call(
            {
                "name": "computer_use",
                "arguments": {"action": "left_click_drag", "coordinate": [1, 2]},
            }
        ),
        "".join([_jedi_tool_call()] * 9),
    ],
)
async def test_jedi_propose_plan_rejects_malformed_or_unbounded_plans(content: str) -> None:
    async def handler(
        _method: str, _path: str, _headers: dict[str, str], _body: bytes
    ) -> HandlerResult:
        return 200, _chat_completion(content)

    async with AsyncUnixHTTPServer(handler) as server:
        client = VLMClient(server.path, timeout=5.0)
        with pytest.raises(ModelResponseError):
            await client.propose_plan(
                observation=_jedi_observation(image=_png_bytes(112, 112)),
                instruction="complete the form",
                history=[],
                schema=SCHEMA,
            )


@pytest.mark.asyncio
async def test_jedi_scroll_polarity_and_explicit_null_coordinate() -> None:
    content = "".join(
        [
            _raw_tool_call(
                {
                    "name": "computer_use",
                    "arguments": {
                        "action": "scroll",
                        "pixels": -12,
                        "coordinate": [56, 56],
                    },
                }
            ),
            _raw_tool_call(
                {
                    "name": "computer_use",
                    "arguments": {"action": "scroll", "pixels": 12},
                }
            ),
        ]
    )

    async def handler(
        _method: str, _path: str, _headers: dict[str, str], _body: bytes
    ) -> HandlerResult:
        return 200, _chat_completion(content)

    async with AsyncUnixHTTPServer(handler) as server:
        client = VLMClient(server.path, timeout=5.0)
        plan = await client.propose_plan(
            observation=_jedi_observation(image=_png_bytes(112, 112)),
            instruction="scroll down then up",
            history=[],
            schema=SCHEMA,
        )
        # Positive Jedi pixels mean scroll up -> negative Wayland dy;
        # negative Jedi pixels mean scroll down -> positive Wayland dy.
        assert plan[0].dy is not None and plan[0].dy > 0
        assert plan[1].dy is not None and plan[1].dy < 0

    async def null_coord_handler(
        _method: str, _path: str, _headers: dict[str, str], _body: bytes
    ) -> HandlerResult:
        bad = _raw_tool_call(
            {
                "name": "computer_use",
                "arguments": {"action": "scroll", "pixels": -5, "coordinate": None},
            }
        )
        return 200, _chat_completion(bad)

    async with AsyncUnixHTTPServer(null_coord_handler) as server:
        client = VLMClient(server.path, timeout=5.0)
        with pytest.raises(ModelResponseError):
            await client.propose_plan(
                observation=_jedi_observation(image=_png_bytes(112, 112)),
                instruction="scroll",
                history=[],
                schema=SCHEMA,
            )


@pytest.mark.asyncio
async def test_jedi_drag_start_coordinate_and_rejects_ambiguous_start() -> None:
    good = _raw_tool_call(
        {
            "name": "computer_use",
            "arguments": {
                "action": "left_click_drag",
                "start_coordinate": [28, 56],
                "coordinate": [84, 56],
            },
        }
    )

    async def good_handler(
        _method: str, _path: str, _headers: dict[str, str], _body: bytes
    ) -> HandlerResult:
        return 200, _chat_completion(good)

    async with AsyncUnixHTTPServer(good_handler) as server:
        client = VLMClient(
            server.path,
            model="Jedi-3B-1080p",
            prompt_convention="jedi-3b-1080p",
            timeout=5.0,
        )
        plan = await client.propose_plan(
            observation=_jedi_observation(image=_png_bytes(112, 112)),
            instruction="drag slider",
            history=[],
            schema=SCHEMA,
        )
        assert len(plan) == 1
        assert plan[0].action == "drag"
        assert plan[0].from_ is not None and plan[0].to is not None
        assert plan[0].from_.x == 0.25 and plan[0].to.x == 0.75

    ambiguous = _raw_tool_call(
        {
            "name": "computer_use",
            "arguments": {
                "action": "left_click_drag",
                "start_coordinate": [28, 56],
                "from_coordinate": [14, 56],
                "coordinate": [84, 56],
            },
        }
    )

    async def bad_handler(
        _method: str, _path: str, _headers: dict[str, str], _body: bytes
    ) -> HandlerResult:
        return 200, _chat_completion(ambiguous)

    async with AsyncUnixHTTPServer(bad_handler) as server:
        client = VLMClient(server.path, timeout=5.0)
        with pytest.raises(ModelResponseError):
            await client.propose_plan(
                observation=_jedi_observation(image=_png_bytes(112, 112)),
                instruction="drag slider",
                history=[],
                schema=SCHEMA,
            )


@pytest.mark.asyncio
async def test_qwen_propose_plan_respects_max_output_tokens() -> None:
    async def handler(
        _method: str, _path: str, _headers: dict[str, str], _body: bytes
    ) -> HandlerResult:
        return 200, _chat_completion(json.dumps(_proposal_payload()))

    async with AsyncUnixHTTPServer(handler) as server:
        client = VLMClient(
            server.path,
            model="Qwen3-VL-4B-Instruct",
            prompt_convention="qwen3-vl",
            timeout=5.0,
        )
        plan = await client.propose_plan(
            observation={"image": _png_bytes(64, 64), "mime_type": "image/png"},
            instruction="click filter",
            history=[],
            schema=SCHEMA,
        )
        assert len(plan) == 1
        body = json.loads(server.requests[0]["body"])
        assert body["max_tokens"] <= MAX_OUTPUT_TOKENS
        assert body["grammar"] == compact_json_schema_grammar(SCHEMA)
        assert "response_format" not in body


def test_jedi_tool_descriptions_match_parser_properties() -> None:
    tool = json.loads(jedi_tool_descriptions(1260, 784))
    params = tool["function"]["parameters"]
    props = params["properties"]
    assert set(props) == {
        "action",
        "keys",
        "text",
        "coordinate",
        "start_coordinate",
        "pixels",
        "time",
        "status",
    }
    assert params["required"] == ["action"]
    for action_name in props["action"]["enum"]:
        assert f"`{action_name}`" in props["action"]["description"]


@pytest.mark.asyncio
async def test_qwen_puts_image_before_text_sets_cache_prompt_and_focus_rule() -> None:
    async def handler(
        _method: str, _path: str, _headers: dict[str, str], _body: bytes
    ) -> HandlerResult:
        return 200, _chat_completion(json.dumps(_proposal_payload()))

    async with AsyncUnixHTTPServer(handler) as server:
        client = VLMClient(
            server.path,
            model="Qwen3-VL-4B-Instruct",
            prompt_convention="qwen3-vl",
            timeout=5.0,
        )
        await client.propose(
            observation={"image": _png_bytes(64, 64), "mime_type": "image/png"},
            instruction="type body text",
            history=[],
            schema=SCHEMA,
        )
        body = json.loads(server.requests[0]["body"])
        assert body["cache_prompt"] is True
        user_content = body["messages"][1]["content"]
        assert user_content[0]["type"] == "image_url"
        assert user_content[1]["type"] == "text"
        system_prompt = body["messages"][0]["content"]
        assert "f=focused" in system_prompt
        assert "click" in system_prompt.lower()


@pytest.mark.asyncio
async def test_jedi_plan_prompt_interpolates_max_actions_and_filters_status_hint() -> None:
    async def handler(
        _method: str, _path: str, _headers: dict[str, str], _body: bytes
    ) -> HandlerResult:
        return 200, _chat_completion(_jedi_tool_call("left_click", (28, 28)))

    async with AsyncUnixHTTPServer(handler) as server:
        client = VLMClient(server.path, timeout=5.0)
        await client.propose_plan(
            observation=_jedi_observation(image=_png_bytes(112, 112)),
            instruction="click",
            history=[
                {
                    "action": {"id": "a1", "action": "click", "target_seq": 1, "effect": "unknown"},
                    "result": {"decision": "confirm", "executed": True},
                    "verification": "mismatch",
                    "status_hint": "no_state_change",
                    "reason": "SECRET LEAK MUST BE DROPPED",
                },
                {
                    "action": {"id": "a2", "action": "click", "target_seq": 2, "effect": "unknown"},
                    "result": {"decision": "confirm", "executed": True},
                    "verification": "mismatch",
                    "status_hint": "arbitrary_untrusted_text",
                },
            ],
            schema=SCHEMA,
            max_actions=3,
        )
        body = json.loads(server.requests[0]["body"])
        assert body["cache_prompt"] is True
        system_prompt = body["messages"][0]["content"]
        assert "1 to 3" in system_prompt
        user_text = body["messages"][1]["content"][1]["text"]
        assert '"status_hint":"no_state_change"' in user_text
        assert "arbitrary_untrusted_text" not in user_text
        assert "SECRET LEAK MUST BE DROPPED" not in user_text


@pytest.mark.asyncio
async def test_gui_owl_prompt_convention_uses_1000x1000_coordinate_space() -> None:
    captured: list[bytes] = []

    async def handler(
        _method: str, _path: str, _headers: dict[str, str], body: bytes
    ) -> HandlerResult:
        captured.append(body)
        return 200, _chat_completion(_jedi_tool_call("left_click", (500, 250)))

    async with AsyncUnixHTTPServer(handler) as server:
        client = VLMClient(
            server.path,
            model="gui-owl-1.5-2b-instruct",
            prompt_convention="gui-owl-1.5",
            timeout=5.0,
        )
        proposal = await client.propose(
            observation=_jedi_observation(image=_png_bytes(800, 600)),
            instruction="click center",
            history=[],
            schema=SCHEMA,
        )
    system_text = json.loads(captured[0])["messages"][0]["content"]
    assert "1000x1000" in system_text
    assert proposal.action == "click"
    assert proposal.x == pytest.approx(0.5)
    assert proposal.y == pytest.approx(0.25)


@pytest.mark.asyncio
async def test_gui_owl_simple_button_plan_uses_one_tool_call_then_full_retry() -> None:
    captured: list[bytes] = []

    async def handler(
        _method: str, _path: str, _headers: dict[str, str], body: bytes
    ) -> HandlerResult:
        captured.append(body)
        call = _jedi_tool_call("left_click", (460, 660))
        return 200, _chat_completion(call if len(captured) < 4 else call + "\n" + call)

    async with AsyncUnixHTTPServer(handler) as server:
        client = VLMClient(server.path, prompt_convention="gui-owl-1.5")
        plan = await client.propose_plan(
            observation=_jedi_observation(image=_png_bytes(800, 600)),
            instruction="Click the Compose button.",
            history=[],
            schema=SCHEMA,
        )
        await client.propose_plan(
            observation=_jedi_observation(image=_png_bytes(800, 600)),
            instruction="Click the Compose button.",
            history=[{"event": "stale_observation"}],
            schema=SCHEMA,
        )
        await client.propose_plan(
            observation=_jedi_observation(image=_png_bytes(800, 600)),
            instruction="Click the Compose button, then enter a subject.",
            history=[],
            schema=SCHEMA,
        )
        with pytest.raises(ModelResponseError, match="exactly one <tool_call>"):
            await client.propose_plan(
                observation=_jedi_observation(image=_png_bytes(800, 600)),
                instruction="Click the Compose button.",
                history=[],
                schema=SCHEMA,
            )

    request = json.loads(captured[0])
    assert "action-line" not in request["grammar"]
    assert "tool-call{1,1}" in request["grammar"]
    assert "Action:" not in request["messages"][0]["content"]
    assert all("action-line" in json.loads(body)["grammar"] for body in captured[1:3])
    assert len(plan) == 1
    assert plan[0].action == "click"
    assert plan[0].x == pytest.approx(0.46)
    assert plan[0].y == pytest.approx(0.66)


@pytest.mark.asyncio
async def test_gui_owl_action_line_is_parsed_and_replayed_with_grid_coords() -> None:
    captured: list[bytes] = []

    async def handler(
        _method: str, _path: str, _headers: dict[str, str], body: bytes
    ) -> HandlerResult:
        captured.append(body)
        return (
            200,
            _chat_completion(
                "Action: Click the Compose button.\n" + _jedi_tool_call("left_click", (46, 66))
            ),
        )

    async with AsyncUnixHTTPServer(handler) as server:
        client = VLMClient(
            server.path,
            model="gui-owl-1.5-2b-instruct",
            prompt_convention="gui-owl-1.5",
            timeout=5.0,
        )
        obs = _jedi_observation(image=_png_bytes(800, 600))
        await client.propose(observation=obs, instruction="draft email", history=[], schema=SCHEMA)
        client.commit_jedi_state()
        await client.propose(
            observation=obs,
            instruction="draft email",
            history=[
                {
                    "action": {
                        "id": "jedi-uuid-noise",
                        "action": "click",
                        "target_seq": 1,
                        "effect": "unknown",
                        "x": 0.046,
                        "y": 0.066,
                    },
                    "result": {"decision": "allow", "executed": True},
                    "verification": "in_progress",
                }
            ],
            schema=SCHEMA,
        )
    req2 = json.loads(captured[1])
    assert "action-line" in req2["grammar"]
    user2 = req2["messages"][1]["content"][1]["text"]
    assert '"coordinate":[46,66]' in user2
    assert "jedi-uuid-noise" not in user2
    assert "Step 1: Click the Compose button." in user2


def test_jedi_drag_prefix_includes_comma_and_can_require_start() -> None:
    from skynet_agent.models.gbnf import jedi_tool_call_grammar

    grammar = jedi_tool_call_grammar(plan=True, max_actions=6, require_drag_start=True)
    drag_line = next(line for line in grammar.splitlines() if line.startswith("drag-args ::= "))
    assert 'drag-prefix ws "," ws' in drag_line
    assert ")?" not in drag_line


def test_default_model_id_rejects_missing_invalid_or_unknown(tmp_path: Path) -> None:
    base_entry = {
        "repo": "Qwen/Qwen3-VL-4B-Instruct-GGUF",
        "revision": "1cd86afb9a95c410a6038ab3b40d8b578c892266",
        "weights_file": "Qwen3VL-4B-Instruct-Q4_K_M.gguf",
        "weights_sha256": "6" * 64,
        "mmproj_file": "mmproj-Qwen3VL-4B-Instruct-F16.gguf",
        "mmproj_sha256": "2" * 64,
        "license": "Apache-2.0",
        "runtime_version": "v1.2.0@7b923e60af99239b876f33c192b736623ab573cf",
    }
    for label, extra in (
        ("missing", {}),
        ("empty", {"default_model": ""}),
        ("non-string", {"default_model": 123}),
        ("unknown", {"default_model": "not-pinned"}),
    ):
        lock = tmp_path / f"{label}.lock"
        doc: dict[str, Any] = {"version": 1, "models": {"qwen": base_entry}}
        doc.update(extra)
        lock.write_text(json.dumps(doc), encoding="utf-8")
        with pytest.raises(ModelManifestError):
            default_model_id(lock)


def test_resolve_models_lock_and_gui_owl_defaults(tmp_path: Path, monkeypatch: Any) -> None:
    from skynet_agent.models.base import ModelManifest, resolve_models_lock
    from skynet_agent.models.llama import DEFAULT_MODEL_NAME, DEFAULT_PROMPT_CONVENTION

    custom = tmp_path / "models.lock"
    custom.write_text("version: 1\n", encoding="utf-8")
    monkeypatch.setenv("SKYNET_MODELS_LOCK", str(custom))
    assert resolve_models_lock() == custom

    monkeypatch.setenv("SKYNET_MODELS_LOCK", str(tmp_path / "missing.lock"))
    with pytest.raises(FileNotFoundError, match="models.lock"):
        resolve_models_lock()

    monkeypatch.delenv("SKYNET_MODELS_LOCK", raising=False)
    assert resolve_models_lock() == MODELS_LOCK

    manifest = ModelManifest(
        repo="mradermacher/GUI-Owl-1.5-4B-Instruct-GGUF",
        revision="f" * 40,
        weights_file="model.gguf",
        weights_sha256="a" * 64,
        mmproj_file="mmproj.gguf",
        mmproj_sha256="b" * 64,
        license="MIT",
        runtime_version="v1.2.0@7b923e60af99239b876f33c192b736623ab573cf",
    )
    assert manifest.prompt_convention == "gui-owl-1.5"
    assert DEFAULT_MODEL_NAME == "GUI-Owl-1.5-4B-Instruct"
    assert DEFAULT_PROMPT_CONVENTION == "gui-owl-1.5"


@pytest.mark.asyncio
async def test_vlm_client_defers_pointer_and_owl_history_until_commit_and_redacts() -> None:
    from skynet_agent.models.prompts import MAX_PROMPT_BYTES

    captured: list[bytes] = []
    secret_line = "Action: Type Bearer eyJhbGciOiJIUzI1NiJ9.secret123 into token box."
    contents = [
        secret_line + "\n" + _jedi_tool_call("mouse_move", (200, 400)),
        "Action: Click submit.\n"
        + _raw_tool_call({"name": "computer_use", "arguments": {"action": "scroll", "pixels": -5}}),
    ]
    call_idx = 0

    async def handler(
        _method: str, _path: str, _headers: dict[str, str], body: bytes
    ) -> HandlerResult:
        nonlocal call_idx
        captured.append(body)
        reply = contents[min(call_idx, len(contents) - 1)]
        call_idx += 1
        return 200, _chat_completion(reply)

    async with AsyncUnixHTTPServer(handler) as server:
        client = VLMClient(
            server.path,
            model="GUI-Owl-1.5-4B-Instruct",
            prompt_convention="gui-owl-1.5",
            timeout=5.0,
        )
        obs = _jedi_observation(image=_png_bytes(800, 600))
        await client.propose(observation=obs, instruction="step one", history=[], schema=SCHEMA)
        # Before commit, neither pointer nor action-line history is mutated.
        assert client._owl_action_history == {}
        assert client._jedi_pointer is None
        with pytest.raises(ModelResponseError, match="coordinate or prior pointer"):
            await client.propose(
                observation=obs,
                instruction="scroll without committed pointer",
                history=[],
                schema=SCHEMA,
            )

        # Now run a proposal and explicitly commit after execution succeeds.
        call_idx = 0
        await client.propose(observation=obs, instruction="step one", history=[], schema=SCHEMA)
        client.commit_jedi_state()
        key = ("window", JEDI_TYPED_TARGET["address"], JEDI_TYPED_TARGET.get("connector"))
        assert key in client._owl_action_history
        stored = client._owl_action_history[key]
        assert len(stored) == 1
        assert "secret123" not in stored[0]
        assert "<redacted-secret>" in stored[0]

        # Calling commit repeatedly caps history to 8 entries.
        for i in range(12):
            client.commit_jedi_state(
                target=Target.model_validate(JEDI_TYPED_TARGET),
                action_line=f"entry-{i}",
            )
        assert len(client._owl_action_history[key]) == 8
        assert client._owl_action_history[key][-1] == "entry-11"

        # Oversized prompt after appending previous actions raises ModelRequestError.
        client._owl_action_history[key] = ["x" * (MAX_PROMPT_BYTES // 2)] * 3
        with pytest.raises(ModelRequestError, match="prompt exceeds"):
            await client.propose(
                observation=obs,
                instruction="next",
                history=[
                    {
                        "action": {"id": "a1", "action": "wait"},
                        "result": {},
                        "verification": "in_progress",
                    }
                ],
                schema=SCHEMA,
            )


def test_service_model_clients_share_transport_admission(monkeypatch, tmp_path: Path) -> None:
    """Hold the first request in its transport and attempt a second model invocation."""
    first_entered = threading.Event()
    second_entered = threading.Event()
    release = threading.Event()
    lock = threading.Lock()
    calls = 0

    async def request(_client, _payload):
        nonlocal calls
        with lock:
            calls += 1
            (first_entered if calls == 1 else second_entered).set()
        while not release.is_set():
            await asyncio.sleep(0.001)
        return 200, json.dumps(_chat_completion(_jedi_tool_call())).encode()

    monkeypatch.setattr(VLMClient, "_request_bounded", request)
    service = AgentService(
        agent_socket=tmp_path / "agent.sock", model_socket=tmp_path / "model.sock"
    )
    proposal = {
        "instruction": "click",
        "observation": {
            "image_base64": base64.b64encode(_png_bytes(112, 112)).decode("ascii"),
            "mime_type": "image/png",
            "typed_target": JEDI_TYPED_TARGET,
        },
        "history": [],
    }
    # One IPC proposal and one foreground client from the session's factory.
    from concurrent.futures import ThreadPoolExecutor

    def foreground():
        client = service._make_vlm_client()
        return asyncio.run(
            client.propose_plan(
                {
                    "image": _png_bytes(112, 112),
                    "mime_type": "image/png",
                    "typed_target": JEDI_TYPED_TARGET,
                },
                "click",
                [],
                SCHEMA,
            )
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(service.dispatch, "p", "agent.propose", proposal)
        try:
            assert first_entered.wait(2)
            other = pool.submit(foreground)
            assert not second_entered.wait(0.3), "parallel inference reached the model transport"
        finally:
            release.set()
        assert first.result(3)["ok"]
        assert other.result(3)
        assert second_entered.is_set()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "content",
    [
        '{"intent":"screen_question"}',
        '{"intent":"how_to"}',
        '{"intent":"teaching"}',
        '{"intent":[]}',
        '{"intent":"run_command"}',
        '{"intent":"conversation","instruction":"click Save"}',
        '{"intent":"conversation","intent":"desktop_action"}',
        '[["intent","screen_question"]]',
        "uncertain",
    ],
)
async def test_semantic_intent_completion_validates_closed_schema(content: str) -> None:
    def handler(method, path, headers, body):
        payload = json.loads(body)
        assert method == "POST" and path == "/v1/chat/completions"
        assert payload["stream"] is False and "tools" not in payload
        assert "grammar" in payload and payload["max_tokens"] <= 32
        assert json.loads(payload["messages"][1]["content"]) == {
            "current_message": "What does this mean?",
            "earlier_user_messages": ["I see an error"],
        }
        return 200, json.dumps({"choices": [{"message": {"content": content}}]}).encode()

    with SyncUnixHTTPServer(handler) as server:
        client = VLMClient(server.path)
        expected = {
            '{"intent":"screen_question"}': "screen_question",
            '{"intent":"how_to"}': "teaching",
        }.get(content)
        if expected is not None:
            assert (
                await client.classify_intent(
                    "What does this mean?", ["I see an error"], asyncio.Event()
                )
                == expected
            )
        else:
            with pytest.raises(ModelResponseError, match="invalid semantic intent"):
                await client.classify_intent(
                    "What does this mean?", ["I see an error"], asyncio.Event()
                )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("content", "expected"),
    [
        (
            '{"steps":["switch to workspace 2","focus firefox"]}',
            ["switch to workspace 2", "focus firefox"],
        ),
        ('{"steps":[]}', []),
        ('{"steps":[{"instruction":"focus firefox"}]}', None),
        ('{"steps":["focus firefox"],"steps":[]}', None),
        ('{"steps":[],"action":"click"}', None),
        (json.dumps({"steps": ["focus firefox"] * 9}), None),
    ],
)
async def test_task_plan_model_returns_only_step_instructions(content, expected):
    def handler(method, path, headers, body):
        payload = json.loads(body)
        assert "grammar" in payload and "tools" not in payload
        assert payload["messages"][-1]["content"] == (
            "Available apps: firefox\nObjective: Go to workspace two and focus Firefox"
        )
        return 200, json.dumps({"choices": [{"message": {"content": content}}]}).encode()

    with SyncUnixHTTPServer(handler) as server:
        client = VLMClient(server.path)
        if expected is None:
            with pytest.raises(ModelResponseError, match="invalid task plan response"):
                await client.generate_task_steps(
                    "Go to workspace two and focus Firefox", ["firefox"], asyncio.Event()
                )
        else:
            assert (
                await client.generate_task_steps(
                    "Go to workspace two and focus Firefox", ["firefox"], asyncio.Event()
                )
                == expected
            )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("content", "expected"),
    [
        ('{"steps":["switch to workspace 9"],"status":"complete"}', ["switch to workspace 9"]),
        ('{"steps":[],"status":"complete"}', []),
        ('{"steps":[],"status":"unsupported"}', None),
        ('{"steps":["focus firefox"],"status":"unsupported"}', "invalid"),
        ('{"steps":[],"status":"continue"}', "invalid"),
        ('{"steps":[],"steps":[]}', "invalid"),
        (json.dumps({"steps": ["focus firefox"] * 5, "status": "complete"}), "invalid"),
    ],
)
async def test_task_continuation_requires_bounded_complete_response(content, expected):
    prior = [f"switch to workspace {i}" for i in range(1, 9)]

    def handler(method, path, headers, body):
        payload = json.loads(body)
        assert "grammar" in payload and "tools" not in payload
        assert json.dumps(prior) in payload["messages"][-1]["content"]
        return 200, json.dumps({"choices": [{"message": {"content": content}}]}).encode()

    with SyncUnixHTTPServer(handler) as server:
        client = VLMClient(server.path)
        if expected == "invalid":
            with pytest.raises(ModelResponseError, match="invalid task continuation response"):
                await client.continue_task_steps("Tour", ["firefox"], prior, asyncio.Event())
        else:
            assert (
                await client.continue_task_steps("Tour", ["firefox"], prior, asyncio.Event())
                == expected
            )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("content", "expected"),
    [
        (
            '{"workspace":3,"active_window_class":"firefox"}',
            {"workspace": 3, "active_window_class": "firefox"},
        ),
        ('{"workspace":3}', {"workspace": 3}),
        ("{}", {}),
        ('{"workspace":0}', None),
        ('{"workspace":true}', None),
        ('{"workspace":3,"workspace":4}', None),
        ('{"workspace":3,"active_window_class":null}', None),
        ('{"active_window_class":" "}', None),
        ('{"fixture_state":"done"}', None),
        ("[]", None),
    ],
)
async def test_task_completion_extracts_only_supported_final_predicates(content, expected):
    objective = "Return to workspace three with Firefox focused"

    def handler(method, path, headers, body):
        payload = json.loads(body)
        assert "grammar" in payload and "tools" not in payload
        assert payload["messages"][-1]["content"] == objective
        return 200, json.dumps({"choices": [{"message": {"content": content}}]}).encode()

    with SyncUnixHTTPServer(handler) as server:
        client = VLMClient(server.path)
        if expected is None:
            with pytest.raises(ModelResponseError, match="invalid task completion response"):
                await client.generate_task_completion(objective, asyncio.Event())
        else:
            assert await client.generate_task_completion(objective, asyncio.Event()) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("intent", ["desktop_action", "compound_task", "revision", "control"])
@pytest.mark.parametrize(
    ("confirmation", "target"),
    [
        ("desktop_action", "clear"),
        ("desktop_action", "missing"),
        ("desktop_action", "invalid"),
        ("teaching", None),
        ("invalid", None),
    ],
)
async def test_semantic_action_labels_require_confirmation(
    intent: str, confirmation: str, target: str | None
) -> None:
    labels = [{"intent": intent}, {"intent": confirmation}]
    if target is not None:
        labels.append({"target": target})
    responses = iter(labels)
    calls = []

    def handler(method, path, headers, body):
        payload = json.loads(body)
        calls.append(payload)
        assert method == "POST" and path == "/v1/chat/completions"
        assert "tools" not in payload and not payload["stream"]
        assert json.loads(payload["messages"][1]["content"]) == {
            "current_message": "Move the item",
            "earlier_user_messages": [],
        }
        return 200, json.dumps(
            {"choices": [{"message": {"content": json.dumps(next(responses))}}]}
        ).encode()

    with SyncUnixHTTPServer(handler) as server:
        client = VLMClient(server.path)
        if "invalid" in (confirmation, target):
            with pytest.raises(ModelResponseError, match="invalid semantic intent response"):
                await client.classify_intent("Move the item", [], asyncio.Event())
        else:
            expected = intent if target == "clear" else "clarification"
            assert await client.classify_intent("Move the item", [], asyncio.Event()) == expected
    assert len(calls) == len(labels)
    assert len({call["grammar"] for call in calls}) == len(labels)


@pytest.mark.asyncio
async def test_text_conversation_stream_admits_after_connect_failure() -> None:
    from skynet_agent.models.admission import ModelAdmission

    def handler(method, path, headers, body):
        payload = json.loads(body)
        assert method == "POST" and path == "/v1/chat/completions"
        assert payload["stream"] is True and "tools" not in payload
        return 200, (
            b'data: {"choices":[{"delta":{"content":"First sentence. "}}]}\n\n'
            b'data: {"choices":[{"delta":{"tool_calls":[{"id":"unused"}]}}]}\n\n'
            b'data: {"choices":[{"delta":{"content":"Second sentence."}}]}\n\n'
            b"data: [DONE]\n\n"
        )

    gate = ModelAdmission()
    seen: list[str] = []
    server = SyncUnixHTTPServer(handler)
    client = VLMClient(server.path, admission=gate)
    with pytest.raises(httpx.ConnectError):
        await client.converse("Question", seen.append, asyncio.Event())
    with server:
        client = VLMClient(server.path, admission=gate)
        await client.converse("Question", seen.append, asyncio.Event())
    assert seen == ["First sentence. ", "Second sentence."]


@pytest.mark.asyncio
async def test_text_conversation_stream_rejects_empty_success() -> None:
    from skynet_agent.models.admission import ModelAdmission

    def handler(method, path, headers, body):
        return 200, b'data: {"choices":[{"delta":{"content":" "}}]}\n\ndata: [DONE]\n\n'

    with SyncUnixHTTPServer(handler) as server:
        client = VLMClient(server.path, admission=ModelAdmission())
        with pytest.raises(ModelResponseError, match="no answer"):
            await client.converse("Question", lambda _: None, asyncio.Event())
