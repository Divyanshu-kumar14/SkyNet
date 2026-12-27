"""Isolated, labelled inference experiments. No desktop actions or default promotion."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import io
import json
import math
import os
import platform
import subprocess
import tempfile
import threading
import time
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any

from PIL import Image

from skynet_agent.eval.telemetry import TaskTelemetry
from skynet_agent.models.base import (
    ModelError,
    ModelManifest,
    ModelResponseError,
    default_model_id,
    load_action_schema,
    load_model_manifest,
    verify_model_files,
)
from skynet_agent.models.llama import VLMClient, model_display_name
from skynet_agent.models.runtime import (
    build_server_command,
    network_namespace_isolated,
    verify_runtime_version,
)
from skynet_agent.observe import make_observation_packet

# Finite experimental treatments, never consumed by the production launcher.
PROFILES: dict[str, tuple[str, ...]] = {
    "baseline": (),
    "cache-512": ("--cache-ram", "512"),
    "kv-q8": ("--flash-attn", "on", "--cache-type-k", "q8_0", "--cache-type-v", "q8_0"),
    "flash-off": ("--flash-attn", "off"),
    "ubatch-256": ("--batch-size", "2048", "--ubatch-size", "256"),
    "context-4096": (),
    "offload-24": (),
    "image-512": (),
    "batch-1024": ("--batch-size", "1024"),
    "threads-4": ("--threads", "4"),
    "threads-batch-4": ("--threads-batch", "4"),
    "flash-on": ("--flash-attn", "on"),
    "kv-k-q8": ("--cache-type-k", "q8_0"),
    "kv-v-q8": ("--cache-type-v", "q8_0"),
    "projector-cpu": ("--no-mmproj-offload",),
    "no-warmup": ("--no-warmup",),
    "no-prompt-cache": ("--no-cache-prompt",),
}
VRAM_BUDGET_BYTES = 5_500_000_000


def treatment(manifest: ModelManifest, profile: str) -> ModelManifest:
    if profile not in PROFILES:
        raise ValueError("unknown inference profile")
    return replace(
        manifest,
        context=min(manifest.context, 4096) if profile == "context-4096" else manifest.context,
        ngl=min(manifest.ngl, 24) if profile == "offload-24" else manifest.ngl,
        image_max_tokens=(
            min(manifest.image_max_tokens, 512)
            if profile == "image-512"
            else manifest.image_max_tokens
        ),
    )


def percentiles(values: list[float]) -> dict[str, float | None]:
    ordered = sorted(values)
    return {
        f"p{p}": round(ordered[math.ceil(len(ordered) * p / 100) - 1], 3) if ordered else None
        for p in (50, 95, 99)
    }


def load_workload(path: Path) -> tuple[list[dict[str, Any]], str]:
    """Local labelled PNG cases: id, image, prompt, bbox_px=[left,top,right,bottom]."""
    raw = path.read_bytes()
    cases = json.loads(raw)
    if not isinstance(cases, list) or not 1 <= len(cases) <= 1000:
        raise ValueError("workload must contain 1..1000 labelled cases")
    digest = hashlib.sha256(raw)
    seen = set()
    for case in cases:
        if not isinstance(case, dict):
            raise ValueError("invalid workload case")
        for key in ("id", "image", "prompt"):
            if not isinstance(case.get(key), str) or not case[key].strip():
                raise ValueError(f"missing case {key}")
        if case["id"] in seen:
            raise ValueError("duplicate case id")
        seen.add(case["id"])
        image_path = (path.parent / case["image"]).resolve()
        if not image_path.is_relative_to(path.parent.resolve()):
            raise ValueError("workload image must be inside workload directory")
        image = image_path.read_bytes()
        digest.update(image)
        with Image.open(io.BytesIO(image)) as opened:
            width, height = opened.size
        box = case.get("bbox_px")
        if (
            not isinstance(box, list)
            or len(box) != 4
            or any(type(v) not in (int, float) or not 0 <= v <= max(width, height) for v in box)
            or not (0 <= box[0] < box[2] <= width and 0 <= box[1] < box[3] <= height)
        ):
            raise ValueError("invalid case bounding box")
        case.update(image_bytes=image, width=width, height=height)
    return cases, digest.hexdigest()


def gpu_sample() -> dict[str, Any]:
    result = subprocess.run(
        [
            "nvidia-smi",
            "--query-gpu=uuid,name,driver_version,memory.total,memory.used,"
            "temperature.gpu,power.draw,utilization.gpu,utilization.memory",
            "--format=csv,noheader,nounits",
        ],
        capture_output=True,
        text=True,
        timeout=5,
        check=True,
    )
    rows = result.stdout.strip().splitlines()
    if len(rows) != 1:
        raise ValueError("benchmark requires exactly one visible NVIDIA GPU")
    uuid, name, driver, total, used, temperature, power, gpu_util, memory_util = [
        v.strip() for v in rows[0].split(",")
    ]
    return dict(
        uuid=uuid,
        name=name,
        driver=driver,
        total_mib=int(total),
        used_mib=int(used),
        temperature_c=temperature,
        power_w=power,
        gpu_util_pct=gpu_util,
        memory_util_pct=memory_util,
    )


class ResourceSampler:
    """Sample whole-device memory (including desktop); transient peaks can be missed."""

    def __init__(self, process: subprocess.Popen[bytes]) -> None:
        self.process = process
        self.samples: list[dict[str, Any]] = []
        self.errors = 0
        self.stop = threading.Event()
        self.exceeded = threading.Event()
        self.thread = threading.Thread(target=self.run, daemon=True)

    def run(self) -> None:
        started = time.monotonic()
        while not self.stop.is_set():
            try:
                sample = gpu_sample()
                sample = {
                    "elapsed_s": round(time.monotonic() - started, 3),
                    **{
                        key: sample.get(key)
                        for key in (
                            "used_mib",
                            "temperature_c",
                            "power_w",
                            "gpu_util_pct",
                            "memory_util_pct",
                        )
                    },
                }
                try:
                    status = Path(f"/proc/{self.process.pid}/status").read_text()
                    for line in status.splitlines():
                        if line.startswith(("VmRSS:", "VmHWM:")):
                            key, value, _unit = line.split()
                            sample[key.rstrip(":") + "_kib"] = int(value)
                    stat = (
                        Path(f"/proc/{self.process.pid}/stat").read_text().rsplit(")", 1)[1].split()
                    )
                    sample["server_cpu_seconds"] = (int(stat[11]) + int(stat[12])) / os.sysconf(
                        "SC_CLK_TCK"
                    )
                    for line in Path("/proc/meminfo").read_text().splitlines():
                        if line.startswith(("MemAvailable:", "SwapFree:")):
                            key, value, _unit = line.split()
                            sample[key.rstrip(":") + "_kib"] = int(value)
                except OSError, ValueError, IndexError:
                    pass
                self.samples.append(sample)
                if sample["used_mib"] * 1024**2 > VRAM_BUDGET_BYTES:
                    self.exceeded.set()
                    self.process.terminate()
                    return
            except OSError, ValueError, subprocess.SubprocessError:
                self.errors += 1
            if self.stop.wait(0.2):
                return


class StreamingDiagnosticClient(VLMClient):
    """Measure delivered content timing using the same proposal builder and parser."""

    first_content_ms: float | None = None
    stream_bytes: int = 0

    async def _request_bounded(self, payload: dict[str, Any]) -> tuple[int, bytes]:
        self.first_content_ms = None
        self.stream_bytes = 0
        content: list[str] = []
        metadata: dict[str, Any] = {}
        done = False
        pending = b""
        started = time.perf_counter_ns()
        async with self._make_client() as client, asyncio.timeout(self._timeout):
            async with client.stream(
                "POST",
                "/v1/chat/completions",
                json={**payload, "stream": True, "stream_options": {"include_usage": True}},
            ) as reply:
                if reply.status_code != 200:
                    return reply.status_code, await self._read_bounded(reply)
                async for chunk in reply.aiter_bytes():
                    self.stream_bytes += len(chunk)
                    if self.stream_bytes > self._max_response_bytes:
                        raise ModelResponseError("diagnostic stream too large")
                    *lines, pending = (pending + chunk).split(b"\n")
                    for line in lines:
                        if not line.startswith(b"data:"):
                            continue
                        data = line[5:].strip()
                        if data == b"[DONE]":
                            done = True
                            continue
                        try:
                            event = json.loads(data)
                        except ValueError as exc:
                            raise ModelResponseError("invalid diagnostic SSE JSON") from exc
                        if not isinstance(event, dict):
                            raise ModelResponseError("invalid diagnostic SSE event")
                        choices = event.get("choices", [])
                        if not isinstance(choices, list) or (
                            choices and not isinstance(choices[0], dict)
                        ):
                            raise ModelResponseError("invalid diagnostic SSE choices")
                        if choices and not done:
                            delta_value = choices[0].get("delta", {})
                            if not isinstance(delta_value, dict):
                                raise ModelResponseError("invalid diagnostic SSE delta")
                            delta = delta_value.get("content")
                            if isinstance(delta, str) and delta:
                                if self.first_content_ms is None:
                                    self.first_content_ms = (time.perf_counter_ns() - started) / 1e6
                                content.append(delta)
                        for key in ("usage", "timings"):
                            if isinstance(event.get(key), dict):
                                metadata[key] = event[key]
                if not done:
                    raise ModelResponseError("diagnostic stream ended early")
                body = {**metadata, "choices": [{"message": {"content": "".join(content)}}]}
                return reply.status_code, json.dumps(body).encode()


async def requests(
    client: VLMClient,
    cases: list[dict[str, Any]],
    runs: int,
    process: subprocess.Popen[bytes],
    sampler: ResourceSampler,
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    schema = load_action_schema()
    for run in range(runs):
        for case in cases:
            # Adjacent identical requests expose server cache reuse without changing prompts.
            for repeat in range(2):
                if process.poll() is not None or sampler.exceeded.is_set():
                    return rows
                observation = make_observation_packet(
                    image=case["image_bytes"],
                    typed_target={"kind": "window", "address": "0xbench", "observation_seq": 1},
                    context={},
                    user_instruction=case["prompt"],
                    untrusted_screen="fixture",
                )
                before = client.usage_snapshot()
                started = time.perf_counter_ns()
                row: dict[str, Any] = dict(
                    run=run, case=case["id"], repeat=repeat, valid=False, hit=False, error=None
                )
                if isinstance(client, StreamingDiagnosticClient):
                    client.first_content_ms = None
                    client.stream_bytes = 0
                try:
                    proposal = await client.propose(
                        observation=observation.to_model_observation(),
                        instruction=case["prompt"],
                        history=[],
                        schema=schema,
                    )
                    row["valid"] = True
                    if (
                        proposal.action == "click"
                        and proposal.x is not None
                        and proposal.y is not None
                    ):
                        x, y = proposal.x * case["width"], proposal.y * case["height"]
                        left, top, right, bottom = case["bbox_px"]
                        row["hit"] = left <= x <= right and top <= y <= bottom
                except ModelError as exc:
                    row["error"] = type(exc).__name__
                row["wall_ms"] = (time.perf_counter_ns() - started) / 1_000_000
                if isinstance(client, StreamingDiagnosticClient):
                    row["first_content_ms"] = client.first_content_ms
                    row["stream_bytes"] = client.stream_bytes
                telemetry = TaskTelemetry()
                telemetry.add_usage(before, client.usage_snapshot())
                row["telemetry"] = telemetry.model_dump()
                rows.append(row)
    return rows


def summarize(rows: list[dict[str, Any]], planned: int, context: int) -> dict[str, Any]:
    failures = sum(not row["valid"] for row in rows)
    usage = [r["telemetry"] for r in rows]
    complete = bool(rows) and all(t["usage_reported"] == t["http_requests"] == 1 for t in usage)
    timings = bool(rows) and all(t["server_timing_samples"] == 1 for t in usage)
    tokens = [t["reported_prompt_tokens"] + t["reported_completion_tokens"] for t in usage]
    return {
        "planned": planned,
        "attempted": len(rows),
        "failed": failures,
        "not_attempted": planned - len(rows),
        "failure_rate": failures / len(rows) if rows else None,
        "grounding_hits": sum(r["hit"] for r in rows),
        "grounding_accuracy": sum(r["hit"] for r in rows) / len(rows) if rows else None,
        "wall_ms_including_failures": percentiles([r["wall_ms"] for r in rows]),
        "first_request_ms": rows[0]["wall_ms"] if rows else None,
        "warm_repeat_ms": percentiles([r["wall_ms"] for r in rows if r["repeat"] == 1]),
        "server_prompt_ms": percentiles([t["server_prompt_ns"] / 1e6 for t in usage])
        if timings
        else None,
        "server_generation_ms": percentiles([t["server_generation_ns"] / 1e6 for t in usage])
        if timings
        else None,
        "server_prompt_ms_by_repeat": {
            str(repeat): percentiles(
                [r["telemetry"]["server_prompt_ns"] / 1e6 for r in rows if r["repeat"] == repeat]
            )
            for repeat in (0, 1)
        }
        if timings
        else None,
        "server_cached_tokens_by_repeat": {
            str(repeat): percentiles(
                [r["telemetry"]["server_cache_tokens"] for r in rows if r["repeat"] == repeat]
            )
            for repeat in (0, 1)
        }
        if timings
        else None,
        "decode_tokens_per_second": percentiles(
            [t["reported_completion_tokens"] * 1e9 / t["server_generation_ns"] for t in usage]
        )
        if timings and complete and all(t["server_generation_ns"] > 0 for t in usage)
        else None,
        "timing_coverage": sum(t["server_timing_samples"] for t in usage),
        "context_tokens_high_water": max(tokens) if complete else None,
        "context_fraction_high_water": max(tokens) / context if complete else None,
        "time_to_first_token_ms": None,  # Production proposals are non-streaming.
        "first_delivered_content_ms": percentiles(
            [r["first_content_ms"] for r in rows if r.get("first_content_ms") is not None]
        )
        if any(r.get("first_content_ms") is not None for r in rows)
        else None,
        "vision_encoder_ms": None,
        "cpu_gpu_transfer_bytes": None,
    }


async def benchmark(args: argparse.Namespace) -> dict[str, Any]:
    stream_diagnostic = getattr(args, "stream_diagnostic", False)
    report: dict[str, Any] = {
        "version": 1,
        "status": "not_measured",
        "profile": args.profile,
        "scope": "labelled_model_only_no_actions_not_a_release_gate",
        "promotion": "not_evaluated_requires_matched_full_task_gate",
        "stream_diagnostic": stream_diagnostic,
    }
    try:
        if not network_namespace_isolated():
            raise ValueError("run in a loopback-only network namespace (unshare -rn)")
        cases, digest = load_workload(args.workload)
        manifest = load_model_manifest(args.manifest, default_model_id(args.manifest))
        paths = verify_model_files(manifest, args.models_dir)
        version = verify_runtime_version(args.llama_server, manifest.runtime_version)
        help_text = subprocess.run(
            [str(args.llama_server), "--help"],
            capture_output=True,
            text=True,
            timeout=15,
            check=True,
        ).stdout
        for flag in (arg for arg in PROFILES[args.profile] if arg.startswith("--")):
            if flag not in help_text:
                raise ValueError(f"pinned runtime does not support {flag}")
        effective = treatment(manifest, args.profile)
        initial_gpu = gpu_sample()
        if initial_gpu["used_mib"] * 1024**2 > VRAM_BUDGET_BYTES:
            raise ValueError("initial total VRAM exceeds budget")
        cpu = next(
            (
                line.split(":", 1)[1].strip()
                for line in Path("/proc/cpuinfo").read_text().splitlines()
                if line.startswith("model name")
            ),
            platform.machine(),
        )
        memory = {
            line.split(":")[0]: line.split(":")[1].strip()
            for line in Path("/proc/meminfo").read_text().splitlines()
            if line.startswith(("MemTotal:", "MemAvailable:", "SwapTotal:", "SwapFree:"))
        }
        report.update(
            workload_sha256=digest,
            model=asdict(effective),
            runtime=version,
            hardware=dict(
                gpu=initial_gpu,
                cpu=cpu,
                memory=memory,
                kernel=platform.release(),
                python=platform.python_version(),
            ),
            runs=args.runs,
            request_timeout_s=60,
            vram_budget_bytes=VRAM_BUDGET_BYTES,
            startup_semantics="process spawn to healthy; OS file cache not flushed",
        )
        with tempfile.TemporaryDirectory(prefix="skynet-inference-") as temporary:
            socket = Path(temporary) / "model.sock"
            command = build_server_command(
                manifest=effective,
                weights=paths.weights,
                mmproj=paths.mmproj,
                llama_server=args.llama_server,
                socket_path=socket,
            ) + list(PROFILES[args.profile])
            if args.trace:
                # Keep diagnostic logging out of the matched latency matrix.
                command += ["--log-verbosity", "4"]
            report["command"] = ["<socket>" if a == str(socket) else a for a in command]
            # Prevent ambient llama arguments or proxies from changing the measured treatment.
            env = {
                k: v
                for k, v in os.environ.items()
                if not k.startswith("LLAMA_")
                and k.lower() not in {"http_proxy", "https_proxy", "all_proxy"}
            }
            args.out.parent.mkdir(parents=True, exist_ok=True)
            with args.out.with_suffix(".server.log").open("wb") as log:
                started = time.monotonic()
                process = subprocess.Popen(command, stdout=log, stderr=log, env=env)
                sampler = ResourceSampler(process)
                sampler.thread.start()
                rows: list[dict[str, Any]] = []
                try:
                    client_type = StreamingDiagnosticClient if stream_diagnostic else VLMClient
                    client = client_type(
                        socket,
                        model=model_display_name(effective.model_id),
                        prompt_convention=effective.prompt_convention,
                        image_max_tokens=effective.image_max_tokens,
                        max_output_tokens=effective.max_output_tokens,
                        timeout=60,
                    )
                    while time.monotonic() - started < 180:
                        if process.poll() is not None:
                            raise RuntimeError("server exited during startup; inspect server log")
                        try:
                            await client.health()
                            break
                        except ModelError:
                            await asyncio.sleep(0.1)
                    else:
                        raise RuntimeError("server startup deadline exceeded")
                    report["startup_ms"] = (time.monotonic() - started) * 1000
                    rows = await requests(client, cases, args.runs, process, sampler)
                    report["status"] = (
                        "measured" if len(rows) == len(cases) * args.runs * 2 else "incomplete"
                    )
                finally:
                    sampler.stop.set()
                    sampler.thread.join(timeout=6)
                    if process.poll() is None:
                        process.terminate()
                    try:
                        process.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait(timeout=5)
                    report.update(
                        samples=rows,
                        resources=sampler.samples,
                        resource_sampling_errors=sampler.errors,
                        resource_poll_interval_s=0.2,
                        budget_exceeded=sampler.exceeded.is_set(),
                    )
                    report["summary"] = summarize(
                        rows, len(cases) * args.runs * 2, effective.context
                    )
                    report["vram_high_water_mib_sampled"] = max(
                        (s["used_mib"] for s in sampler.samples), default=None
                    )
                    report["server_rss_high_water_kib_sampled"] = max(
                        (s["VmHWM_kib"] for s in sampler.samples if "VmHWM_kib" in s),
                        default=None,
                    )
                    if sampler.exceeded.is_set():
                        report.update(
                            status="incomplete", reason="sampled total VRAM exceeded budget"
                        )
                    elif sampler.errors or not sampler.samples:
                        report.update(status="incomplete", reason="VRAM sampling incomplete")
                    report["server_returncode"] = process.returncode
                    report["post_shutdown_gpu"] = gpu_sample()
    except (ModelError, OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        report.update(
            status="incomplete" if "resources" in report else "not_measured",
            reason=f"{type(exc).__name__}: {exc}",
        )
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, default=Path("config/models.lock"))
    parser.add_argument("--models-dir", type=Path, required=True)
    parser.add_argument("--llama-server", type=Path, required=True)
    parser.add_argument("--workload", type=Path, required=True)
    parser.add_argument("--profile", choices=PROFILES, default="baseline")
    parser.add_argument("--runs", type=int, default=5)
    parser.add_argument("--trace", action="store_true", help="separate verbose diagnostic run")
    parser.add_argument(
        "--stream-diagnostic",
        action="store_true",
        help="measure first delivered SSE content separately from production latency",
    )
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    if not 1 <= args.runs <= 20:
        parser.error("runs must be between 1 and 20")
    report = asyncio.run(benchmark(args))
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, indent=2, allow_nan=False) + "\n")
    print(json.dumps({k: report.get(k) for k in ("status", "profile", "reason", "summary")}))
    return 0 if report["status"] == "measured" and not report["budget_exceeded"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
