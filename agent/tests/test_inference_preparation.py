"""Lossless local request preparation, bounded caches, and numeric profiling."""

import asyncio
import base64
import io
import threading
from copy import deepcopy

import pytest
from PIL import Image

from skynet_agent.eval.telemetry import TaskTelemetry
from skynet_agent.loop import VisualLoop
from skynet_agent.models.admission import ModelAdmission
from skynet_agent.models.base import ModelRequestError, load_action_schema
from skynet_agent.models.gbnf import compact_json_schema_grammar
from skynet_agent.models.llama import VLMClient, _BuiltRequest
from skynet_agent.observe import ImageBuffer


def _observation(image, seq=1):
    return {
        "typed_target": {"kind": "window", "address": "0x123", "observation_seq": seq},
        "image": image,
        "context": {"active": {"address": "0x123"}},
    }


def _url(built):
    return built.payload["messages"][1]["content"][0]["image_url"]["url"]


def _user_text(built):
    return built.payload["messages"][1]["content"][1]["text"]


@pytest.mark.parametrize("format,bpp", [("RGB", 3), ("RGBA", 4), ("BGRA", 4)])
def test_qwen_fast_png_is_pixel_identical_to_existing_encoding(format, bpp):
    width, height = 64, 48
    stride = width * bpp + 7
    data = bytes(range(256)) * (stride * height // 256 + 1)
    image = ImageBuffer(data[: stride * height], width, height, stride, format)
    old_png = image.encode_for_http("PNG")
    client = VLMClient("/tmp/unused.sock", prompt_convention="qwen3-vl")
    result = client._build_request(_observation(image), "Inspect", [], load_action_schema())
    new_png = base64.b64decode(_url(result).split(",", 1)[1])
    with Image.open(io.BytesIO(old_png)) as old, Image.open(io.BytesIO(new_png)) as new:
        assert old.mode == new.mode
        assert old.size == new.size == (width, height)
        assert old.tobytes() == new.tobytes()
    assert client._frame_cache is None  # still off by default


def test_qwen_frame_cache_reuses_only_exact_raw_data_and_current_prompt():
    image = ImageBuffer.from_rgb(bytes(64 * 48 * 3), 64, 48)
    client = VLMClient("/tmp/unused.sock", prompt_convention="qwen3-vl", reuse_frame=True)
    schema = load_action_schema()
    before = client.usage_snapshot()
    first = client._build_request(_observation(image), "First", [], schema)
    second = client._build_request(
        _observation(ImageBuffer.from_rgb(memoryview(image.data).tobytes(), 64, 48), 2),
        "Second",
        [{"verification": "mismatch"}],
        schema,
    )
    assert _url(first) == _url(second)
    assert _user_text(first) != _user_text(second)
    assert "Second" in _user_text(second) and '"observation_seq":2' in _user_text(second)
    assert second.payload["grammar"] == compact_json_schema_grammar(schema)
    changed = ImageBuffer.from_rgb(b"\xff" + image.data[1:], 64, 48)
    third = client._build_request(_observation(changed, 3), "Third", [], schema)
    assert _url(third) != _url(second)
    telemetry = TaskTelemetry()
    telemetry.add_usage(before, client.usage_snapshot())
    assert telemetry.build_attempts == telemetry.prepared_requests == 3
    assert telemetry.frame_cache_hits == 1
    assert telemetry.grammar_cache_hits == 2
    assert telemetry.preparation_ns > 0
    assert telemetry.image_uri_bytes == sum(len(_url(r)) for r in (first, second, third))
    assert telemetry.prompt_text_bytes > 0 and telemetry.grammar_bytes > 0
    assert telemetry.transport_samples == 0
    assert TaskTelemetry.model_validate(telemetry.model_dump()) == telemetry


def test_grammar_cache_tracks_schema_changes_and_order_and_is_bounded(monkeypatch):
    from skynet_agent.models import llama

    client = VLMClient("/tmp/unused.sock", prompt_convention="qwen3-vl")
    image = ImageBuffer.from_rgb(bytes(8 * 8 * 3), 8, 8)
    schema = {
        "type": "object",
        "properties": {"a": {"type": "string"}, "b": {"type": "integer"}},
        "required": ["a", "b"],
        "additionalProperties": False,
    }
    first = client._build_request(_observation(image), "Test", [], schema)
    second = client._build_request(_observation(image), "Test", [], deepcopy(schema))
    assert first.payload["grammar"] == second.payload["grammar"]
    assert client.usage_snapshot().grammar_cache_hits == 1
    alias = {**schema, "required": ("a", "b")}
    with pytest.raises(ModelRequestError, match="required must be an array"):
        client._build_request(_observation(image), "Test", [], alias)
    schema["properties"]["a"]["type"] = "boolean"
    changed = client._build_request(_observation(image), "Test", [], schema)
    assert changed.payload["grammar"] == compact_json_schema_grammar(schema)
    assert changed.payload["grammar"] != first.payload["grammar"]
    reordered = dict(reversed(list(schema.items())))
    client._build_request(_observation(image), "Test", [], reordered)
    assert client.usage_snapshot().grammar_cache_hits == 1
    client.clear_preparation_cache()
    monkeypatch.setattr(llama, "_MAX_GRAMMAR_CACHE_BYTES", 1)
    client._build_request(_observation(image), "Test", [], schema)
    assert client._grammar_cache is None


def test_encoded_bytes_passthrough_and_frame_cap(monkeypatch):
    from skynet_agent.models import llama

    client = VLMClient("/tmp/unused.sock", prompt_convention="qwen3-vl", reuse_frame=True)
    schema = load_action_schema()
    image = ImageBuffer.from_rgb(bytes(64 * 48 * 3), 64, 48)
    monkeypatch.setattr(llama, "_MAX_FRAME_CACHE_BYTES", 1)
    client._build_request(_observation(image), "Test", [], schema)
    assert client._frame_cache is None
    payload = b"already encoded"
    result = client._build_request(
        {**_observation(payload), "mime_type": "image/webp"}, "Test", [], schema
    )
    assert _url(result).startswith("data:image/webp;base64,")
    assert base64.b64decode(_url(result).split(",", 1)[1]) == payload
    assert client.usage_snapshot().frame_cache_hits == 0


def test_failed_build_counted_and_cache_released_after_exception(monkeypatch):
    client = VLMClient("/tmp/unused.sock", prompt_convention="qwen3-vl", reuse_frame=True)
    schema = load_action_schema()
    image = ImageBuffer.from_rgb(bytes(64 * 48 * 3), 64, 48)
    client._build_request(_observation(image), "Test", [], schema)
    assert client._frame_cache and client._grammar_cache
    with pytest.raises(ModelRequestError):
        client._build_request(_observation(image), "Test", [], {"bad": object()})
    assert client.usage_snapshot().build_attempts == 2
    assert client.usage_snapshot().prepared_requests == 1

    def fail(*args, **kwargs):
        raise RuntimeError("injected failure")

    visual = VisualLoop(observer=object(), daemon=object(), model=client)
    monkeypatch.setattr(visual, "_run_instruction", fail)
    with pytest.raises(RuntimeError, match="injected"):
        visual.run_instruction("Test")
    assert client._frame_cache is None and client._grammar_cache is None


def test_lossless_compression_level_validation():
    from skynet_agent.observe import ObservationError

    image = ImageBuffer.from_rgb(bytes(8 * 8 * 3), 8, 8)
    for bad in (True, -1, 10):
        with pytest.raises(ObservationError):
            image.encode_for_http("PNG", png_compress_level=bad)


@pytest.mark.asyncio
async def test_admission_wait_telemetry_distinguishes_queued_time(monkeypatch):
    gate = ModelAdmission()
    entered, release = threading.Event(), threading.Event()

    async def hold():
        entered.set()
        while not release.is_set():
            await asyncio.sleep(0.001)
        return 200, b""

    async def respond(payload):
        return 200, b'{"choices":[{"message":{"content":"ok"}}]}'

    first = asyncio.create_task(gate.run(hold, cancel=None, foreground=True))
    waiting = asyncio.Event()
    client = VLMClient(
        "/tmp/unused.sock",
        admission=gate,
        on_phase=lambda phase: waiting.set() if phase == "waiting_for_resources" else None,
    )
    monkeypatch.setattr(client, "_request_bounded", respond)
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        second = asyncio.create_task(client._complete_content(_BuiltRequest({}), None))
        await asyncio.wait_for(waiting.wait(), 2)
        await asyncio.sleep(0.01)
        release.set()
        assert await asyncio.wait_for(second, 2) == "ok"
        usage = client.usage_snapshot()
        assert usage.admission_samples == 1
        assert 10_000_000 <= usage.admission_wait_ns <= usage.transport_ns
    finally:
        release.set()
        await asyncio.wait_for(first, 2)
        assert await asyncio.to_thread(gate.wait, 2)
