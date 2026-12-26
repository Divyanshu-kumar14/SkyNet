import io

import pytest
from PIL import Image

from skynet_agent.models.llama import _prepare_jedi_image
from skynet_agent.observe import ImageBuffer


@pytest.mark.parametrize("fmt", ["BGRA", "RGBA", "RGB"])
@pytest.mark.parametrize("padding", [0, 1, 32])
def test_strided_conversion_matches_reference(fmt, padding):
    mode = "RGB" if fmt == "RGB" else "RGBA"
    reference = Image.new(mode, (64, 64))
    for y in range(64):
        for x in range(64):
            reference.putpixel((x, y), (x, y, 100, (x + y) % 256)[: len(mode)])
    raw = reference.tobytes("raw", fmt)
    row = 64 * len(mode)
    data = b"".join(raw[i : i + row] + b"X" * padding for i in range(0, len(raw), row))
    frame = ImageBuffer(data, 64, 64, row + padding, fmt)
    decoded = frame.to_pil()
    assert decoded.tobytes() == reference.tobytes()
    decoded.paste(0, (0, 0, 64, 64))
    rgb = reference.convert("RGB")
    assert frame.to_pil_rgb().tobytes() == rgb.tobytes()
    assert frame.identical(ImageBuffer.from_rgb(rgb.tobytes(), 64, 64))
    encoded, w, h = _prepare_jedi_image(frame, image_max_tokens=704)
    expected = rgb.resize((w, h), Image.Resampling.LANCZOS)
    with Image.open(io.BytesIO(encoded)) as actual:
        assert actual.mode == "RGB"
        assert actual.tobytes() == expected.tobytes()


def test_alpha_change_is_not_visual_progress():
    a = ImageBuffer.from_bgra(bytes([10, 20, 30, 0]), 1, 1)
    b = ImageBuffer.from_bgra(bytes([10, 20, 30, 255]), 1, 1)
    assert a.diff_summary(b)["changed_px"] == 0
    assert a.to_pil().getpixel((0, 0)) != b.to_pil().getpixel((0, 0))


def test_packed_rgb_negative_avoids_pillow(monkeypatch):
    first = ImageBuffer.from_rgb(b"\x00" * 12, 2, 2)
    changed = ImageBuffer.from_rgb(b"\x00" * 11 + b"\x01", 2, 2)

    def unexpected(*args):
        pytest.fail("unnecessary Pillow conversion")

    monkeypatch.setattr(ImageBuffer, "to_pil_rgb", unexpected)
    assert not first.identical(changed)
    assert first.identical(ImageBuffer.from_rgb(b"\x00" * 12, 2, 2))


def test_rgb_comparison_ignores_padding_and_trailing_bytes():
    a = ImageBuffer.from_rgb(b"\x11\x22\x33\x00\x44\x55\x66\x00", 1, 2, stride=4)
    b = ImageBuffer.from_rgb(b"\x11\x22\x33\xff\x44\x55\x66\xff", 1, 2, stride=4)
    assert a.identical(b)
    a = ImageBuffer.from_rgb(b"\x11\x22\x33extra", 1, 1)
    b = ImageBuffer.from_rgb(b"\x11\x22\x33other", 1, 1)
    assert a.identical(b)


@pytest.mark.parametrize("fmt", ["RGB", "RGBA", "BGRA"])
def test_diff_summary_counts_sparse_multichannel_changes(fmt):
    bpp = 3 if fmt == "RGB" else 4
    reference = bytes(8 * 9 * bpp)
    changed = bytearray(reference)
    for x, y, channel in [(1, 2, 0), (1, 2, 1), (5, 7, 2)]:
        changed[(y * 8 + x) * bpp + channel] = 255
    if bpp == 4:
        changed[3] = 255
    a = ImageBuffer(reference, 8, 9, 8 * bpp, fmt)
    b = ImageBuffer(bytes(changed), 8, 9, 8 * bpp, fmt)
    assert a.diff_summary(b) == {"width": 8, "height": 9, "changed_px": 2, "bbox": (1, 2, 6, 8)}
