"""Inference measurements fail closed and never turn missing data into zero cost."""

import json
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from PIL import Image

from skynet_agent.eval.inference import (
    PROFILES,
    ResourceSampler,
    StreamingDiagnosticClient,
    benchmark,
    load_workload,
    percentiles,
    summarize,
    treatment,
)
from skynet_agent.eval.inference_comparison import compare
from skynet_agent.eval.telemetry import TaskTelemetry, UsageSnapshot
from skynet_agent.models.base import ModelResponseError, default_model_id, load_model_manifest
from skynet_agent.models.llama import VLMClient, _BuiltRequest


@pytest.mark.parametrize(
    "bad",
    [
        None,
        {},
        {"prompt_ms": 1},
        {"prompt_ms": True, "predicted_ms": 1, "cache_n": 0},
        {"prompt_ms": float("nan"), "predicted_ms": 1, "cache_n": 0},
        {"prompt_ms": 10**400, "predicted_ms": 1, "cache_n": 0},
        {"prompt_ms": 1, "predicted_ms": -1, "cache_n": 0},
        {"prompt_ms": 1, "predicted_ms": 1, "cache_n": False},
    ],
)
def test_invalid_timing_is_unmeasured(bad):
    original = UsageSnapshot().attempted()
    assert original.server_timings(bad) == original


def test_timing_deltas_and_invariants():
    before = UsageSnapshot()
    after = before.attempted().server_timings({"prompt_ms": 1.25, "predicted_ms": 2, "cache_n": 42})
    task = TaskTelemetry()
    task.add_usage(before, after)
    assert task.server_prompt_ns == 1_250_000
    assert task.server_generation_ns == 2_000_000
    assert task.server_cache_tokens == 42
    assert not task.usage_complete
    with pytest.raises(ValueError):
        TaskTelemetry(server_timing_samples=1)
    with pytest.raises(ValueError):
        TaskTelemetry(server_prompt_ns=1)


@pytest.mark.asyncio
async def test_client_records_timing_before_output_rejection(tmp_path, monkeypatch):
    client = VLMClient(tmp_path / "model.sock")

    async def response(payload):
        return 200, json.dumps(
            {
                "timings": {"prompt_ms": 10, "predicted_ms": 20, "cache_n": 3},
                "usage": {"prompt_tokens": 30, "completion_tokens": 5},
                "choices": [],
            }
        ).encode()

    monkeypatch.setattr(client, "_request_bounded", response)
    with pytest.raises(ModelResponseError, match="missing choices"):
        await client._complete_content(_BuiltRequest({}), None)
    assert client.usage_snapshot().server_timing_samples == 1


def test_profiles_preserve_baseline_and_bounds():
    path = Path("config/models.lock")
    manifest = load_model_manifest(path, default_model_id(path))
    assert treatment(manifest, "baseline") == manifest
    assert PROFILES["baseline"] == ()
    for name in PROFILES:
        candidate = treatment(manifest, name)
        assert candidate.context <= manifest.context
        assert candidate.image_max_tokens <= manifest.image_max_tokens
        assert candidate.ngl <= manifest.ngl
        assert candidate.weights_sha256 == manifest.weights_sha256
        assert candidate.mmproj_sha256 == manifest.mmproj_sha256
    with pytest.raises(ValueError):
        treatment(manifest, "unbounded")


def test_summary_counts_failures_and_incomplete_coverage():
    telemetry = TaskTelemetry(http_requests=1).model_dump()
    rows = [
        dict(valid=False, hit=False, repeat=0, wall_ms=9000, telemetry=telemetry),
        dict(valid=True, hit=True, repeat=1, wall_ms=100, telemetry=telemetry),
    ]
    report = summarize(rows, 4, 8192)
    assert report["failure_rate"] == 0.5
    assert report["grounding_accuracy"] == 0.5
    assert report["not_attempted"] == 2
    assert report["wall_ms_including_failures"]["p95"] == 9000
    assert report["server_prompt_ms"] is None
    assert report["context_tokens_high_water"] is None
    assert percentiles([])["p95"] is None


@pytest.mark.asyncio
async def test_stream_diagnostic_drains_content_and_records_timing(monkeypatch, tmp_path):
    events = [
        {"choices": [{"delta": {"role": "assistant"}}]},
        {"choices": [{"delta": {"content": "hello"}}]},
        {"choices": [{"delta": {"content": " world"}}]},
        {"choices": [], "usage": {"prompt_tokens": 12, "completion_tokens": 2}},
    ]
    body = "".join(f"data: {json.dumps(event)}\n\n" for event in events) + "data: [DONE]\n\n"

    def response(request):
        payload = json.loads(request.content)
        assert payload["stream"] is True
        assert payload["stream_options"]["include_usage"] is True
        return httpx.Response(200, content=body.encode())

    client = StreamingDiagnosticClient(tmp_path / "llama.sock")
    monkeypatch.setattr(
        client,
        "_make_client",
        lambda: httpx.AsyncClient(
            transport=httpx.MockTransport(response), base_url="http://localhost"
        ),
    )
    assert await client._complete_content(_BuiltRequest({"stream": False}), None) == "hello world"
    assert client.first_content_ms is not None and client.first_content_ms >= 0
    assert client.stream_bytes == len(body.encode())
    assert client.usage_snapshot().completion == 2


def test_workload_hash_covers_pixels_and_validates_labels(tmp_path):
    image = tmp_path / "fixture.png"
    Image.new("RGB", (20, 20), "white").save(image)
    path = tmp_path / "workload.json"
    case = dict(id="button", image="fixture.png", prompt="Click button", bbox_px=[1, 1, 10, 10])
    path.write_text(json.dumps([case]))
    _, first = load_workload(path)
    Image.new("RGB", (20, 20), "black").save(image)
    assert load_workload(path)[1] != first
    for change in ({"bbox_px": [0, 0, 100, 100]}, {"image": "../escape.png"}):
        path.write_text(json.dumps([case | change]))
        with pytest.raises(ValueError):
            load_workload(path)


def test_resource_limit_stops_only_owned_process(monkeypatch):
    terminated = []
    process = SimpleNamespace(pid=99999999, terminate=lambda: terminated.append(True))
    sampler = ResourceSampler(process)
    monkeypatch.setattr("skynet_agent.eval.inference.gpu_sample", lambda: {"used_mib": 5500})
    sampler.run()
    assert sampler.exceeded.is_set() and terminated == [True]


@pytest.mark.asyncio
async def test_no_network_isolation_means_no_launch(monkeypatch):
    monkeypatch.setattr("skynet_agent.eval.inference.network_namespace_isolated", lambda: False)
    report = await benchmark(SimpleNamespace(profile="baseline"))
    assert report["status"] == "not_measured"
    assert "namespace" in report["reason"]


def test_old_telemetry_remains_readable():
    assert TaskTelemetry.model_validate({"http_requests": 1}).server_timing_samples == 0
    original = UsageSnapshot().attempted()
    task = TaskTelemetry()
    task.add_usage(original, replace(original, server_timing_samples=-1))
    assert task.untracked_inferences == 1


def test_comparison_requires_matched_reports_and_exposes_lost_hits():
    root = Path("results/batch15")
    baseline = json.loads((root / "baseline.json").read_text())
    candidate = json.loads((root / "cache-512.json").read_text())
    result = compare(baseline, candidate)
    assert result["paired_requests"] == 80
    assert result["lost_grounding_hits"] == 0
    changed = deepcopy(candidate)
    changed["samples"][0]["hit"] = False
    assert compare(baseline, changed)["lost_grounding_hits"] == 1
    changed["workload_sha256"] = "different"
    with pytest.raises(ValueError, match="workload_sha256"):
        compare(baseline, changed)
    changed = deepcopy(candidate)
    changed["samples"].pop()
    with pytest.raises(ValueError, match="sample matrix"):
        compare(baseline, changed)
