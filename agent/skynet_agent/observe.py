"""Bounded in-memory observation packets and image preprocessing.

Routine frames stay as raw BGRA/RGB bytes in memory. Encoding to PNG/JPEG is
only offered at the model HTTP boundary (`ImageBuffer.encode_for_http`) and is
never written to persistent storage here.
"""

from __future__ import annotations

import io
import json
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from PIL import Image, ImageChops

from skynet_agent.action import MAX_TEXT_CHARS, Target
from skynet_agent.context import fallback_to_vision, for_local_model, sanitize_nodes

MAX_IMAGE_DIMENSION = 8192
MAX_IMAGE_PIXELS = 64_000_000
MAX_OBSERVATION_BYTES = 32 * 1024
MAX_OBSERVATION_HISTORY_ITEMS = 32
MAX_SCREEN_CHARS = 16_000

type PixelFormat = Literal["BGRA", "RGBA", "RGB"]

_BYTES_PER_PIXEL: dict[str, int] = {"BGRA": 4, "RGBA": 4, "RGB": 3}


class ObservationError(ValueError):
    """Raised when observation data is malformed, stale, or out of bounds."""


def _json_size(value: Any, label: str) -> int:
    try:
        encoded = json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise ObservationError(f"{label} is not JSON-serializable: {exc}") from exc
    return len(encoded.encode("utf-8"))


def _validate_dimensions(width: int, height: int, label: str = "image") -> None:
    if type(width) is not int or type(height) is not int:
        raise ObservationError(f"{label} width/height must be integers")
    if width <= 0 or height <= 0:
        raise ObservationError(f"{label} dimensions must be positive (got {width}x{height})")
    if width > MAX_IMAGE_DIMENSION or height > MAX_IMAGE_DIMENSION:
        raise ObservationError(
            f"{label} dimensions exceed {MAX_IMAGE_DIMENSION}px (got {width}x{height})"
        )
    if width * height > MAX_IMAGE_PIXELS:
        raise ObservationError(f"{label} pixel count exceeds {MAX_IMAGE_PIXELS}")


@dataclass(frozen=True)
class ImageBuffer:
    """Tightly packed or strided raw pixels held only in memory."""

    data: bytes
    width: int
    height: int
    stride: int
    format: PixelFormat = "BGRA"

    def __post_init__(self) -> None:
        raw_format = self.format.upper() if isinstance(self.format, str) else self.format
        if raw_format not in _BYTES_PER_PIXEL:
            raise ObservationError(f"unsupported pixel format: {self.format!r}")
        object.__setattr__(self, "format", raw_format)
        if not isinstance(self.data, (bytes, bytearray, memoryview)):
            raise ObservationError("image data must be bytes-like")
        object.__setattr__(self, "data", bytes(self.data))
        _validate_dimensions(self.width, self.height)
        bpp = _BYTES_PER_PIXEL[raw_format]
        minimum_stride = self.width * bpp
        if type(self.stride) is not int or self.stride < minimum_stride:
            raise ObservationError(
                f"image stride {self.stride!r} is smaller than width * bytes-per-pixel "
                f"({minimum_stride})"
            )
        required = self.stride * self.height
        if len(self.data) < required:
            raise ObservationError(
                f"image has {len(self.data)} bytes but stride * height needs {required}"
            )

    @classmethod
    def from_bgra(
        cls,
        data: bytes,
        width: int,
        height: int,
        stride: int | None = None,
    ) -> ImageBuffer:
        return cls(
            data=data,
            width=width,
            height=height,
            stride=width * 4 if stride is None else stride,
            format="BGRA",
        )

    @classmethod
    def from_rgb(
        cls, data: bytes, width: int, height: int, stride: int | None = None
    ) -> ImageBuffer:
        return cls(
            data=data,
            width=width,
            height=height,
            stride=width * 3 if stride is None else stride,
            format="RGB",
        )

    def _to_pil(self) -> Image.Image:
        mode = "RGB" if self.format == "RGB" else "RGBA"
        return Image.frombytes(
            mode, (self.width, self.height), self.data, "raw", self.format, self.stride, 1
        )

    def to_pil_rgb(self) -> Image.Image:
        """Decode directly to an independent RGB image, ignoring alpha and row padding."""
        raw = {"BGRA": "BGRX", "RGBA": "RGBX", "RGB": "RGB"}[self.format]
        return Image.frombytes(
            "RGB", (self.width, self.height), self.data, "raw", raw, self.stride, 1
        )

    @classmethod
    def _from_pil(cls, image: Image.Image, fmt: PixelFormat) -> ImageBuffer:
        if fmt == "BGRA":
            image = image.convert("RGBA")
            raw = image.tobytes("raw", "BGRA")
            return cls(
                data=raw,
                width=image.width,
                height=image.height,
                stride=image.width * 4,
                format="BGRA",
            )
        if fmt == "RGBA":
            image = image.convert("RGBA")
            raw = image.tobytes("raw", "RGBA")
            return cls(
                data=raw,
                width=image.width,
                height=image.height,
                stride=image.width * 4,
                format="RGBA",
            )
        image = image.convert("RGB")
        raw = image.tobytes("raw", "RGB")
        return cls(
            data=raw,
            width=image.width,
            height=image.height,
            stride=image.width * 3,
            format="RGB",
        )

    def to_pil(self) -> Image.Image:
        """Return a decoded in-memory Pillow image without encoding it."""

        return self._to_pil()

    def resize(self, width: int, height: int) -> ImageBuffer:
        _validate_dimensions(width, height, "resized image")
        if (width, height) == (self.width, self.height):
            return self
        image = self._to_pil().resize((width, height), Image.Resampling.LANCZOS)
        return self._from_pil(image, self.format)

    def crop(self, x: int, y: int, width: int, height: int) -> ImageBuffer:
        if any(type(value) is not int for value in (x, y, width, height)):
            raise ObservationError("crop geometry must be integers")
        if x < 0 or y < 0 or width <= 0 or height <= 0:
            raise ObservationError("crop geometry must be non-negative with positive size")
        if x + width > self.width or y + height > self.height:
            raise ObservationError(
                f"crop ({x},{y},{width},{height}) exceeds image {self.width}x{self.height}"
            )
        if (x, y, width, height) == (0, 0, self.width, self.height):
            return self
        image = self._to_pil().crop((x, y, x + width, y + height))
        return self._from_pil(image, self.format)

    def to_rgb(self) -> ImageBuffer:
        if self.format == "RGB":
            return self
        return self.from_rgb(self.to_pil_rgb().tobytes(), self.width, self.height)

    def encode_for_http(self, format: str = "PNG", *, png_compress_level: int = 6) -> bytes:
        """Encode once, in memory, only when an HTTP model API requires it."""

        normalized = format.upper()
        if normalized not in {"PNG", "JPEG", "WEBP"}:
            raise ObservationError(f"unsupported HTTP image format: {format!r}")
        if normalized == "PNG" and (
            type(png_compress_level) is not int or not 0 <= png_compress_level <= 9
        ):
            raise ObservationError("PNG compression level must be an integer from 0 to 9")
        image = self._to_pil()
        if normalized == "JPEG":
            image = image.convert("RGB")
        buffer = io.BytesIO()
        try:
            if normalized == "PNG":
                image.save(buffer, format=normalized, compress_level=png_compress_level)
            else:
                image.save(buffer, format=normalized)
        except OSError as exc:
            raise ObservationError(f"image could not be encoded: {exc}") from exc
        return buffer.getvalue()

    def changed_fraction(self, other: ImageBuffer, *, threshold: int = 8) -> float:
        """Fraction of pixels whose grayscale difference exceeds ``threshold``."""

        if type(threshold) is not int or not 0 <= threshold <= 255:
            raise ObservationError("threshold must be between 0 and 255")
        first = self._to_pil().convert("L")
        second = other._to_pil().convert("L")
        if first.size != second.size:
            second = second.resize(first.size, Image.Resampling.NEAREST)
        difference = ImageChops.difference(first, second)
        histogram = difference.histogram()
        changed = sum(count for value, count in enumerate(histogram) if value > threshold)
        total = first.width * first.height
        return changed / total if total else 0.0

    def identical(self, other: ImageBuffer) -> bool:
        """True only when every RGB pixel is identical (used for safe rebinding)."""

        if (self.width, self.height) != (other.width, other.height):
            return False
        if self.format == other.format and self.stride == other.stride and self.data == other.data:
            return True
        # Packed RGB already is the comparison representation. Ignore extra trailing
        # bytes through the existing decoder when buffers are not exactly sized.
        packed_size = self.width * self.height * 3
        if (
            self.format == other.format == "RGB"
            and self.stride == other.stride == self.width * 3
            and len(self.data) == len(other.data) == packed_size
        ):
            return False  # Exact raw comparison above already failed.
        return self.to_pil_rgb().tobytes() == other.to_pil_rgb().tobytes()

    def diff_summary(self, other: ImageBuffer) -> dict[str, Any] | None:
        """Summarize differing RGB pixels for narrow caret-blink checks.

        Returns None when dimensions differ. Otherwise returns the number of
        differing pixels and the ``(x1, y1, x2, y2)`` bounding box (exclusive
        end) of differences, or ``bbox=None`` when every pixel matches.
        ``identical()`` remains the strict equality check.
        """

        if (self.width, self.height) != (other.width, other.height):
            return None
        if self.format == other.format and self.stride == other.stride and self.data == other.data:
            return {
                "width": self.width,
                "height": self.height,
                "changed_px": 0,
                "bbox": None,
            }
        first = self.to_pil_rgb()
        second = other.to_pil_rgb()
        difference = ImageChops.difference(first, second)
        bbox = difference.getbbox()
        if bbox is None:
            changed_px = 0
        else:
            # Count only the changed bounding region; pixels outside it are zero.
            region = (
                difference if bbox == (0, 0, self.width, self.height) else difference.crop(bbox)
            )
            red, green, blue = region.split()
            mask = ImageChops.lighter(ImageChops.lighter(red, green), blue)
            changed_px = mask.width * mask.height - mask.histogram()[0]
        return {
            "width": self.width,
            "height": self.height,
            "changed_px": changed_px,
            "bbox": bbox,
        }


@dataclass(frozen=True)
class ObservationPacket:
    """One bounded observation with explicit user/untrusted provenance."""

    image: ImageBuffer | bytes
    typed_target: Target | dict[str, Any]
    context: dict[str, Any]
    user_instruction: str
    untrusted_screen: str | dict[str, Any] | None = None
    action_history: Sequence[dict[str, Any]] = ()

    def __post_init__(self) -> None:
        if isinstance(self.image, (bytearray, memoryview)):
            object.__setattr__(self, "image", bytes(self.image))
        if not isinstance(self.image, (ImageBuffer, bytes)):
            raise ObservationError("observation.image must be ImageBuffer or bytes")
        if isinstance(self.image, bytes) and not self.image:
            raise ObservationError("observation.image must not be empty")
        try:
            target = (
                self.typed_target
                if isinstance(self.typed_target, Target)
                else Target.model_validate(self.typed_target)
            )
        except Exception as exc:
            raise ObservationError(f"typed_target is invalid: {exc}") from exc
        object.__setattr__(self, "typed_target", target)
        if not isinstance(self.context, dict):
            raise ObservationError("observation.context must be an object")
        if _json_size(self.context, "observation.context") > MAX_OBSERVATION_BYTES:
            raise ObservationError(f"observation.context exceeds {MAX_OBSERVATION_BYTES} bytes")
        if not isinstance(self.user_instruction, str) or not self.user_instruction.strip():
            raise ObservationError("user_instruction must be a non-empty string")
        if len(self.user_instruction) > MAX_TEXT_CHARS:
            raise ObservationError(f"user_instruction exceeds {MAX_TEXT_CHARS} characters")
        if self.untrusted_screen is not None:
            if not isinstance(self.untrusted_screen, (str, dict)):
                raise ObservationError("untrusted_screen must be a string or object")
            if (
                isinstance(self.untrusted_screen, str)
                and len(self.untrusted_screen) > MAX_SCREEN_CHARS
            ):
                raise ObservationError(f"untrusted_screen exceeds {MAX_SCREEN_CHARS} characters")
            if _json_size(self.untrusted_screen, "untrusted_screen") > MAX_OBSERVATION_BYTES:
                raise ObservationError(f"untrusted_screen exceeds {MAX_OBSERVATION_BYTES} bytes")
        history = tuple(self.action_history)
        if len(history) > MAX_OBSERVATION_HISTORY_ITEMS:
            raise ObservationError(
                f"action_history exceeds {MAX_OBSERVATION_HISTORY_ITEMS} entries"
            )
        if any(not isinstance(entry, dict) for entry in history):
            raise ObservationError("action_history entries must be objects")
        if _json_size(list(history), "action_history") > MAX_OBSERVATION_BYTES:
            raise ObservationError(f"action_history exceeds {MAX_OBSERVATION_BYTES} bytes")
        object.__setattr__(self, "action_history", history)
        self._validate_target_matches_context()

    def _validate_target_matches_context(self) -> None:
        observation = self.context.get("observation")
        if not isinstance(observation, dict):
            return
        target = self.target
        raw_target = observation.get("target")
        if isinstance(raw_target, dict):
            try:
                context_target = Target.model_validate(raw_target)
            except Exception as exc:
                raise ObservationError(f"context observation target is invalid: {exc}") from exc
            if (
                context_target.kind != target.kind
                or context_target.address != target.address
                or context_target.connector != target.connector
            ):
                raise ObservationError("typed_target does not match context observation target")
        raw_seq = observation.get("seq")
        if raw_seq is not None and raw_seq != target.observation_seq:
            raise ObservationError(
                f"typed_target observation_seq {target.observation_seq} "
                f"does not match context seq {raw_seq}"
            )

    @property
    def target(self) -> Target:
        value = self.typed_target
        if not isinstance(value, Target):
            raise ObservationError("typed_target was not normalized")
        return value

    @property
    def mime_type(self) -> str:
        if isinstance(self.image, ImageBuffer):
            return "image/x-raw"
        if self.image.startswith(b"\x89PNG\r\n\x1a\n"):
            return "image/png"
        if self.image.startswith(b"\xff\xd8"):
            return "image/jpeg"
        if self.image.startswith(b"RIFF") and self.image[8:12] == b"WEBP":
            return "image/webp"
        return "application/octet-stream"

    def to_model_observation(self) -> dict[str, Any]:
        image: Any = self.image
        observation: dict[str, Any] = {
            "image": image,
            "typed_target": self.target.model_dump(mode="json"),
            "context": dict(self.context),
            "untrusted_screen": self.untrusted_screen,
            "action_history": [dict(entry) for entry in self.action_history],
        }
        if isinstance(image, bytes):
            observation["mime_type"] = self.mime_type
        return observation

    def with_history(self, history: Sequence[dict[str, Any]]) -> ObservationPacket:
        return ObservationPacket(
            image=self.image,
            typed_target=self.target,
            context=dict(self.context),
            user_instruction=self.user_instruction,
            untrusted_screen=self.untrusted_screen,
            action_history=history,
        )

    def fresh_copy(
        self,
        *,
        image: ImageBuffer | bytes,
        target: Target,
        context: dict[str, Any],
        untrusted_screen: str | dict[str, Any] | None = None,
    ) -> ObservationPacket:
        return ObservationPacket(
            image=image,
            typed_target=target,
            context=context,
            user_instruction=self.user_instruction,
            untrusted_screen=self.untrusted_screen
            if untrusted_screen is None
            else untrusted_screen,
            action_history=self.action_history,
        )


def make_observation_packet(
    *,
    image: ImageBuffer | bytes,
    typed_target: Target | dict[str, Any],
    context: dict[str, Any] | None,
    user_instruction: str,
    untrusted_screen: str | dict[str, Any] | None = None,
    action_history: Sequence[dict[str, Any]] = (),
) -> ObservationPacket:
    return ObservationPacket(
        image=image,
        typed_target=typed_target,
        context={} if context is None else context,
        user_instruction=user_instruction,
        untrusted_screen=untrusted_screen,
        action_history=action_history,
    )


def packet_from_daemon_frame(
    frame: dict[str, Any],
    *,
    context: dict[str, Any],
    user_instruction: str,
    untrusted_screen: str | dict[str, Any] | None = None,
    action_history: Sequence[dict[str, Any]] = (),
) -> ObservationPacket:
    """Build an observation packet from a `frame.get` response mapping."""

    raw_image = frame.get("image")
    if not isinstance(raw_image, (bytes, bytearray, memoryview)):
        raise ObservationError("frame image must be bytes")
    width = frame.get("width")
    height = frame.get("height")
    stride = frame.get("stride")
    if type(width) is not int or type(height) is not int or type(stride) is not int:
        raise ObservationError("frame dimensions must be integers")
    pixel_format = str(frame.get("format", "BGRA"))
    if pixel_format not in _BYTES_PER_PIXEL:
        raise ObservationError(f"unsupported frame pixel format: {pixel_format!r}")
    image = ImageBuffer(
        data=bytes(raw_image),
        width=width,
        height=height,
        stride=stride,
        format=pixel_format,  # type: ignore[arg-type]
    )
    raw_target = frame.get("target")
    if not isinstance(raw_target, dict):
        raise ObservationError("frame target must be an object")
    seq = frame.get("seq")
    if type(seq) is not int:
        raise ObservationError("frame seq must be an integer")
    target_dict = dict(raw_target)
    target_dict["observation_seq"] = seq
    return make_observation_packet(
        image=image,
        typed_target=target_dict,
        context=context,
        user_instruction=user_instruction,
        untrusted_screen=untrusted_screen,
        action_history=action_history,
    )


class FrameUnavailableError(RuntimeError):
    """The daemon did not publish a usable fresh frame within the wait budget."""


def extract_observation_target(
    context: Mapping[str, Any],
) -> tuple[dict[str, Any], int] | None:
    """Extract the typed daemon observation target, falling back to active/focused."""

    obs = context.get("observation")
    if isinstance(obs, Mapping) and isinstance(obs.get("target"), Mapping):
        raw_seq = obs.get("seq")
        if raw_seq is None:
            raw_seq = obs["target"].get("observation_seq")
        try:
            seq = int(raw_seq) if raw_seq is not None else 0
        except TypeError, ValueError:
            return None
        target = dict(obs["target"])
        target["observation_seq"] = seq
        return target, seq
    active = context.get("active")
    if isinstance(active, Mapping) and active.get("address"):
        return {
            "kind": "window",
            "address": str(active["address"]),
            "observation_seq": 0,
        }, 0
    monitors = context.get("monitors")
    if isinstance(monitors, list):
        for monitor in monitors:
            if isinstance(monitor, Mapping) and monitor.get("name"):
                return {
                    "kind": "monitor",
                    "connector": str(monitor["name"]),
                    "observation_seq": 0,
                }, 0
    return None


def _is_no_fresh_frame(exc: BaseException) -> bool:
    text = str(exc).lower()
    return "no_fresh_frame" in text or "no fresh frame" in text


class DaemonObserver:
    """Live observer built over `context.get` + `frame.get` (no routine PNG files)."""

    def __init__(
        self,
        daemon: Any,
        *,
        max_width: int | None = 1280,
        fresh_wait_s: float = 1.5,
        poll_s: float = 0.02,
        on_frame: Callable[[dict[str, Any], dict[str, Any], float], None] | None = None,
    ) -> None:
        self._daemon = daemon
        self._max_width = max_width
        self._fresh_wait_s = fresh_wait_s
        self._poll_s = poll_s
        self._on_frame = on_frame

    def capture(self, instruction: str, history: Any) -> ObservationPacket:
        return self._capture(
            instruction=instruction,
            history=history,
            fresh_after_seq=None,
        )

    def capture_after(self, instruction: str, history: Any, seq: int) -> ObservationPacket:
        """Capture a newer frame for continuation without retaining an old frame."""
        return self._capture(instruction=instruction, history=history, fresh_after_seq=seq)

    def fresh(self, previous: ObservationPacket) -> ObservationPacket:
        return self._capture(
            instruction=previous.user_instruction,
            history=previous.action_history,
            fresh_after_seq=previous.target.observation_seq,
        )

    def release(self, observation: ObservationPacket) -> None:
        # Frame leases are copied and released inside `get_frame`; nothing is
        # retained by the observer.
        return None

    def _capture(
        self,
        *,
        instruction: str,
        history: Any,
        fresh_after_seq: int | None,
    ) -> ObservationPacket:
        deadline = time.monotonic() + max(0.0, self._fresh_wait_s)
        last_error: BaseException | None = None
        get_frame = getattr(self._daemon, "get_frame", None)
        if not callable(get_frame):
            raise ObservationError("daemon peer does not support frame.get")
        while True:
            context = self._daemon.get_context()
            extracted = extract_observation_target(context)
            if extracted is not None:
                try:
                    started = time.monotonic()
                    frame = get_frame(
                        fresh_after_seq=fresh_after_seq,
                        max_width=self._max_width,
                    )
                except Exception as exc:
                    if not _is_no_fresh_frame(exc):
                        raise ObservationError(f"frame.get failed: {exc}") from exc
                    last_error = exc
                else:
                    if isinstance(frame, Mapping):
                        if self._on_frame is not None and isinstance(frame, dict):
                            self._on_frame(frame, context, started)
                        packet_context = dict(context)
                        raw_target = frame.get("target")
                        frame_seq = frame.get("seq")
                        if isinstance(raw_target, Mapping) and type(frame_seq) is int:
                            frame_target = dict(raw_target)
                            frame_target["observation_seq"] = frame_seq
                            packet_context["observation"] = {
                                "target": frame_target,
                                "seq": frame_seq,
                            }
                        raw_atspi = packet_context.pop("atspi", None)
                        screen = packet_context.get("untrusted_screen")
                        if screen is None:
                            screen = packet_context.get("screen")
                        is_window_target = (
                            isinstance(raw_target, Mapping) and raw_target.get("kind") == "window"
                        )
                        if screen is None and is_window_target and isinstance(raw_atspi, Mapping):
                            raw_nodes = raw_atspi.get("nodes")
                            if isinstance(raw_nodes, Sequence) and not isinstance(
                                raw_nodes, (str, bytes, bytearray)
                            ):
                                atspi_nodes = sanitize_nodes(raw_nodes)
                                if not fallback_to_vision(atspi_nodes):
                                    active = packet_context.get("active")
                                    window_class = (
                                        str(active.get("class", ""))
                                        if isinstance(active, Mapping)
                                        else ""
                                    )
                                    local = for_local_model(
                                        atspi_nodes,
                                        window_class=window_class,
                                    )
                                    if raw_atspi.get("truncated") is True:
                                        local["truncated"] = True
                                    if _json_size(local, "untrusted_screen") <= (
                                        MAX_OBSERVATION_BYTES
                                    ):
                                        screen = local
                        return packet_from_daemon_frame(
                            dict(frame),
                            context=packet_context,
                            user_instruction=instruction,
                            untrusted_screen=screen,
                            action_history=history,
                        )
            if time.monotonic() >= deadline:
                detail = f": {last_error}" if last_error is not None else ""
                raise FrameUnavailableError(f"no fresh frame available{detail}")
            time.sleep(self._poll_s)


__all__ = [
    "DaemonObserver",
    "FrameUnavailableError",
    "ImageBuffer",
    "MAX_IMAGE_DIMENSION",
    "MAX_IMAGE_PIXELS",
    "MAX_OBSERVATION_BYTES",
    "MAX_OBSERVATION_HISTORY_ITEMS",
    "MAX_SCREEN_CHARS",
    "ObservationError",
    "ObservationPacket",
    "PixelFormat",
    "extract_observation_target",
    "make_observation_packet",
    "packet_from_daemon_frame",
]
