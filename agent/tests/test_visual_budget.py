import asyncio
import base64
import io

import pytest
from PIL import Image

from skynet_agent.models.gbnf import jedi_tool_call_grammar
from skynet_agent.models.llama import VLMClient, _visual_budget
from skynet_agent.observe import ImageBuffer


@pytest.mark.parametrize(
    ("goal", "budget"),
    [
        ("Scroll down", 384),
        ("Please scroll down.", 384),
        ('Please click the "Sign in" button.', 512),
        ("Scroll up one page.", 384),
        ('Click the "Sign in" button', 512),
        ("Scroll down and read the table", 704),
        ("Click the icon", 704),
        ("Read the total", 704),
        ("Click Save button and close", 704),
        ("Drag slider to 70%", 704),
    ],
)
def test_budget_scope(goal, budget):
    assert _visual_budget(704, goal) == budget
    assert _visual_budget(256, goal) == 256


def test_owl_request_budget_reset_and_retry():
    obs = {
        "typed_target": {"kind": "window", "address": "0x1", "observation_seq": 1},
        "image": ImageBuffer.from_rgb(bytes(1920 * 1080 * 3), 1920, 1080),
    }

    def client(enabled):
        return VLMClient(
            "/tmp/unused.sock",
            prompt_convention="gui-owl-1.5",
            image_max_tokens=704,
            adaptive_image_tokens=enabled,
        )

    def pixels(c, history=()):
        req = c._build_request(
            obs, "Scroll down", history, {"type": "object"}, plan_mode=True, max_actions=2
        )
        assert (req.jedi_width, req.jedi_height) == (1000, 1000)
        url = req.payload["messages"][1]["content"][0]["image_url"]["url"]
        with Image.open(io.BytesIO(base64.b64decode(url.split(",")[1]))) as im:
            return im.width * im.height

    normal = pixels(client(False))
    c = client(True)
    reduced = pixels(c)
    assert reduced <= 384 * 28 * 28 < normal <= 704 * 28 * 28
    assert pixels(c) == normal
    c.reset_jedi_pointer()
    assert pixels(c, [{"verification": "mismatch"}]) == normal
    c.reset_jedi_pointer()
    assert pixels(c) == reduced


def test_grammar_cache_preserves_validation_and_separates_modes():
    grammar = jedi_tool_call_grammar(plan=True, max_actions=1)
    assert jedi_tool_call_grammar(plan=True, max_actions=1) is grammar
    assert jedi_tool_call_grammar(plan=False, max_actions=1) != grammar
    with pytest.raises(ValueError):
        jedi_tool_call_grammar(plan=True, max_actions=True)


def test_frame_reuse_boundaries():
    c = VLMClient("/tmp/unused.sock", reuse_frame=True)
    data = bytes(64 * 64 * 3)
    image = ImageBuffer.from_rgb(data, 64, 64)
    first = c._encoded_frame(image, 704)
    assert c._encoded_frame(ImageBuffer.from_rgb(data, 64, 64), 704) is first
    second = c._encoded_frame(image, 384)
    assert second is not first
    changed = c._encoded_frame(ImageBuffer.from_rgb(b"\\xff" + data[1:], 64, 64), 384)
    assert changed != second
    assert c._encoded_frame(image, 384) is not second
    reshaped = c._encoded_frame(ImageBuffer.from_rgb(data, 128, 32), 384)
    assert reshaped != second
    c.reset_jedi_pointer()
    assert c._frame_cache is None
    default = VLMClient("/tmp/unused.sock")
    default._encoded_frame(image, 704)
    assert default._frame_cache is None


@pytest.mark.asyncio
async def test_cancel_before_image_validation():
    from skynet_agent.models.llama import ModelCancelledError

    c = VLMClient("/tmp/unused.sock")
    cancel = asyncio.Event()
    cancel.set()
    for propose in (c.propose, c.propose_plan):
        with pytest.raises(ModelCancelledError):
            await propose({}, "Scroll down", [], {}, cancel=cancel)
