"""Deterministic synthetic PNG helper for the T05 fixture screenshot task."""

from __future__ import annotations

import struct
import zlib
from pathlib import Path


def _chunk(kind: bytes, data: bytes) -> bytes:
    return (
        struct.pack(">I", len(data))
        + kind
        + data
        + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
    )


def png_bytes(width: int, height: int, rgb: tuple[int, int, int] = (24, 36, 54)) -> bytes:
    if width <= 0 or height <= 0 or width > 16384 or height > 16384:
        raise ValueError("synthetic screenshot dimensions are out of range")
    red, green, blue = rgb
    row = b"\x00" + bytes((red, green, blue)) * width
    raw = row * height
    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", header)
        + _chunk(b"IDAT", zlib.compress(raw, level=1))
        + _chunk(b"IEND", b"")
    )


def write_png(path: Path, width: int, height: int) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.write_bytes(png_bytes(width, height))
    path.chmod(0o600)
