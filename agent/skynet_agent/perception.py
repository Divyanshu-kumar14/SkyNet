"""Opt-in, read-only desktop observations and bounded, derived visual descriptions."""

from __future__ import annotations

import asyncio
import hashlib
import math
import os
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from fnmatch import fnmatchcase
from functools import partial
from typing import Any, Protocol

from PIL import Image

from skynet_agent.context import sanitize_nodes
from skynet_agent.observe import ImageBuffer
from skynet_agent.protocol import ProtocolError
from skynet_agent.redact import redact_text

MAX_AGE_S = 2.0
QUERY_WAIT_S = 18.0
GRID = 8
DIALOG_ROLES = {"alert", "dialog", "file chooser", "notification"}
VISIBLE_QUESTIONS = {"what is currently visible", "what is on screen", "what can you see"}


class DescriptionModel(Protocol):
    async def describe_screen(
        self, image: ImageBuffer, *, region: bool, cancel: asyncio.Event
    ) -> str: ...


@dataclass(frozen=True)
class Settings:
    idle_fps: float = 1
    active_fps: float = 6
    pressure_fps: float = 1
    load_per_cpu: float = 0.85
    model_interval_s: float = 4
    exclusions: tuple[str, ...] = ()

    @classmethod
    def from_payload(cls, payload: dict[str, Any]) -> Settings:
        def number(key: str, default: float, low: float, high: float) -> float:
            value = payload.get(key, default)
            if type(value) not in (int, float) or not low <= value <= high:
                raise ValueError(f"{key} must be between {low} and {high}")
            return float(value)

        exclusions = payload.get("exclude", [])
        if (
            not isinstance(exclusions, list)
            or len(exclusions) > 32
            or any(not isinstance(p, str) or not p.strip() or len(p) > 128 for p in exclusions)
        ):
            raise ValueError("exclude must contain up to 32 nonempty application/window globs")
        idle = number("idle_fps", 1, 0.25, 5)
        return cls(
            idle_fps=idle,
            active_fps=number("active_fps", 6, idle, 30),
            pressure_fps=number("pressure_fps", min(1, idle), 0.25, idle),
            load_per_cpu=number("load_per_cpu", 0.85, 0.1, 4),
            model_interval_s=number("model_interval_s", 4, 1, 60),
            exclusions=tuple(p.strip().casefold() for p in exclusions),
        )


@dataclass(frozen=True)
class Signature:
    exact: bytes
    tiles: tuple[bytes, ...]


def signature(image: ImageBuffer, previous: Signature | None = None) -> Signature:
    # Exact comparison detects changes that the downsampled priority grid aliases.
    exact = hashlib.sha256(image.data).digest()[:16]
    if previous is not None and previous.exact == exact:
        return previous
    thumb = image.to_pil_rgb().resize((GRID * 2, GRID * 2), Image.Resampling.BOX)
    tiles = tuple(
        hashlib.blake2s(thumb.crop((x, y, x + 2, y + 2)).tobytes(), digest_size=8).digest()
        for y in range(0, GRID * 2, 2)
        for x in range(0, GRID * 2, 2)
    )
    return Signature(exact, tiles)


def region_for(image: ImageBuffer, changed: tuple[int, ...]) -> tuple[int, int, int, int] | None:
    if not changed:
        return None
    xs = [tile % GRID for tile in changed]
    ys = [tile // GRID for tile in changed]
    x1, x2 = max(0, min(xs) - 1), min(GRID, max(xs) + 2)
    y1, y2 = max(0, min(ys) - 1), min(GRID, max(ys) + 2)
    if (x2 - x1) * (y2 - y1) > GRID * GRID // 2:
        return None
    return (
        x1 * image.width // GRID,
        y1 * image.height // GRID,
        math.ceil(x2 * image.width / GRID),
        math.ceil(y2 * image.height / GRID),
    )


def _display(text: str) -> str:
    return redact_text(" ".join("".join(c for c in text if c.isprintable()).split()))


def _focus(metadata: dict[str, Any]) -> tuple[str, str, str]:
    window = metadata.get("active_window")
    if not isinstance(window, dict):
        return "", "", ""
    address, app, title = (str(window.get(k) or "")[:512] for k in ("address", "class", "title"))
    return address, app, title


@dataclass(frozen=True)
class Sample:
    seq: int
    generation: int
    observed_at: float
    capture_ms: float
    target: tuple[str, str]
    focus: tuple[str, str, str]
    pixels: Signature
    elements: tuple[tuple[str, str, tuple[str, ...]], ...]
    dialogs: tuple[tuple[str, str, tuple[str, ...]], ...]
    sensitive: bool
    atspi_usable: bool
    atspi_digest: int
    processing_ms: float
    transfer_ms: float

    def identity(self) -> tuple[Any, ...]:
        return (
            self.generation,
            self.target,
            self.focus,
            self.pixels.exact,
            self.elements,
            self.dialogs,
            self.sensitive,
            self.atspi_usable,
            self.atspi_digest,
        )


@dataclass(frozen=True)
class Pixels:
    image: ImageBuffer
    signature: Signature
    processing_ms: float


def prepare_pixels(frame: dict[str, Any], previous: Sample | None) -> Pixels:
    start = time.monotonic()
    image = ImageBuffer.from_bgra(frame["image"], frame["width"], frame["height"], frame["stride"])
    digest = signature(image, previous.pixels if previous is not None else None)
    return Pixels(image, digest, (time.monotonic() - start) * 1000)


# The callback owns daemon synchronization and releases the frame lease before returning.
Capture = Callable[
    [int | None, Callable[[dict[str, Any]], bool], Sample | None],
    tuple[dict[str, Any], dict[str, Any] | None, float, float, Pixels | None] | None,
]


class Perception:
    def __init__(
        self,
        capture: Capture,
        model: Callable[[bool], DescriptionModel],
        *,
        model_busy: Callable[[], bool] | None = None,
    ) -> None:
        self._capture = capture
        self._model = model
        self._model_busy = model_busy
        self._condition = threading.Condition()
        self._mode = "disabled"
        self._epoch = 0
        self._settings = Settings()
        self._closed = False
        self._sampler: threading.Thread | None = None
        self._model_cancel: tuple[asyncio.AbstractEventLoop, asyncio.Event] | None = None
        self._infer_running = False
        self._last_infer = -math.inf
        self._wanted_at = -math.inf
        self._sample: Sample | None = None
        self._scene = 0
        self._summary: tuple[int, str, bool] | None = None
        self._recent: deque[dict[str, Any]] = deque(maxlen=12)
        self._capture_error: str | None = None
        self._counts = dict.fromkeys(
            ("frames", "change", "model_requests", "model_discarded", "model_errors", "errors"), 0
        )

    @property
    def mode(self) -> str:
        with self._condition:
            return self._mode

    def control(self, mode: str, settings: Settings | None = None) -> None:
        with self._condition:
            if self._closed:
                return
            self._mode = mode
            self._epoch += 1
            if settings is not None:
                self._settings = settings
                self._counts = dict.fromkeys(self._counts, 0)
            if mode == "disabled":
                self._settings = Settings()
            self._sample = self._summary = None
            self._capture_error = None
            self._recent.clear()
            self._wanted_at = self._last_infer = -math.inf
            if self._model_cancel is not None:
                loop, token = self._model_cancel
                loop.call_soon_threadsafe(token.set)
            if mode == "enabled" and self._sampler is None:
                self._sampler = threading.Thread(
                    target=self._run, name="skynet-perception", daemon=True
                )
                self._sampler.start()
            self._condition.notify_all()

    def suspend(self) -> None:
        with self._condition:
            if self._mode == "enabled":
                self.control("paused")

    def resume(self) -> bool:
        with self._condition:
            if self._mode != "paused" or self._closed:
                return False
            self.control("enabled")
            return True

    def close(self) -> None:
        with self._condition:
            self.control("disabled")
            self._closed = True
            self._condition.notify_all()

    def _accept(self, epoch: int, frame: dict[str, Any]) -> bool:
        with self._condition:
            if self._mode != "enabled" or self._epoch != epoch:
                return False
            metadata = frame.get("capture")
            target = frame.get("target")
            if not isinstance(metadata, dict) or not isinstance(target, dict):
                return False
            address, app, title = _focus(metadata)
            if target.get("kind") == "window" and target.get("address") != address:
                return False
            age = metadata.get("age_ms")
            if not isinstance(age, (int, float)) or not 0 <= age <= MAX_AGE_S * 500:
                return False
            if not self._settings.exclusions:
                return True
            # Monitor pixels may contain an excluded background window or popup.
            return bool(target.get("kind") == "window" and app) and not any(
                fnmatchcase(value.casefold(), pattern)
                for value in (address, app, title)
                for pattern in self._settings.exclusions
            )

    @staticmethod
    def _make_sample(
        frame: dict[str, Any],
        context: dict[str, Any] | None,
        previous: Sample | None,
        observed_at: float,
        transfer_ms: float,
        pixels: Pixels,
    ) -> Sample:
        start = time.monotonic()
        meta = frame["capture"]
        target = frame["target"]
        focus = _focus(meta)
        elements: tuple[tuple[str, str, tuple[str, ...]], ...] = ()
        dialogs: tuple[tuple[str, str, tuple[str, ...]], ...] = ()
        sensitive = usable = False
        atspi_digest = 0
        if context is None and previous is not None and previous.focus == focus:
            elements, dialogs, sensitive, usable, atspi_digest = (
                previous.elements,
                previous.dialogs,
                previous.sensitive,
                previous.atspi_usable,
                previous.atspi_digest,
            )
        elif context is not None:
            if _focus({"active_window": context.get("active")}) != focus:
                raise ValueError("focus changed during inspection")
            tree = context.get("atspi")
            raw = tree.get("nodes", []) if isinstance(tree, dict) else []
            nodes = sanitize_nodes(raw if isinstance(raw, list) else [])
            atspi_digest = hash(nodes)
            sensitive = any(n.sensitive for n in nodes)
            visible = [n for n in nodes if "hidden" not in n.state]
            entries = [
                (n.role, _display(n.name)[:160], n.state) for n in visible if not n.sensitive
            ]
            dialogs = tuple(entry for entry in entries if entry[0] in DIALOG_ROLES)[:8]
            elements = tuple(entry for entry in entries if entry[1] or entry[0] in DIALOG_ROLES)[
                :32
            ]
            usable = any(
                role not in {"application", "frame", "window", "panel"} for role, _, _ in elements
            )
            usable = usable and not bool(isinstance(tree, dict) and tree.get("truncated"))
        return Sample(
            frame["seq"],
            meta["generation"],
            observed_at,
            meta["capture_ms"],
            (target["kind"], target.get("address") or target.get("connector") or ""),
            focus,
            pixels.signature,
            elements,
            dialogs,
            sensitive,
            usable,
            atspi_digest,
            pixels.processing_ms + (time.monotonic() - start) * 1000,
            transfer_ms,
        )

    def _publish(
        self,
        epoch: int,
        sample: Sample,
        image: ImageBuffer,
        pressure: bool,
        *,
        allow_model: bool = True,
    ) -> bool:
        with self._condition:
            if epoch != self._epoch:
                return False
            before = self._sample
            if before is not None and (
                sample.generation < before.generation
                or (sample.generation == before.generation and sample.seq <= before.seq)
                or sample.observed_at < before.observed_at
            ):
                return False
            same_window = before is not None and (
                before.generation,
                before.target,
                before.focus,
            ) == (sample.generation, sample.target, sample.focus)
            changed = before is None or before.identity() != sample.identity()
            tiles = (
                tuple(
                    i
                    for i, (a, b) in enumerate(
                        zip(before.pixels.tiles, sample.pixels.tiles, strict=True)
                    )
                    if a != b
                )
                if before is not None and same_window
                else ()
            )
            if changed:
                self._scene += 1
                self._summary = None
                self._counts["change"] += 1
                self._recent.append(
                    {
                        "seq": sample.seq,
                        "focus_or_target": not same_window,
                        "pixels": before is None or before.pixels.exact != sample.pixels.exact,
                        "tiles": len(tiles),
                        "accessibility": before is None
                        or before.atspi_digest != sample.atspi_digest,
                        "dialogs": before is None or before.dialogs != sample.dialogs,
                    }
                )
            self._sample = sample
            self._counts["frames"] += 1
            now = time.monotonic()
            requested = now - self._wanted_at < QUERY_WAIT_S
            have_answer = self._summary is not None and (not requested or not self._summary[2])
            if (
                allow_model
                and not self._infer_running
                and not have_answer
                and not sample.sensitive
                and (not sample.atspi_usable or requested and sample.target[0] == "monitor")
                and (
                    requested
                    or (not pressure and (self._model_busy is None or not self._model_busy()))
                )
                and now - self._last_infer >= self._settings.model_interval_s
            ):
                roi = (
                    None
                    if requested or sample.dialogs or sample.target[0] != "window"
                    else region_for(image, tiles)
                )
                self._infer_running = True
                self._last_infer = now
                self._counts["model_requests"] += 1
                threading.Thread(
                    target=self._infer,
                    args=(epoch, self._scene, sample.seq, image, roi, requested),
                    name="skynet-perception-model",
                    daemon=True,
                ).start()
            self._condition.notify_all()
            return changed

    def _infer(
        self,
        epoch: int,
        scene: int,
        source_seq: int,
        image: ImageBuffer,
        roi: tuple[int, int, int, int] | None,
        foreground: bool,
    ) -> None:
        async def describe() -> str:
            cancel = asyncio.Event()
            with self._condition:
                if epoch != self._epoch or scene != self._scene:
                    return ""
                self._model_cancel = asyncio.get_running_loop(), cancel
            try:
                view = image.to_pil_rgb()
                if roi is not None:
                    view = view.crop(roi)
                view.thumbnail((768, 768), Image.Resampling.LANCZOS)
                return await self._model(foreground).describe_screen(
                    ImageBuffer.from_rgb(view.tobytes(), *view.size),
                    region=roi is not None,
                    cancel=cancel,
                )
            finally:
                with self._condition:
                    self._model_cancel = None

        answer = ""
        failed = False
        try:
            answer = _display(asyncio.run(describe()))[:800]
        except Exception:
            failed = True
        finally:
            with self._condition:
                self._model_cancel = None
                self._infer_running = False
                if epoch == self._epoch:
                    if failed:
                        self._counts["model_errors"] += 1
                    elif (
                        scene == self._scene
                        and self._sample is not None
                        and (time.monotonic() - self._sample.observed_at <= MAX_AGE_S)
                        and answer
                    ):
                        self._summary = source_seq, answer, roi is not None
                    else:
                        self._counts["model_discarded"] += 1
                self._condition.notify_all()

    def ingest_foreground(
        self, frame: dict[str, Any], context: dict[str, Any], started: float
    ) -> None:
        with self._condition:
            epoch, previous = self._epoch, self._sample
        if not self._accept(epoch, frame):
            return
        try:
            pixels = prepare_pixels(frame, previous)
            sample = self._make_sample(
                frame,
                context,
                previous,
                started - frame["capture"]["age_ms"] / 1000,
                (time.monotonic() - started) * 1000,
                pixels,
            )
            self._publish(epoch, sample, pixels.image, False, allow_model=False)
        except KeyError, ValueError, TypeError:
            # Task observations may lack continuous-capture metadata on older daemons.
            return

    def _sampling_interrupted(self, epoch: int, active: bool, started: float) -> bool:
        return self._closed or epoch != self._epoch or (not active and self._wanted_at > started)

    def _run(self) -> None:
        seq = None
        last_epoch = -1
        burst_until = 0.0
        while True:
            with self._condition:
                self._condition.wait_for(lambda: self._closed or self._mode == "enabled")
                if self._closed:
                    return
                settings, epoch, previous = self._settings, self._epoch, self._sample
                if epoch != last_epoch:
                    seq, burst_until = None, 0
                    last_epoch = epoch
            started = time.monotonic()
            pressure = os.getloadavg()[0] / (
                os.process_cpu_count() or 1
            ) >= settings.load_per_cpu or (self._model_busy is not None and self._model_busy())
            try:
                captured = self._capture(seq, partial(self._accept, epoch), previous)
                if captured is not None:
                    frame, context, observed_at, transfer_ms, pixels = captured
                    seq = frame["seq"]
                    if pixels is not None:
                        sample = self._make_sample(
                            frame, context, previous, observed_at, transfer_ms, pixels
                        )
                        if self._publish(epoch, sample, pixels.image, pressure):
                            burst_until = started + 0.65
                    else:
                        with self._condition:
                            if epoch == self._epoch:
                                self._sample = self._summary = None
                    del frame, captured, pixels
            except Exception as exc:
                with self._condition:
                    if epoch == self._epoch:
                        self._counts["errors"] += 1
                        self._capture_error = (
                            exc.code if isinstance(exc, ProtocolError) else type(exc).__name__
                        )
                        self._sample = self._summary = None
                seq = None
            with self._condition:
                if epoch == self._epoch and not self._closed:
                    active = started < burst_until or started - self._wanted_at < 2
                    fps = (
                        settings.pressure_fps
                        if pressure
                        else (settings.active_fps if active else settings.idle_fps)
                    )
                    self._condition.wait_for(
                        partial(self._sampling_interrupted, epoch, active, started),
                        timeout=max(0, 1 / fps - (time.monotonic() - started)),
                    )

    def snapshot(self, *, query: bool = False) -> dict[str, Any]:
        with self._condition:
            observed_after = time.monotonic()
            if query and self._mode == "enabled":
                epoch = self._epoch
                self._wanted_at = observed_after
                self._condition.notify_all()

                def ready() -> bool:
                    sample = self._sample
                    return epoch != self._epoch or (
                        sample is not None
                        and sample.observed_at >= observed_after
                        and (
                            sample.sensitive
                            or sample.atspi_usable
                            and sample.target[0] == "window"
                            or self._summary is not None
                            and not self._summary[2]
                        )
                    )

                self._condition.wait_for(ready, timeout=QUERY_WAIT_S)
                if self._wanted_at == observed_after:
                    self._wanted_at = -math.inf
            sample = self._sample
            now = time.monotonic()
            response: dict[str, Any] = {
                "mode": self._mode,
                "fresh": False,
                "counts": self._counts.copy(),
            }
            if self._capture_error is not None:
                response["last_capture_error"] = self._capture_error
            if (
                sample is None
                or now - sample.observed_at > MAX_AGE_S
                or (query and sample.observed_at < observed_after)
            ):
                return response
            _, app, title = sample.focus
            response.update(
                fresh=True,
                seq=sample.seq,
                generation=sample.generation,
                observed_monotonic_s=sample.observed_at,
                age_ms=(now - sample.observed_at) * 1000,
                capture_ms=sample.capture_ms,
                transfer_ms=sample.transfer_ms,
                processing_ms=sample.processing_ms,
                target_kind=sample.target[0],
                focused_window={"address": sample.focus[0], "title": _display(title)[:160]},
                active_application=_display(app)[:120],
                untrusted_ui=sample.elements,
                untrusted_dialogs=sample.dialogs,
                sensitive=sample.sensitive,
                recent_changes=list(self._recent),
            )
            if self._summary is not None:
                response["description_seq"] = self._summary[0]
                response["untrusted_visual_description"] = self._summary[1]
                response["description_scope"] = "changed_region" if self._summary[2] else "target"
            return response
