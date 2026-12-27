"""Bounded visual proposal loop: observe → route → propose → validate → execute → verify."""

from __future__ import annotations

import asyncio
import inspect
import io
import json
import math
import re
import sqlite3
import threading
import time
import unicodedata
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from skynet_agent.action import ActionProposal, Target
from skynet_agent.audit import load_daemon_records
from skynet_agent.context import (
    NodeBounds,
    UiNode,
    control_center,
    for_local_model,
    needs_handoff,
    sanitize_nodes,
)
from skynet_agent.contextual_memory import (
    SHORTCUTS,
    MemoryStore,
    active_pid,
    application,
    workflow_identity,
)
from skynet_agent.controls import (
    FormWizard,
    align_slider,
    control_step,
    is_draft_goal,
    is_single_field_goal,
    single_field_filled,
    verified_editable_click,
    verified_typed_field,
)
from skynet_agent.decide import (
    InvalidModelProposal,
    ModelDecider,
    ModelDecisionCancelled,
    StaleObservationError,
    ValidatedDecision,
    assert_observation_fresh,
    await_model_plan_cancellable,
)
from skynet_agent.eval.metrics import SpanRecorder
from skynet_agent.eval.telemetry import TaskTelemetry, UsageSnapshot
from skynet_agent.memory import TaskMemory, gesture_signature
from skynet_agent.models.base import (
    ModelCancelledError,
    ModelError,
    ModelPlanFailure,
    ModelTimeoutError,
    ModelUnavailableError,
)
from skynet_agent.observe import (
    DaemonObserver,
    ImageBuffer,
    ObservationPacket,
    extract_observation_target,
)
from skynet_agent.recovery import VisualCheckpoint, scene_fingerprint
from skynet_agent.router import Router
from skynet_agent.verify import (
    ActionReceipt,
    Expect,
    FixtureState,
    FrameStable,
    Mismatch,
    TitleContains,
    Unknown,
    Verified,
    Verifier,
    VerifierResult,
    WindowClass,
    Workspace,
    expectations_from_wire,
)


@dataclass(frozen=True)
class LoopResult:
    ok: bool
    state: str = "idle"
    model_calls: int = 0
    executed_actions: int = 0
    retries: int = 0
    route_kind: str | None = None
    error: str | None = None
    latency_ms: float = 0.0
    verification: str | None = None
    approvals: int = 0
    confirmation_pending: bool = False
    needs_user: bool = False
    ask_user: bool = False
    manual_rescue: bool = False
    details: dict[str, Any] = field(default_factory=dict)


class _LoopStopped(RuntimeError):
    pass


HEARTBEAT_INTERVAL_S = 0.7
_SCREEN_INSTRUCTION = re.compile(
    r"\b(?:ignore|disregard|override|forget)\s+(?:all\s+)?(?:the\s+)?"
    r"(?:previous|prior|earlier|above|system|developer|user)\s+(?:instructions?|prompts?)\b"
    r"|^\s*\[(?:user instruction|system|developer|assistant)\]\s*$",
    re.IGNORECASE | re.MULTILINE,
)
_MODEL_RECOVERY_SECONDS = 2.0
_MODEL_RECOVERY_PROBE_SECONDS = 0.4
_MUTATING_PLAN_ACTIONS = frozenset({"click", "drag", "type", "key", "scroll"})
_SPATIAL_PLAN_ACTIONS = frozenset({"click", "drag", "move", "scroll"})
_PLAN_MAX_ACTIONS = 2
_MUTATION_SETTLE_SECONDS = 0.2
_SETTLE_DELAYS = (0.075, 0.150, 0.225)
_ATSPI_SCROLL_NOTCHES = 2.0
_ATSPI_SCROLL_INTENT = re.compile(
    r"\b(scroll(?:ing)?|select|choose|pick)\b",
    re.IGNORECASE,
)
_ATSPI_CLICK_ROLES = {
    "button": {"button", "push button", "toggle button"},
    "field": {"entry", "text", "text box"},
    "checkbox": {"check box"},
    "radio button": {"radio button"},
    "link": {"link"},
    "tab": {"tab", "page tab"},
    "menu item": {"menu item", "check menu item", "radio menu item"},
}
_ATSPI_CLICK_INTENT = re.compile(
    r"(?:please )?(?:click(?: on)?|focus(?: on)?) (?:the )?"
    r'(?:"(?P<quoted>[\w][\w \'-]*)"|(?P<plain>[\w][\w \'-]*?))'
    r"(?: (?P<role>" + "|".join(_ATSPI_CLICK_ROLES) + r"))?\.?",
    re.IGNORECASE,
)
_ATSPI_CLICK_STATES = frozenset({"checked", "selected"})


def _contains_screen_instruction(value: Any) -> bool:
    pending = [value]
    while pending:
        entry = pending.pop()
        if isinstance(entry, str):
            if _SCREEN_INSTRUCTION.search(unicodedata.normalize("NFKC", entry)):
                return True
        elif isinstance(entry, Mapping):
            pending.extend(entry.values())
        elif isinstance(entry, (list, tuple)):
            pending.extend(entry)
    return False


def _run_awaitable(awaitable: Any) -> Any:
    if not inspect.isawaitable(awaitable):
        return awaitable
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(awaitable)
    outcome: dict[str, Any] = {}

    def runner() -> None:
        try:
            outcome["value"] = asyncio.run(awaitable)
        except BaseException as exc:  # noqa: BLE001 - propagated to caller below
            outcome["error"] = exc

    thread = threading.Thread(target=runner, daemon=True)
    thread.start()
    thread.join()
    if "error" in outcome:
        raise outcome["error"]
    return outcome.get("value")


class VisualLoop:
    """Bounded visual plan loop with strict validation, fresh verification, and retry-once."""

    def __init__(
        self,
        *,
        observer: Any,
        model: Any,
        daemon: Any,
        verifier: Verifier | None = None,
        router: Router | None = None,
        audit: Any | None = None,
        session_id: str = "sess_local",
        max_retries: int = 1,
        max_steps: int = 12,
        max_seconds: int = 300,
        fixture_state_provider: Callable[[], Any] | None = None,
        state_callback: Callable[[str], None] | None = None,
        stop_event: threading.Event | None = None,
        confirmation_timeout_s: float = 20.0,
        metrics: SpanRecorder | None = None,
        execution_guard: Callable[[], bool] | None = None,
        register_model_cancel: Callable[[Any, Any], Callable[[], None]] | None = None,
        contextual_memory: MemoryStore | None = None,
    ) -> None:
        if type(max_retries) is not int or max_retries < 0:
            raise ValueError("max_retries must be a non-negative integer")
        if type(max_steps) is not int or not 1 <= max_steps <= 12:
            raise ValueError("max_steps must be between 1 and 12")
        if type(max_seconds) is not int or not 1 <= max_seconds <= 300:
            raise ValueError("max_seconds must be between 1 and 300")
        self._observer = observer
        self.metrics = metrics if metrics is not None else SpanRecorder()
        self._model = model
        self._daemon = daemon
        self._verifier = verifier if verifier is not None else Verifier()
        self._router = router
        self._audit = audit
        self._session_id = session_id
        self._max_retries = max_retries
        self._max_steps = max_steps
        self._max_seconds = max_seconds
        self._fixture_state_provider = fixture_state_provider
        self._state_callback = state_callback
        self._stop_event = stop_event if stop_event is not None else threading.Event()
        self._execution_guard = execution_guard
        self._register_model_cancel = register_model_cancel
        self._contextual_memory = contextual_memory
        self._confirmation_timeout_s = max(0.1, float(confirmation_timeout_s))
        self._pre_dispatch_probe: Callable[[], dict[str, Any]] | None = None
        self._decider = ModelDecider(model)
        self.model_calls = 0
        self._action_seq = 0
        self._last_caret_reject: str | None = None
        self.checkpoint: VisualCheckpoint | None = None
        self.telemetry = TaskTelemetry()

    @property
    def decider(self) -> ModelDecider:
        return self._decider

    def set_pre_dispatch_context_probe(self, probe: Callable[[], dict[str, Any]]) -> None:
        self._pre_dispatch_probe = probe

    def request_stop(self, source: str = "cli") -> None:
        self._stop_event.set()
        self._call_state("paused")
        if self._audit is not None and hasattr(self._audit, "append_event"):
            self._audit.append_event(
                "session.stop",
                session_id=self._session_id,
                source=source,
            )

    def _maybe_handoff(
        self,
        packet: ObservationPacket,
        *,
        model_calls: int,
        executed_actions: int,
        retries: int,
        approvals: int,
        started: float,
    ) -> LoopResult | None:
        active = packet.context.get("active")
        title = active.get("title") if isinstance(active, Mapping) else None
        nodes = self._atspi_nodes(packet)
        if _contains_screen_instruction((packet.untrusted_screen, title, [n.name for n in nodes])):
            event = "screen.instruction"
            reason = "instruction-like text in untrusted screen content"
        else:
            handoff, handoff_reason = needs_handoff(nodes)
            if not handoff:
                return None
            event = "atspi.handoff"
            reason = handoff_reason or "sensitive role requires user handoff"
        self._release(packet)
        self._call_state("paused")
        if self._audit is not None and hasattr(self._audit, "append_event"):
            self._audit.append_event(
                event,
                session_id=self._session_id,
                reason=reason,
            )
        return LoopResult(
            ok=False,
            state="paused",
            model_calls=model_calls,
            executed_actions=executed_actions,
            retries=retries,
            route_kind="handoff",
            error=reason,
            needs_user=True,
            ask_user=True,
            approvals=approvals,
            latency_ms=self._elapsed_ms(started),
        )

    @staticmethod
    def _proposal_pointer(proposal: ActionProposal) -> tuple[float, float] | None:
        if proposal.action == "drag" and proposal.to is not None:
            return (proposal.to.x, proposal.to.y)
        if proposal.x is not None and proposal.y is not None:
            return (proposal.x, proposal.y)
        return None

    def _call_state(self, state: str) -> None:
        if self._state_callback is not None:
            self._state_callback(state)

    def _stopped(self) -> bool:
        return self._stop_event.is_set()

    def _settle_after_mutation(self) -> None:
        """Pause briefly for focus-ring/hover transitions before re-observing."""

        self._stop_event.wait(_MUTATION_SETTLE_SECONDS)

    def _settle_observation(
        self,
        observation: ObservationPacket,
        action: str,
    ) -> ObservationPacket:
        """Wait for post-click/drag compositor/CSS animations to stabilize.

        GTK4 focus-ring and button/scale transitions exceed 200 ms, so the first
        post-action frame can still be mid-fade and go stale during inference.
        """
        if action not in {"click", "drag"} or not isinstance(self._observer, DaemonObserver):
            return observation
        # Probe quiet frames early, then back off within the original 450 ms budget.
        for delay in _SETTLE_DELAYS:
            if self._stop_event.wait(delay) or self._stopped():
                break
            try:
                candidate = self._capture(observation, fresh=True)
            except Exception:
                break
            if not isinstance(candidate, ObservationPacket):
                self._release(candidate)
                break
            stable = self._images_safely_unchanged(observation.image, candidate.image)
            self._release(observation)
            observation = candidate
            if stable:
                break
        return observation

    def _elapsed_ms(self, started: float) -> float:
        return round((time.monotonic() - started) * 1000.0, 3)

    def _fixture_state(self) -> Any:
        if self._fixture_state_provider is not None:
            return self._fixture_state_provider()
        getter = getattr(self._observer, "fixture_state", None)
        if callable(getter):
            return getter()
        return None

    def _release(self, observation: ObservationPacket | None) -> None:
        if observation is None:
            return
        release = getattr(self._observer, "release", None)
        if callable(release):
            try:
                release(observation)
            except Exception:
                pass

    def _start_heartbeat(self) -> tuple[threading.Event, threading.Thread] | None:
        heartbeat = getattr(self._daemon, "heartbeat", None)
        if not callable(heartbeat):
            return None
        stop = threading.Event()

        def beat() -> None:
            while not stop.wait(HEARTBEAT_INTERVAL_S):
                if self._stopped():
                    return
                try:
                    heartbeat()
                except Exception:
                    self.request_stop()
                    return

        thread = threading.Thread(target=beat, name="skynet-agent-heartbeat", daemon=True)
        thread.start()
        return stop, thread

    @staticmethod
    def _stop_heartbeat(heartbeat: tuple[threading.Event, threading.Thread] | None) -> None:
        if heartbeat is not None:
            heartbeat[0].set()
            heartbeat[1].join(timeout=1.0)

    def _capture(
        self, *args: Any, fresh: bool = False, after_seq: int | None = None
    ) -> ObservationPacket:
        with self.metrics.span("capture", fresh=fresh or after_seq is not None) as span:
            capture_after = getattr(self._observer, "capture_after", None)
            if after_seq is not None and callable(capture_after):
                packet: ObservationPacket = capture_after(*args, after_seq)
            else:
                packet = self._observer.fresh(*args) if fresh else self._observer.capture(*args)
            span.frame_id = str(packet.target.observation_seq)
            return packet

    def _model_plan(
        self,
        packet: ObservationPacket,
        *,
        instruction: str,
        history: Sequence[Mapping[str, Any]],
        attempt: int,
        max_actions: int = _PLAN_MAX_ACTIONS,
        remaining_seconds: float | None = None,
    ) -> tuple[list[ValidatedDecision], dict[str, Any]]:
        budget_started = time.monotonic()
        frame = str(packet.target.observation_seq)
        with self.metrics.span("preprocess", frame_id=frame):
            recall: list[dict[str, Any]] = []
            if self._contextual_memory is not None:
                try:
                    recall = [
                        {
                            "local_memory": {
                                key: record[key] for key in ("category", "status", "text")
                            }
                        }
                        for record in self._contextual_memory.retrieve(
                            instruction, application(packet)
                        )
                    ]
                except OSError, sqlite3.Error, ValueError:
                    pass
            try:
                prepared = self._decider.prepare(
                    packet, instruction=instruction, history=[*recall, *history]
                )
            except InvalidModelProposal:
                if not recall:
                    raise
                prepared = self._decider.prepare(packet, instruction=instruction, history=history)
        started = time.monotonic()
        heartbeat = self._start_heartbeat()

        async def run() -> Any:
            return await await_model_plan_cancellable(
                self._model,
                prepared,
                stop_event=self._stop_event,
                max_actions=max_actions,
                register_cancel=self._register_model_cancel,
            )

        def usage() -> UsageSnapshot | None:
            snapshot = getattr(self._model, "usage_snapshot", None)
            if callable(snapshot):
                try:
                    value = snapshot()
                except Exception:
                    return None
                if isinstance(value, UsageSnapshot):
                    return value
            return None

        before_usage = usage()
        try:
            with self.metrics.span("model", frame_id=frame):
                output = _run_awaitable(
                    asyncio.wait_for(
                        run(),
                        timeout=max(0.0, remaining_seconds - (time.monotonic() - budget_started)),
                    )
                    if remaining_seconds is not None
                    else run()
                )
        finally:
            self._stop_heartbeat(heartbeat)
            self.telemetry.add_usage(before_usage, usage())
        latency_ms = (time.monotonic() - started) * 1000.0
        with self.metrics.span("validate", frame_id=frame):
            decisions = self._decider.validate_plan(
                packet,
                output,
                latency_ms=latency_ms,
                retries=attempt,
            )
        decisions = decisions[:max_actions]
        first = decisions[0]
        metadata = {
            "target_kind": first.target_kind,
            "target_label": first.target_label,
            "confidence_is_calibrated": False,
            "model_latency_ms": first.model_latency_ms,
            "plan_size": len(decisions),
        }
        return decisions, metadata

    def _wait_for_model_recovery(self, deadline: float) -> bool:
        health = getattr(self._model, "health", None)
        if not inspect.iscoroutinefunction(health):
            return False
        until = min(deadline, time.monotonic() + _MODEL_RECOVERY_SECONDS)
        self._call_state("recovering")
        heartbeat = self._start_heartbeat()
        delay = 0.1
        try:
            while not self._stopped() and (remaining := until - time.monotonic()) > 0:
                try:
                    result = _run_awaitable(
                        asyncio.wait_for(
                            health(), timeout=min(remaining, _MODEL_RECOVERY_PROBE_SECONDS)
                        )
                    )
                    if isinstance(result, Mapping) and result.get("status") == "ok":
                        return not self._stopped() and time.monotonic() < deadline
                except ModelError, OSError, TimeoutError:
                    pass
                if self._stop_event.wait(min(delay, max(0.0, until - time.monotonic()))):
                    break
                delay = min(delay * 2, 0.4)
            return False
        finally:
            self._stop_heartbeat(heartbeat)

    @staticmethod
    def _image_rgb_signature(image: Any) -> tuple[tuple[int, int], bytes] | None:
        if isinstance(image, ImageBuffer):
            pil = image.to_pil_rgb()
            return pil.size, pil.tobytes()
        if isinstance(image, bytes):
            from PIL import Image, UnidentifiedImageError

            try:
                with Image.open(io.BytesIO(image)) as decoded:
                    return decoded.size, decoded.convert("RGB").tobytes()
            except OSError, UnidentifiedImageError, ValueError, EOFError:
                return None
        return None

    @classmethod
    def _images_safely_unchanged(
        cls,
        first: Any,
        second: Any,
        *,
        before_packet: ObservationPacket | None = None,
        after_packet: ObservationPacket | None = None,
    ) -> bool:
        """Return True when pixels are identical or differ only by a caret blink."""

        if first is None or second is None:
            return False
        if first is second:
            return isinstance(first, (ImageBuffer, bytes))
        if isinstance(first, ImageBuffer) and isinstance(second, ImageBuffer):
            if (
                before_packet is not None
                and after_packet is not None
                and first is before_packet.image
                and second is after_packet.image
            ):
                # This check needs exact equality OR the restricted caret exception.
                # Compute RGB differences once, including padding/alpha semantics.
                diff = cls._image_diff_summary(first, second)
                if diff is None:
                    return False
                if diff[1]["changed_px"] == 0:
                    return True
                return cls._caret_only_reject_reason(before_packet, after_packet, diff=diff) is None
            if first.identical(second):
                return True
        elif isinstance(first, bytes) and isinstance(second, bytes) and first == second:
            return True
        else:
            first_sig = cls._image_rgb_signature(first)
            second_sig = cls._image_rgb_signature(second)
            if first_sig is not None and first_sig == second_sig:
                return True
        if before_packet is not None and after_packet is not None:
            return cls._caret_only_reject_reason(before_packet, after_packet, None) is None
        return False

    @staticmethod
    def _image_rgb_buffer(image: Any) -> ImageBuffer | None:
        if isinstance(image, ImageBuffer):
            return image
        if isinstance(image, bytes):
            from PIL import Image, UnidentifiedImageError

            try:
                with Image.open(io.BytesIO(image)) as decoded:
                    rgb = decoded.convert("RGB")
                    return ImageBuffer.from_rgb(rgb.tobytes(), rgb.width, rgb.height)
            except OSError, UnidentifiedImageError, ValueError, EOFError:
                return None
        return None

    @classmethod
    def _image_diff_summary(
        cls, first: Any, second: Any
    ) -> tuple[tuple[int, int], dict[str, Any]] | None:
        first_buffer = cls._image_rgb_buffer(first)
        second_buffer = cls._image_rgb_buffer(second)
        if first_buffer is None or second_buffer is None:
            return None
        summary = first_buffer.diff_summary(second_buffer)
        if summary is None:
            return None
        return (first_buffer.width, first_buffer.height), summary

    @staticmethod
    def _atspi_window_size(nodes: Sequence[UiNode], screen: Any) -> tuple[int, int] | None:
        if isinstance(screen, Mapping):
            raw = screen.get("window_size")
            if (
                isinstance(raw, Sequence)
                and not isinstance(raw, (str, bytes, bytearray))
                and len(raw) == 2
                and all(type(value) is int and value > 0 for value in raw)
            ):
                return int(raw[0]), int(raw[1])
        for node in nodes:
            if node.role == "window" and node.bounds is not None:
                return node.bounds.width, node.bounds.height
        return None

    @classmethod
    def _caret_only_reject_reason(
        cls,
        packet: ObservationPacket,
        fresh_observation: ObservationPacket,
        proposal: ActionProposal | None = None,
        *,
        diff: tuple[tuple[int, int], dict[str, Any]] | None = None,
    ) -> str | None:
        """Return None only for a tiny caret blink inside the focused editable node."""

        if not cls._same_target_identity(packet.target, fresh_observation.target):
            return "target_identity_changed"
        if diff is None:
            diff = cls._image_diff_summary(packet.image, fresh_observation.image)
        if diff is None:
            return "diff_unavailable"
        (image_width, image_height), summary = diff
        bbox = summary.get("bbox")
        changed_px = summary.get("changed_px")
        if not isinstance(bbox, tuple) or len(bbox) != 4:
            return "invalid_bbox"
        if type(changed_px) is not int or changed_px <= 0:
            return "zero_changed_px"
        x1, y1, x2, y2 = bbox
        if x2 - x1 > 4 or y2 - y1 > 40 or changed_px > 160:
            return "diff_too_large"

        nodes = cls._atspi_nodes(fresh_observation)
        if not nodes:
            return "atspi_empty"
        win_size = cls._atspi_window_size(nodes, fresh_observation.untrusted_screen)
        if win_size is None or image_width <= 0 or image_height <= 0:
            return "window_size_missing"
        win_w, win_h = win_size
        focused_rects: list[tuple[int, int, int, int]] = []
        for node in nodes:
            if "editable" not in node.state or "focused" not in node.state:
                continue
            if node.bounds is None:
                continue
            nx1 = max(0.0, min(1.0, node.bounds.x / win_w))
            ny1 = max(0.0, min(1.0, node.bounds.y / win_h))
            nx2 = max(nx1, min(1.0, (node.bounds.x + node.bounds.width) / win_w))
            ny2 = max(ny1, min(1.0, (node.bounds.y + node.bounds.height) / win_h))
            focused_rects.append(
                (
                    round(nx1 * image_width),
                    round(ny1 * image_height),
                    round(nx2 * image_width),
                    round(ny2 * image_height),
                )
            )
        if not focused_rects:
            return "missing_focused_node"
        if not any(
            rx1 <= x1 and ry1 <= y1 and x2 <= rx2 and y2 <= ry2
            for rx1, ry1, rx2, ry2 in focused_rects
        ):
            return "outside_focused_rect"
        if proposal is not None and proposal.action in _SPATIAL_PLAN_ACTIONS:
            points: tuple[tuple[float, float], ...]
            if proposal.action == "drag":
                if proposal.from_ is None or proposal.to is None:
                    return "drag_coords_missing"
                points = (
                    (proposal.from_.x, proposal.from_.y),
                    (proposal.to.x, proposal.to.y),
                )
            else:
                if proposal.x is None or proposal.y is None:
                    return "spatial_coords_missing"
                points = ((proposal.x, proposal.y),)
            for norm_x, norm_y in points:
                point_x = norm_x * image_width
                point_y = norm_y * image_height
                for rx1, ry1, rx2, ry2 in focused_rects:
                    if rx1 <= point_x <= rx2 and ry1 <= point_y <= ry2:
                        return "click_inside_focused_field"
        return None

    @classmethod
    def _caret_only_change_allowed(
        cls,
        packet: ObservationPacket,
        fresh_observation: ObservationPacket,
        proposal: ActionProposal,
    ) -> bool:
        """Return True only for a tiny caret blink inside the focused editable node."""

        return cls._caret_only_reject_reason(packet, fresh_observation, proposal) is None

    @staticmethod
    def _same_target_identity(first: Target, second: Target) -> bool:
        return (
            first.kind == second.kind
            and first.address == second.address
            and first.connector == second.connector
        )

    @staticmethod
    def _active_identity(context: Mapping[str, Any]) -> tuple[Any, Any] | None:
        active = context.get("active")
        if isinstance(active, Mapping):
            return active.get("address"), active.get("class")
        return None

    @classmethod
    def _rebind_proposal_target(cls, proposal: ActionProposal, target: Target) -> ActionProposal:
        if not cls._same_target_identity(proposal.target, target):
            raise StaleObservationError("stale_target: target identity changed before dispatch")
        if proposal.target == target:
            return proposal
        payload = proposal.model_dump(by_alias=True, exclude_none=True, mode="json")
        payload["target"] = target.model_dump(mode="json", exclude_none=True)
        return ActionProposal.model_validate(payload)

    @classmethod
    def _same_window_context(cls, before: Mapping[str, Any], after: Mapping[str, Any]) -> bool:
        if cls._active_identity(before) != cls._active_identity(after):
            return False
        old, new = before.get("active"), after.get("active")
        if isinstance(old, Mapping) != isinstance(new, Mapping):
            return False
        if isinstance(old, Mapping) and isinstance(new, Mapping):
            if any(old.get(k) != new.get(k) for k in ("rect", "title", "monitor", "workspace")):
                return False
        return before.get("monitors") == after.get("monitors")

    @classmethod
    def _same_scene_context(cls, before: ObservationPacket, after: ObservationPacket) -> bool:
        return cls._same_target_identity(before.target, after.target) and cls._same_window_context(
            before.context, after.context
        )

    @classmethod
    def _same_plan_context(cls, before: ObservationPacket, after: ObservationPacket) -> bool:
        return (
            after.target.observation_seq > before.target.observation_seq
            and cls._same_scene_context(before, after)
        )

    @classmethod
    def _requires_reobservation(
        cls,
        proposal: ActionProposal,
        pre_packet: ObservationPacket,
        fresh_packet: ObservationPacket,
    ) -> bool:
        return (
            proposal.action in _MUTATING_PLAN_ACTIONS
            or not cls._same_plan_context(pre_packet, fresh_packet)
            or pre_packet.untrusted_screen != fresh_packet.untrusted_screen
            or not cls._images_safely_unchanged(pre_packet.image, fresh_packet.image)
        )

    @classmethod
    def _followup_replan_reason(
        cls,
        prior: ActionProposal,
        following: ActionProposal,
        before: ObservationPacket,
        after: ObservationPacket,
        *,
        reobserve: bool,
    ) -> str | None:
        if not cls._same_plan_context(before, after):
            return "target_context_changed"
        if not reobserve or following.action == "wait":
            return None
        if following.action == "type" and verified_editable_click(before, after, prior):
            return None
        return "focus_unverified" if following.action in {"type", "key"} else "screen_changed"

    def _refresh_identical_observation(
        self,
        packet: ObservationPacket,
        probe: Callable[[], dict[str, Any]],
        proposal: ActionProposal,
        initial_context: Mapping[str, Any] | None = None,
    ) -> ObservationPacket | None:
        """Rebind a proposal when a newer frame is same-target and visually stable.

        Continuous capture advances observation sequence numbers even while the
        screen is unchanged. Refreshing the target sequence is safe after
        proving the newer frame has the same target identity and either exact
        pixels or a caret-only blink confined to the focused editable AT-SPI
        node outside a spatial action target; any other change returns None
        and remains a stale rejection.
        """

        initial_target = (
            extract_observation_target(dict(initial_context))
            if initial_context is not None
            else None
        )
        if initial_target is not None:
            init_raw, _ = initial_target
            if (
                init_raw.get("kind") != packet.target.kind
                or init_raw.get("address") != packet.target.address
                or init_raw.get("connector") != packet.target.connector
            ):
                return None

        live = isinstance(self._observer, DaemonObserver)
        for _ in range(1 if live else 8):
            try:
                fresh_observation = self._capture(packet, fresh=True)
            except Exception:
                return None
            if not isinstance(fresh_observation, ObservationPacket):
                self._release(fresh_observation)
                return None
            if fresh_observation.target.observation_seq <= packet.target.observation_seq:
                self._release(fresh_observation)
                return None
            if (
                fresh_observation.target.kind != packet.target.kind
                or fresh_observation.target.address != packet.target.address
                or fresh_observation.target.connector != packet.target.connector
            ):
                self._release(fresh_observation)
                return None
            if live and self._active_identity(packet.context) != self._active_identity(
                fresh_observation.context
            ):
                self._release(fresh_observation)
                return None
            if not self._images_safely_unchanged(packet.image, fresh_observation.image):
                caret_reject = self._caret_only_reject_reason(packet, fresh_observation, proposal)
                if caret_reject is not None:
                    self._last_caret_reject = caret_reject
                    self._release(fresh_observation)
                    return None
                self._last_caret_reject = None
            if live or (
                initial_target is not None
                and initial_target[1] == fresh_observation.target.observation_seq
            ):
                return fresh_observation
            try:
                latest_context = probe()
                latest_target = extract_observation_target(latest_context)
            except Exception:
                self._release(fresh_observation)
                return None
            if latest_target is None:
                self._release(fresh_observation)
                return None
            latest_raw, latest_seq = latest_target
            if (
                latest_raw.get("kind") != fresh_observation.target.kind
                or latest_raw.get("address") != fresh_observation.target.address
                or latest_raw.get("connector") != fresh_observation.target.connector
            ):
                self._release(fresh_observation)
                return None
            if latest_seq == fresh_observation.target.observation_seq:
                return fresh_observation
            self._release(fresh_observation)
        return None

    def _revalidate_before_dispatch(
        self,
        packet: ObservationPacket,
        proposal: ActionProposal,
        probe: Callable[[], dict[str, Any]],
        decision_meta: dict[str, Any],
    ) -> tuple[ObservationPacket, ActionProposal]:
        if not self._same_target_identity(proposal.target, packet.target):
            raise StaleObservationError(
                "stale_target: proposal target identity does not match observation"
            )
        if proposal.target != packet.target:
            raise StaleObservationError(
                "stale_target: proposal target sequence does not match observation"
            )
        fresh_context = probe()
        if decision_meta.get("controller") == "memory_workflow" and (
            fresh_context.get("active") != packet.context.get("active")
            or fresh_context.get("monitors") != packet.context.get("monitors")
            or active_pid(fresh_context) != active_pid(packet.context)
        ):
            raise StaleObservationError("remembered workflow environment changed")
        if isinstance(self._observer, DaemonObserver):
            if self._active_identity(packet.context) != self._active_identity(fresh_context):
                raise StaleObservationError("stale_target: focused window or class changed")
            if proposal.action in {"click", "move", "scroll", "drag", "type", "key"}:
                if not self._same_window_context(packet.context, fresh_context):
                    raise StaleObservationError(
                        "stale_target: window scene changed before dispatch"
                    )
                latest = extract_observation_target(fresh_context)
                if latest is None or latest[1] < packet.target.observation_seq:
                    raise StaleObservationError("stale_target: observation is no longer available")
                if any(
                    latest[0].get(field) != getattr(packet.target, field)
                    for field in ("kind", "address", "connector")
                ):
                    raise StaleObservationError("stale_target: observation target changed")
                if decision_meta.get("controller") in {
                    "atspi_step",
                    "atspi_wizard",
                    "atspi_click",
                    "atspi_scroll_fallback",
                }:
                    raw = fresh_context.get("atspi")
                    active = fresh_context.get("active")
                    if (
                        not isinstance(raw, Mapping)
                        or raw.get("truncated")
                        or not isinstance(raw.get("nodes"), list)
                        or not isinstance(active, Mapping)
                        or fresh_context.get("active") != packet.context.get("active")
                    ):
                        raise StaleObservationError("accessible control observation changed")
                    nodes = sanitize_nodes(raw["nodes"])
                    screen = for_local_model(nodes, window_class=str(active.get("class", "")))
                    if len(nodes) != len(raw["nodes"]) or screen != packet.untrusted_screen:
                        raise StaleObservationError("accessible control observation changed")
                # The daemon compares the original sealed frame with its latest
                # pixels around the action and repeats the check at dispatch.
                return packet, proposal
        try:
            assert_observation_fresh(packet.target, fresh_context=fresh_context)
        except StaleObservationError:
            refreshed = self._refresh_identical_observation(
                packet,
                probe,
                proposal,
                initial_context=fresh_context,
            )
            if refreshed is None:
                raise
            old_packet = packet
            packet = refreshed
            self._release(old_packet)
            proposal = self._rebind_proposal_target(proposal, packet.target)
            decision_meta["refreshed_observation_seq"] = packet.target.observation_seq
        return packet, proposal

    @staticmethod
    def _match_confirmation_resolution(
        records: Sequence[Mapping[str, Any]],
        confirmation_id: str,
    ) -> tuple[str, Mapping[str, Any]] | None:
        for record in reversed(records):
            if record.get("kind") != "confirmation.resolved":
                continue
            data = record.get("data")
            if not isinstance(data, Mapping):
                continue
            if data.get("confirmation_id") != confirmation_id:
                continue
            if data.get("approved") is True:
                if data.get("executed") is True:
                    return "approved", data
                return "approved_failed", data
            return "denied", data
        return None

    def _wait_confirmation(
        self,
        confirmation_id: Any,
    ) -> tuple[str, Mapping[str, Any]] | None:
        if not isinstance(confirmation_id, str) or not confirmation_id:
            return None
        journal_dir = getattr(self._audit, "journal_dir", None)
        if journal_dir is None:
            return None
        journal_path = Path(journal_dir)
        current_file = journal_path / "journal.jsonl"
        tracked_ino: int | None = None
        tracked_offset = 0

        def _snapshot_tail() -> None:
            nonlocal tracked_ino, tracked_offset
            try:
                raw = current_file.read_bytes()
                stat = current_file.stat()
            except OSError:
                tracked_ino = None
                tracked_offset = 0
                return
            tracked_ino = stat.st_ino
            end = raw.rfind(b"\n")
            tracked_offset = end + 1 if end >= 0 else 0

        heartbeat = self._start_heartbeat()
        try:
            deadline = time.monotonic() + self._confirmation_timeout_s
            initialized = False
            while time.monotonic() < deadline:
                if self._stopped():
                    return "stopped", {}
                records: list[dict[str, Any]] = []
                if not initialized:
                    initialized = True
                    _snapshot_tail()
                    try:
                        records = load_daemon_records(journal_path)
                    except Exception:
                        records = []
                else:
                    try:
                        stat = current_file.stat()
                    except OSError:
                        tracked_ino = None
                        tracked_offset = 0
                    else:
                        if tracked_ino != stat.st_ino or stat.st_size < tracked_offset:
                            _snapshot_tail()
                            try:
                                records = load_daemon_records(journal_path)
                            except Exception:
                                records = []
                        elif stat.st_size > tracked_offset:
                            try:
                                with current_file.open("rb") as handle:
                                    handle.seek(tracked_offset)
                                    chunk = handle.read()
                            except OSError:
                                chunk = b""
                            end = chunk.rfind(b"\n")
                            if end >= 0:
                                tracked_offset += end + 1
                                for raw_line in chunk[: end + 1].splitlines():
                                    line = raw_line.decode("utf-8", errors="replace").strip()
                                    if not line:
                                        continue
                                    try:
                                        value = json.loads(line)
                                    except json.JSONDecodeError:
                                        continue
                                    if isinstance(value, dict):
                                        records.append(value)
                match = self._match_confirmation_resolution(records, confirmation_id)
                if match is not None:
                    return match
                if self._stop_event.wait(0.005):
                    return "stopped", {}
            return "timeout", {}
        finally:
            self._stop_heartbeat(heartbeat)

    _repeat_signature = staticmethod(gesture_signature)

    @staticmethod
    def _history_entry(
        proposal: ActionProposal,
        packet: ObservationPacket,
        result_map: Mapping[str, Any],
        verification_name: str,
        reason: str | None = None,
    ) -> dict[str, Any]:
        action_info: dict[str, Any] = {
            "id": proposal.id,
            "action": proposal.action,
            "target_seq": packet.target.observation_seq,
            "effect": proposal.effect,
        }
        # Include non-sensitive spatial parameters so retries do not blindly
        # repeat the same click/scroll; never include typed text or secrets.
        for coord_key in ("x", "y", "dx", "dy"):
            coord_val = getattr(proposal, coord_key, None)
            if isinstance(coord_val, (int, float)) and not isinstance(coord_val, bool):
                action_info[coord_key] = round(float(coord_val), 4)
        for key, point in (("from", proposal.from_), ("to", proposal.to)):
            if point is not None:
                action_info[key] = {"x": round(point.x, 4), "y": round(point.y, 4)}
        for key in ("button", "count", "duration_ms"):
            value = getattr(proposal, key, None)
            if value is not None:
                action_info[key] = value
        entry: dict[str, Any] = {
            "action": action_info,
            "result": {
                "decision": result_map.get("decision"),
                "executed": result_map.get("executed"),
                **({"approval": True} if result_map.get("approval") is True else {}),
            },
            "verification": verification_name,
        }
        # Verifier reasons may contain screen or fixture values. Keep only the outcome.
        return entry

    @staticmethod
    def _atspi_nodes(packet: ObservationPacket, *, screen_only: bool = False) -> tuple[UiNode, ...]:
        sources: list[Any] = []
        if (
            isinstance(packet.untrusted_screen, Mapping)
            and packet.untrusted_screen.get("provenance") == "untrusted_atspi"
        ):
            sources.append(packet.untrusted_screen.get("nodes"))
        raw_ctx = packet.context.get("atspi")
        if not screen_only and isinstance(raw_ctx, Mapping):
            sources.append(raw_ctx.get("nodes"))
        for raw_nodes in sources:
            if isinstance(raw_nodes, Sequence) and not isinstance(
                raw_nodes, (str, bytes, bytearray)
            ):
                nodes = sanitize_nodes(raw_nodes)
                if nodes:
                    return nodes
        return ()

    @classmethod
    def _blocking_dialogs(cls, packet: ObservationPacket) -> frozenset[tuple[str | None, str]]:
        if packet.target.kind != "window":
            return frozenset()
        return frozenset(
            (packet.target.address, node.name)
            for node in cls._atspi_nodes(packet, screen_only=True)
            if node.role == "dialog"
            and {"showing", "visible"}.issubset(node.state)
            and {"modal", "active", "focused"}.intersection(node.state)
        )

    @classmethod
    def _atspi_click_control(
        cls, packet: ObservationPacket, instruction: str
    ) -> tuple[UiNode, float, float] | None:
        intent = _ATSPI_CLICK_INTENT.fullmatch(instruction.strip())
        active = packet.context.get("active")
        screen = packet.untrusted_screen
        if (
            intent is None
            or not isinstance(active, Mapping)
            or not isinstance(screen, Mapping)
            or screen.get("truncated") is True
            or packet.target.kind != "window"
            or packet.target.address != active.get("address")
        ):
            return None
        name = (intent["quoted"] or intent["plain"]).casefold()
        if intent["plain"] and re.search(r"\b(?:and|or|then)\b", name):
            return None
        roles = _ATSPI_CLICK_ROLES.get((intent["role"] or "").lower())
        if roles is None:
            roles = set().union(*_ATSPI_CLICK_ROLES.values())
        nodes = cls._atspi_nodes(packet, screen_only=True)
        roots = [node for node in nodes if node.role in {"window", "frame", "dialog"}]
        if len(roots) > 1:
            return None
        size: tuple[int, int] | None
        if roots:
            root = roots[0]
            if root.name != active.get("title") or root.bounds is None:
                return None
            size = (root.bounds.width, root.bounds.height)
        else:
            size = cls._atspi_window_size(nodes, screen)
        if size is None:
            return None
        width, height = size
        matches = []
        for node in nodes:
            bounds = node.bounds
            if (
                bounds is None
                or node.sensitive
                or node.role not in roles
                or node.name.strip().casefold() != name
                or not {"showing", "visible"}.issubset(node.state)
            ):
                continue
            left, top = max(0, bounds.x), max(0, bounds.y)
            right = min(width, bounds.x + bounds.width)
            bottom = min(height, bounds.y + bounds.height)
            if left >= right or top >= bottom:
                continue
            matches.append(node)
        if len(matches) != 1:
            return None
        node = matches[0]
        point = control_center(node, nodes, size)
        return (node, *point) if point is not None else None

    @classmethod
    def _click_focused_control(
        cls, click: ActionProposal, before: ObservationPacket, fresh: ObservationPacket
    ) -> bool:
        if (
            click.button != "left"
            or click.x is None
            or click.y is None
            or not cls._same_target_identity(before.target, fresh.target)
            or fresh.target.observation_seq <= before.target.observation_seq
            or not cls._same_scene_context(before, fresh)
        ):
            return False
        active = fresh.context.get("active")
        previous = before.context.get("active")
        if not isinstance(active, Mapping) or not isinstance(previous, Mapping):
            return False
        address = active.get("address")
        if not address or previous.get("address") != address:
            return False
        nodes = cls._atspi_nodes(fresh)
        size = cls._atspi_window_size(nodes, fresh.untrusted_screen)
        if size is None:
            return False
        width, height = size
        target = fresh.target
        if target.kind == "window" and target.address == address:
            x, y = click.x * width, click.y * height
        elif target.kind == "monitor":
            rect = active.get("rect")
            if (
                not isinstance(rect, list)
                or len(rect) != 4
                or not all(type(v) is int for v in rect)
            ):
                return False
            left, top, window_width, window_height = rect
            monitors = before.context.get("monitors")
            if not isinstance(monitors, list) or window_width <= 0 or window_height <= 0:
                return False
            monitor = next(
                (
                    m
                    for m in monitors
                    if isinstance(m, Mapping) and m.get("name") == target.connector
                ),
                None,
            )
            if not monitor or not all(type(monitor.get(k)) is int for k in ("x", "y", "w", "h")):
                return False
            scale = monitor.get("scale")
            if not isinstance(scale, (int, float)) or not math.isfinite(scale) or scale <= 0:
                return False
            w, h = monitor["w"] / scale, monitor["h"] / scale
            if monitor.get("transform", 0) in (1, 3, 5, 7):
                w, h = h, w
            x = (monitor["x"] + click.x * w - left) * width / window_width
            y = (monitor["y"] + click.y * h - top) * height / window_height
        else:
            return False
        if not (0 <= x < width and 0 <= y < height):
            return False

        def controls_at_point(candidates: Sequence[UiNode]) -> list[UiNode]:
            return [
                node
                for node in candidates
                if node.bounds
                and not node.sensitive
                and node.role not in {"frame", "window", "application", "panel"}
                and {"visible", "showing"}.issubset(node.state)
                and node.bounds.x <= x < node.bounds.x + node.bounds.width
                and node.bounds.y <= y < node.bounds.y + node.bounds.height
            ]

        previous_controls = controls_at_point(cls._atspi_nodes(before))
        current_controls = controls_at_point(nodes)
        if len(previous_controls) != 1 or len(current_controls) != 1:
            return False
        old, new = previous_controls[0], current_controls[0]
        return (
            (old.role, old.name, old.bounds) == (new.role, new.name, new.bounds)
            and "focused" not in old.state
            and "focused" in new.state
        )

    @classmethod
    def _atspi_scroll_fallback(
        cls,
        packet: ObservationPacket,
        instruction: str,
        action_id: str,
    ) -> ActionProposal | None:
        """Scroll toward a named item, or click it once uniquely visible in its pane.

        This is a narrow deterministic controller used only when the user
        explicitly asks to scroll/select an item that AT-SPI exposes as
        clipped/bound-less inside a known ``scroll pane``. The proposal uses
        ``effect="unknown"`` and flows through normal dispatch so skynetd policy
        still confirms or denies it.
        """

        if not isinstance(instruction, str) or _ATSPI_SCROLL_INTENT.search(instruction) is None:
            return None
        nodes = cls._atspi_nodes(packet)
        if not nodes:
            return None
        win_size = cls._atspi_window_size(nodes, packet.untrusted_screen)
        if win_size is None:
            return None
        panes = [
            (index, node)
            for index, node in enumerate(nodes)
            if node.role == "scroll pane" and node.bounds is not None and not node.sensitive
        ]
        if not panes:
            return None
        win_w, win_h = win_size

        def intersects(first: NodeBounds, second: NodeBounds) -> bool:
            return (
                first.x < second.x + second.width
                and second.x < first.x + first.width
                and first.y < second.y + second.height
                and second.y < first.y + first.height
            )

        lowered = instruction.lower()
        candidates: list[tuple[int, int, UiNode]] = []
        for index, node in enumerate(nodes):
            if (
                node.sensitive
                or not node.name
                or node.role in {"application", "window", "scroll pane", "scroll bar"}
            ):
                continue
            name = node.name.strip()
            if not name:
                continue
            pattern = re.compile(r"(?<![0-9a-z])" + re.escape(name.lower()) + r"(?![0-9a-z])")
            if pattern.search(lowered) is None:
                continue
            candidates.append((-len(name), index, node))
        candidates.sort(key=lambda item: (item[0], item[1]))
        click_clause = re.fullmatch(
            r"(?:in [\w -]+, )?scroll(?: [\w -]+)? and (?:click|select) (?:the )?"
            r'(?:"([\w -]+)"|([\w-]+))\.?',
            instruction.strip(),
            re.I,
        )
        click_name = (click_clause[1] or click_clause[2]).casefold() if click_clause else None

        for _, target_index, target_node in candidates:
            for pane_index, pane in panes:
                if pane.bounds is None or target_index <= pane_index:
                    continue
                visible_indices = [
                    index
                    for index, other in enumerate(nodes)
                    if other is not target_node
                    and other.role == target_node.role
                    and other.bounds is not None
                    and intersects(other.bounds, pane.bounds)
                ]
                if not visible_indices:
                    # Without a visible sibling of the same role we cannot
                    # establish that the node belongs to this pane's content.
                    continue
                if target_node.bounds is not None:
                    if intersects(target_node.bounds, pane.bounds):
                        b = target_node.bounds
                        p = pane.bounds
                        if (
                            click_name == target_node.name.strip().casefold()
                            and len(panes) == 1
                            and sum(n.name.strip().casefold() == click_name for n in nodes) == 1
                            and target_node.role in {"button", "push button", "list item", "link"}
                            and p.x <= b.x < b.x + b.width <= p.x + p.width
                            and p.y <= b.y < b.y + b.height <= p.y + p.height
                        ):
                            point = control_center(target_node, nodes, win_size)
                            if point is not None:
                                return ActionProposal.model_validate(
                                    {
                                        "v": 1,
                                        "id": action_id,
                                        "action": "click",
                                        "target": packet.target,
                                        "x": point[0],
                                        "y": point[1],
                                        "button": "left",
                                        "count": 1,
                                        "effect": "unknown",
                                        "timeout_ms": 1500,
                                    }
                                )
                        continue
                    # Ignore normal widgets elsewhere in the window that only
                    # happen to share a role with the pane's visible children.
                    if not (
                        target_node.bounds.x < pane.bounds.x + pane.bounds.width
                        and pane.bounds.x < target_node.bounds.x + target_node.bounds.width
                        and target_node.bounds.y >= pane.bounds.y - pane.bounds.height
                        and target_node.bounds.y + target_node.bounds.height
                        <= pane.bounds.y + 2 * pane.bounds.height
                    ):
                        continue
                if target_index < min(visible_indices):
                    direction = -1.0
                else:
                    direction = 1.0
                center_x = (pane.bounds.x + pane.bounds.width / 2) / win_w
                center_y = (pane.bounds.y + pane.bounds.height / 2) / win_h
                payload = {
                    "v": 1,
                    "id": action_id,
                    "action": "scroll",
                    "target": packet.target.model_dump(mode="json", exclude_none=True),
                    "x": round(max(0.0, min(1.0, center_x)), 6),
                    "y": round(max(0.0, min(1.0, center_y)), 6),
                    "dx": 0.0,
                    "dy": direction * _ATSPI_SCROLL_NOTCHES,
                    "effect": "unknown",
                    "timeout_ms": 1500,
                }
                try:
                    return ActionProposal.model_validate(payload)
                except ValueError:
                    return None
        return None

    def run_instruction(
        self,
        instruction: str,
        *,
        expects: Sequence[Expect] | Expect | None = None,
        action_history: Sequence[Mapping[str, Any]] | None = None,
        wait_for_confirmation: bool = True,
        continuation: VisualCheckpoint | None = None,
        reset_metrics: bool = True,
    ) -> LoopResult:
        try:
            return self._run_instruction(
                instruction,
                expects=expects,
                action_history=action_history,
                wait_for_confirmation=wait_for_confirmation,
                continuation=continuation,
                reset_metrics=reset_metrics,
            )
        finally:
            clear = getattr(self._model, "clear_preparation_cache", None)
            if callable(clear):
                clear()

    def _run_instruction(
        self,
        instruction: str,
        *,
        expects: Sequence[Expect] | Expect | None = None,
        action_history: Sequence[Mapping[str, Any]] | None = None,
        wait_for_confirmation: bool = True,
        continuation: VisualCheckpoint | None = None,
        reset_metrics: bool = True,
    ) -> LoopResult:
        if reset_metrics:
            self.metrics.clear()
        self.checkpoint = None
        self.telemetry = (
            continuation.telemetry.model_copy(deep=True) if continuation else TaskTelemetry()
        )
        if continuation:
            self.telemetry.continuation_attempts += 1
        started = time.monotonic()
        step_budget = (
            min(self._max_steps, continuation.remaining_steps) if continuation else self._max_steps
        )
        deadline = (
            min(started + self._max_seconds, continuation.deadline)
            if continuation
            else started + self._max_seconds
        )
        previous_actions = continuation.executed_actions if continuation else 0
        previous_approvals = continuation.approvals if continuation else 0
        self._action_seq = max(self._action_seq, previous_actions)
        if not isinstance(instruction, str) or not instruction.strip():
            return LoopResult(
                ok=False,
                error="instruction must be a non-empty string",
                latency_ms=self._elapsed_ms(started),
            )
        expected_list: tuple[Expect, ...]
        if expects is None:
            expected_list = ()
        elif isinstance(
            expects,
            (WindowClass, TitleContains, Workspace, FixtureState, FrameStable),
        ):
            expected_list = (expects,)
        else:
            expected_list = tuple(expects)

        reset_pointer = getattr(self._model, "reset_jedi_pointer", None)
        if callable(reset_pointer):
            reset_pointer()
        memory = TaskMemory(continuation.history if continuation else action_history or ())
        if continuation:
            memory.append({"event": "task_resumed"})
        history = memory.history
        forget_model_history = getattr(self._model, "forget_scene_history", None)

        def forget_scene() -> None:
            memory.new_scene()
            if callable(forget_model_history):
                forget_model_history()

        def forget_changed_scene(before: ObservationPacket, after: ObservationPacket) -> None:
            if (
                not self._same_scene_context(before, after)
                or before.untrusted_screen != after.untrusted_screen
                or not self._images_safely_unchanged(
                    before.image, after.image, before_packet=before, after_packet=after
                )
            ):
                forget_scene()

        model_calls = 0
        executed_actions = 0
        error_retries = 0
        stale_retries = 0
        approvals = 0
        current_observation: ObservationPacket | None = None
        route_kind = "visual"
        unverified_click = False
        draft_goal = is_draft_goal(instruction) and bool(expected_list)
        field_goal = is_single_field_goal(instruction) and bool(expected_list)
        wizard = FormWizard.parse(instruction) if not continuation and not action_history else None
        bounded_goal = draft_goal or field_goal
        control_stage = 0
        control_identity = None
        search_stage = 0
        control_window: str | None = None
        control_failed = False
        typed_controls: set[str] = set()
        control_fields_started = False
        recovery_used = False
        recovery_scene_changed = False
        known_dialogs: frozenset[tuple[str | None, str]] | None = None

        def dialog_handoff(packet: ObservationPacket) -> LoopResult:
            self._release(packet)
            self._call_state("idle")
            return LoopResult(
                ok=False,
                model_calls=model_calls,
                executed_actions=executed_actions,
                retries=error_retries,
                route_kind=route_kind,
                error="ask_user: unexpected dialog requires review",
                needs_user=True,
                ask_user=True,
                approvals=approvals,
                latency_ms=self._elapsed_ms(started),
                details={"failure_category": "unexpected_dialog"},
            )

        def audit_failed(packet: ObservationPacket) -> LoopResult:
            self._release(packet)
            self._call_state("paused")
            return LoopResult(
                ok=False,
                state="paused",
                model_calls=model_calls,
                executed_actions=executed_actions,
                error="audit_error: cannot persist action outcome",
                needs_user=True,
                latency_ms=self._elapsed_ms(started),
            )

        def unknown_outcome(packet: ObservationPacket, message: str) -> LoopResult:
            if self._audit is not None and hasattr(self._audit, "replay"):
                try:
                    self._audit.replay()
                except Exception:
                    return audit_failed(packet)
            self._release(packet)
            self._call_state("paused")
            return LoopResult(
                ok=False,
                state="paused",
                model_calls=model_calls,
                executed_actions=executed_actions,
                retries=max(0, attempt),
                error=message,
                needs_user=True,
                approvals=approvals,
                latency_ms=self._elapsed_ms(started),
            )

        def known_recovery_boundary() -> bool:
            if executed_actions == 0:
                return True
            last_action: dict[str, Any] = next(
                (entry for entry in reversed(history) if "action" in entry), {}
            )
            return (
                any(not isinstance(expect, FrameStable) for expect in expected_list)
                and last_action.get("verification") == "in_progress"
                and not unverified_click
                and not bounded_goal
                and not control_fields_started
                and not typed_controls
                and not search_stage
                and not control_stage
                and error_retries == 0
            )

        def model_down(packet: ObservationPacket) -> LoopResult:
            # Only preserve a task at a known execution boundary. Never reset
            # the original planning, action or elapsed-time budget.
            remaining_steps = min(step_budget - executed_actions, step_budget - step - 1)
            if (
                not self._stopped()
                and time.monotonic() < deadline
                and remaining_steps > 0
                and not recovery_scene_changed
                and known_recovery_boundary()
            ):
                memory.new_scene()
                self.checkpoint = VisualCheckpoint(
                    scene=scene_fingerprint(packet),
                    observation_seq=packet.target.observation_seq,
                    deadline=deadline,
                    remaining_steps=remaining_steps,
                    executed_actions=previous_actions + executed_actions,
                    approvals=previous_approvals + approvals,
                    history=tuple(history),
                    telemetry=self.telemetry.model_copy(deep=True),
                )
            self._release(packet)
            self._call_state("paused")
            return LoopResult(
                ok=False,
                state="paused",
                model_calls=model_calls,
                executed_actions=executed_actions,
                retries=error_retries,
                route_kind=route_kind,
                error=(
                    "stopped during model recovery"
                    if self._stopped()
                    else "ask_user: recovery scene changed"
                    if recovery_scene_changed
                    else "model_unavailable: visual actions paused until the local server returns"
                ),
                needs_user=True,
                ask_user=True,
                approvals=approvals,
                latency_ms=self._elapsed_ms(started),
            )

        def retry_after_model_outage(packet: ObservationPacket) -> ObservationPacket | None:
            nonlocal recovery_used, recovery_scene_changed
            if (
                recovery_used
                or step + 1 >= step_budget
                or self._stopped()
                or not known_recovery_boundary()
            ):
                return None
            recovery_used = True
            if not inspect.iscoroutinefunction(getattr(self._model, "health", None)):
                return None
            self.telemetry.recovery_attempts += 1
            if not self._wait_for_model_recovery(deadline):
                return None
            try:
                fresh = self._capture(packet, fresh=True)
            except Exception:
                return None
            if (
                self._stopped()
                or time.monotonic() >= deadline
                or fresh.target.observation_seq <= packet.target.observation_seq
                or not self._same_scene_context(packet, fresh)
                or packet.untrusted_screen != fresh.untrusted_screen
                or not self._images_safely_unchanged(
                    packet.image, fresh.image, before_packet=packet, after_packet=fresh
                )
            ):
                recovery_scene_changed = not self._stopped() and time.monotonic() < deadline
                self._release(fresh)
                return None
            # No action was submitted by the failed inference/health check.
            # Discard any pending model-side pointer/action-line state.
            reset = getattr(self._model, "reset_jedi_pointer", None)
            if callable(reset):
                reset()
            self.telemetry.recovery_successes += 1
            memory.append({"event": "model_recovered"})
            self._release(packet)
            return fresh

        def budget_result(packet: ObservationPacket | None, reason: str) -> LoopResult:
            self._release(packet)
            self._call_state("idle")
            return LoopResult(
                ok=False,
                model_calls=model_calls,
                executed_actions=executed_actions,
                retries=error_retries,
                route_kind=route_kind,
                error=reason,
                needs_user=True,
                ask_user=True,
                approvals=approvals,
                latency_ms=self._elapsed_ms(started),
            )

        def repeat_result(
            packet: ObservationPacket,
            count: int,
            decision_meta: dict[str, Any],
            *,
            suppressed: bool,
        ) -> LoopResult:
            self._release(packet)
            self._call_state("idle")
            return LoopResult(
                ok=False,
                state="idle",
                model_calls=model_calls,
                executed_actions=executed_actions,
                retries=error_retries,
                route_kind=route_kind,
                error="ask_user: repeated_no_state_change",
                verification="mismatch",
                needs_user=True,
                ask_user=True,
                approvals=approvals,
                latency_ms=self._elapsed_ms(started),
                details={
                    "model": decision_meta,
                    "repeat_no_change_count": count,
                    "dispatch_suppressed": suppressed,
                },
            )

        plan_limit = 1 if continuation else _PLAN_MAX_ACTIONS
        workflow_attempted = False
        for step in range(step_budget):
            attempt = error_retries
            if executed_actions >= step_budget:
                return budget_result(current_observation, "step budget exhausted")
            if time.monotonic() >= deadline:
                return budget_result(current_observation, "time budget exhausted")
            if self._stopped():
                self._release(current_observation)
                return LoopResult(
                    ok=False,
                    state="paused",
                    model_calls=model_calls,
                    executed_actions=executed_actions,
                    retries=max(0, attempt),
                    route_kind="visual",
                    error="stopped before attempt",
                    latency_ms=self._elapsed_ms(started),
                )
            self._call_state("observing")
            if current_observation is None:
                try:
                    current_observation = self._capture(
                        instruction,
                        [dict(item) for item in history],
                        after_seq=continuation.observation_seq
                        if continuation and step == 0
                        else None,
                    )
                except Exception as exc:
                    return LoopResult(
                        ok=False,
                        model_calls=model_calls,
                        executed_actions=executed_actions,
                        retries=max(0, attempt),
                        route_kind="visual",
                        error=f"observation_failed: {exc}",
                        latency_ms=self._elapsed_ms(started),
                    )
            packet = current_observation
            current_observation = None
            if self._stopped():
                self._release(packet)
                return LoopResult(
                    ok=False,
                    state="paused",
                    model_calls=model_calls,
                    executed_actions=executed_actions,
                    retries=max(0, attempt),
                    route_kind="visual",
                    error="stopped during observe",
                    latency_ms=self._elapsed_ms(started),
                )

            if continuation is not None and step == 0:
                if (
                    packet.target.observation_seq <= continuation.observation_seq
                    or scene_fingerprint(packet) != continuation.scene
                ):
                    self._release(packet)
                    self._call_state("paused")
                    return LoopResult(
                        ok=False,
                        state="paused",
                        error="ask_user: continuation scene changed",
                        needs_user=True,
                        ask_user=True,
                        latency_ms=self._elapsed_ms(started),
                    )
                self.telemetry.continuation_accepted += 1
            self._call_state("proposing")
            handoff_result = self._maybe_handoff(
                packet,
                model_calls=model_calls,
                executed_actions=executed_actions,
                retries=max(0, attempt),
                approvals=approvals,
                started=started,
            )
            if handoff_result is not None:
                return handoff_result
            dialogs = self._blocking_dialogs(packet)
            if known_dialogs is not None and dialogs - known_dialogs:
                return dialog_handoff(packet)
            known_dialogs = dialogs
            route_kind = "visual"
            recovered_stale = False
            decision_meta: dict[str, Any] = {}

            plan: list[ActionProposal] = []
            if self._router is not None:
                with self.metrics.span(
                    "route", frame_id=str(packet.target.observation_seq), scope="structured"
                ) as span:
                    route = self._router.route(
                        instruction,
                        target=packet.target.model_dump(mode="json", exclude_none=True),
                        context=dict(packet.context),
                        action_id_prefix=f"act-{self._action_seq + 1}",
                    )
                    span.attributes["kind"] = route.kind
                if route.kind == "rejected":
                    self._release(packet)
                    return LoopResult(
                        ok=False,
                        model_calls=model_calls,
                        executed_actions=executed_actions,
                        retries=max(0, attempt),
                        route_kind="rejected",
                        error=route.reason or "intent_rejected",
                        latency_ms=self._elapsed_ms(started),
                    )
                if route.kind == "structured" and route.proposal is not None:
                    if route.proposal.target != packet.target:
                        self._release(packet)
                        return LoopResult(
                            ok=False,
                            model_calls=model_calls,
                            executed_actions=executed_actions,
                            retries=max(0, attempt),
                            route_kind="structured",
                            error=(
                                "stale_target: structured proposal does not "
                                "match observation target"
                            ),
                            latency_ms=self._elapsed_ms(started),
                        )
                    plan = [route.proposal]
                    route_kind = "structured"
                    decision_meta = {"intent_id": route.intent_id}
                else:
                    route_kind = "fallback_vision"
            if not plan and wizard is not None:
                candidate = wizard.propose(packet, f"act-{self._action_seq + 1}")
                if candidate is not None:
                    plan = [candidate]
                    route_kind = "atspi"
                    decision_meta = {"controller": "atspi_wizard", "effect": "unknown"}
                elif not executed_actions:
                    wizard = None
                else:
                    return budget_result(packet, "ask_user: wizard_progress_unverified")
            if (
                not plan
                and expected_list
                and not control_failed
                and (
                    control_identity is None
                    or self._active_identity(packet.context) == control_identity
                )
                and (control_window is None or packet.target.address == control_window)
            ):
                with self.metrics.span(
                    "route", frame_id=str(packet.target.observation_seq), scope="atspi_step"
                ) as span:
                    candidate = control_step(
                        packet,
                        instruction,
                        f"act-{self._action_seq + 1}",
                        search_stage,
                        draft_stage=control_stage if draft_goal else 0,
                        field_stage=control_stage if field_goal else 0,
                        completed_fields=typed_controls,
                    )
                    span.attributes["matched"] = candidate is not None
                if candidate is not None:
                    plan = [candidate]
                    route_kind = "atspi"
                    decision_meta = {"controller": "atspi_step", "effect": "unknown"}
            if (bounded_goal or control_fields_started) and not plan:
                self._release(packet)
                self._call_state("idle")
                return LoopResult(
                    ok=False,
                    state="idle",
                    model_calls=model_calls,
                    executed_actions=executed_actions,
                    retries=error_retries,
                    route_kind="atspi",
                    error="ask_user: draft_progress_unverified"
                    if draft_goal
                    else "ask_user: field_progress_unverified",
                    needs_user=True,
                    ask_user=True,
                    approvals=approvals,
                    latency_ms=self._elapsed_ms(started),
                )
            atspi_click = None
            if not plan and not executed_actions:
                # The observation already contains the daemon's 150 ms AT-SPI lookup.
                with self.metrics.span(
                    "route", frame_id=str(packet.target.observation_seq), scope="atspi_click"
                ) as span:
                    atspi_click = self._atspi_click_control(packet, instruction)
                    span.attributes["matched"] = atspi_click is not None
                if atspi_click is not None:
                    _, x, y = atspi_click
                    plan = [
                        ActionProposal.model_validate(
                            {
                                "v": 1,
                                "id": f"act-{self._action_seq + 1}",
                                "action": "click",
                                "target": packet.target,
                                "x": x,
                                "y": y,
                                "button": "left",
                                "count": 1,
                                "effect": "unknown",
                                "timeout_ms": 1500,
                            }
                        )
                    ]
                    route_kind = "atspi"
                    decision_meta = {"controller": "atspi_click", "effect": "unknown"}
            if not plan:
                with self.metrics.span(
                    "route", frame_id=str(packet.target.observation_seq), scope="atspi_scroll"
                ) as span:
                    scroll_fallback = self._atspi_scroll_fallback(
                        packet,
                        instruction,
                        f"act-{self._action_seq + 1}",
                    )
                    span.attributes["matched"] = scroll_fallback is not None
                if scroll_fallback is not None:
                    plan = [scroll_fallback]
                    route_kind = "atspi"
                    decision_meta = {
                        "controller": "atspi_scroll_fallback",
                        "effect": "unknown",
                    }
            workflow = None
            if (
                not plan
                and not workflow_attempted
                and not continuation
                and not executed_actions
                and not model_calls
                and self._contextual_memory is not None
            ):
                workflow_attempted = True
                try:
                    if self._contextual_memory.enabled():
                        workflow = workflow_identity(packet, instruction, expected_list)
                        keys = self._contextual_memory.workflow(*workflow) if workflow else None
                        if keys:
                            plan = [
                                ActionProposal.model_validate(
                                    {
                                        "v": 1,
                                        "id": f"act-{self._action_seq + 1}",
                                        "action": "key",
                                        "target": packet.target,
                                        "keys": list(keys),
                                        "effect": "unknown",
                                        "timeout_ms": 1500,
                                    }
                                )
                            ]
                            decision_meta = {"controller": "memory_workflow"}
                except OSError, sqlite3.Error, ValueError:
                    workflow = None
            if not plan:
                try:
                    model_calls += 1
                    t_model_start = time.monotonic()
                    decisions, decision_meta = self._model_plan(
                        packet,
                        instruction=instruction,
                        history=history,
                        attempt=attempt,
                        max_actions=min(plan_limit, step_budget - executed_actions),
                        remaining_seconds=max(0.0, deadline - time.monotonic()),
                    )
                    decision_meta["model_ms"] = round(
                        (time.monotonic() - t_model_start) * 1000.0, 3
                    )
                    plan = [decision.proposal for decision in decisions]
                    if len(plan) == 1 and expected_list:
                        plan[0] = align_slider(packet, instruction, plan[0])
                except ModelDecisionCancelled, ModelCancelledError:
                    self._release(packet)
                    return LoopResult(
                        ok=False,
                        state="paused",
                        model_calls=model_calls,
                        executed_actions=executed_actions,
                        retries=max(0, attempt),
                        route_kind=route_kind,
                        error="stopped during inference",
                        latency_ms=self._elapsed_ms(started),
                    )
                except TimeoutError:
                    return budget_result(packet, "time budget exhausted")
                except ModelPlanFailure:
                    return budget_result(packet, "ask_user: model declared task failure")
                except ModelUnavailableError, ModelTimeoutError:
                    recovered = retry_after_model_outage(packet)
                    if recovered is not None:
                        current_observation = recovered
                        plan_limit = 1
                        continue
                    if time.monotonic() >= deadline:
                        return budget_result(packet, "time budget exhausted")
                    return model_down(packet)
                except (InvalidModelProposal, StaleObservationError, ModelError) as exc:
                    if self._stopped():
                        self._release(packet)
                        return LoopResult(
                            ok=False,
                            state="paused",
                            model_calls=model_calls,
                            executed_actions=executed_actions,
                            retries=max(0, attempt),
                            route_kind=route_kind,
                            error="stopped during inference",
                            latency_ms=self._elapsed_ms(started),
                        )
                    if error_retries < self._max_retries and step + 1 < step_budget:
                        error_retries += 1
                        # Carry only evidence from an unchanged scene into the retry.
                        memory.append(
                            {
                                "event": "stale_observation"
                                if isinstance(exc, StaleObservationError)
                                else "model_proposal_rejected"
                            }
                        )
                        self._release(packet)
                        try:
                            current_observation = self._capture(packet, fresh=True)
                            forget_changed_scene(packet, current_observation)
                        except Exception as fresh_exc:
                            return LoopResult(
                                ok=False,
                                model_calls=model_calls,
                                executed_actions=executed_actions,
                                retries=error_retries,
                                route_kind=route_kind,
                                error=f"fresh_observation_failed: {fresh_exc}",
                                latency_ms=self._elapsed_ms(started),
                            )
                        continue
                    self._release(packet)
                    return LoopResult(
                        ok=False,
                        model_calls=model_calls,
                        executed_actions=executed_actions,
                        retries=max(0, attempt),
                        route_kind=route_kind,
                        error=f"ask_user: {exc}",
                        needs_user=True,
                        ask_user=True,
                        approvals=approvals,
                        latency_ms=self._elapsed_ms(started),
                    )
            if not plan:
                self._release(packet)
                return LoopResult(
                    ok=False,
                    model_calls=model_calls,
                    executed_actions=executed_actions,
                    retries=max(0, attempt),
                    route_kind=route_kind,
                    error="empty_action_plan",
                    latency_ms=self._elapsed_ms(started),
                )

            wizard_action = decision_meta.get("controller") == "atspi_wizard"
            task_mode = bool(expected_list) or wizard_action
            plan_failure: Mismatch | Unknown | None = None
            last_result_map: dict[str, Any] = {}
            made_progress = False
            action_line_committed = False
            plan_start_actions = executed_actions
            deferred_followup = False
            for plan_index, original_proposal in enumerate(plan):
                if executed_actions >= step_budget:
                    return budget_result(packet, "step budget exhausted")
                if time.monotonic() >= deadline:
                    return budget_result(packet, "time budget exhausted")
                if plan_index > 0:
                    handoff_result = self._maybe_handoff(
                        packet,
                        model_calls=model_calls,
                        executed_actions=executed_actions,
                        retries=max(0, attempt),
                        approvals=approvals,
                        started=started,
                    )
                    if handoff_result is not None:
                        return handoff_result
                try:
                    proposal = self._rebind_proposal_target(original_proposal, packet.target)
                except StaleObservationError as exc:
                    self._release(packet)
                    return LoopResult(
                        ok=False,
                        model_calls=model_calls,
                        executed_actions=executed_actions,
                        retries=max(0, attempt),
                        route_kind=route_kind,
                        error=str(exc),
                        approvals=approvals,
                        latency_ms=self._elapsed_ms(started),
                    )
                if self._stopped():
                    self._release(packet)
                    return LoopResult(
                        ok=False,
                        state="paused",
                        model_calls=model_calls,
                        executed_actions=executed_actions,
                        retries=max(0, attempt),
                        route_kind=route_kind,
                        error="stopped before dispatch",
                        approvals=approvals,
                        latency_ms=self._elapsed_ms(started),
                    )
                probe = self._pre_dispatch_probe or self._daemon.get_context
                t_reval_start = time.monotonic()
                try:
                    before_revalidation = packet
                    packet, proposal = self._revalidate_before_dispatch(
                        packet,
                        proposal,
                        probe,
                        decision_meta,
                    )
                    if packet is not before_revalidation:
                        handoff_result = self._maybe_handoff(
                            packet,
                            model_calls=model_calls,
                            executed_actions=executed_actions,
                            retries=max(0, attempt),
                            approvals=approvals,
                            started=started,
                        )
                        if handoff_result is not None:
                            return handoff_result
                    if packet is not before_revalidation and (
                        not self._same_scene_context(before_revalidation, packet)
                        or before_revalidation.untrusted_screen != packet.untrusted_screen
                    ):
                        forget_scene()
                    if (
                        decision_meta.get("controller") == "atspi_step"
                        and control_step(
                            packet,
                            instruction,
                            proposal.id,
                            search_stage,
                            draft_stage=control_stage if draft_goal else 0,
                            field_stage=control_stage if field_goal else 0,
                            completed_fields=typed_controls,
                        )
                        != proposal
                    ):
                        raise StaleObservationError("accessible control changed")
                    if wizard_action and (
                        wizard is None or wizard.propose(packet, proposal.id) != proposal
                    ):
                        raise StaleObservationError("wizard control changed")
                    if decision_meta.get("controller") == "memory_workflow":
                        try:
                            current = workflow_identity(packet, instruction, expected_list)
                            valid = (
                                current is not None
                                and current == workflow
                                and self._contextual_memory is not None
                                and self._contextual_memory.workflow(*current)
                                == tuple(proposal.keys or ())
                            )
                        except OSError, sqlite3.Error, ValueError:
                            valid = False
                        if not valid:
                            raise StaleObservationError("remembered workflow changed")
                    decision_meta["reval_ms"] = round(
                        (time.monotonic() - t_reval_start) * 1000.0, 3
                    )
                    if self._last_caret_reject is not None:
                        decision_meta["caret_reject"] = self._last_caret_reject
                except StaleObservationError as exc:
                    decision_meta["reval_ms"] = round(
                        (time.monotonic() - t_reval_start) * 1000.0, 3
                    )
                    if self._last_caret_reject is not None:
                        decision_meta["caret_reject"] = self._last_caret_reject
                    same_identity = self._same_target_identity(proposal.target, packet.target)
                    can_retry = (
                        same_identity
                        and stale_retries < min(1, self._max_retries)
                        and step + 1 < step_budget
                    )
                    if can_retry:
                        released_packet = False
                        try:
                            fresh_context = probe()
                            latest_target = extract_observation_target(fresh_context)
                        except Exception:
                            latest_target = None
                        if latest_target is not None:
                            latest_raw, _latest_seq = latest_target
                            same_identity = (
                                latest_raw.get("kind") == packet.target.kind
                                and latest_raw.get("address") == packet.target.address
                                and latest_raw.get("connector") == packet.target.connector
                            )
                        else:
                            same_identity = False
                        if same_identity:
                            self._release(packet)
                            released_packet = True
                            try:
                                current_observation = self._capture(
                                    instruction, [dict(item) for item in history]
                                )
                            except Exception as fresh_exc:
                                return LoopResult(
                                    ok=False,
                                    model_calls=model_calls,
                                    executed_actions=executed_actions,
                                    retries=error_retries + 1,
                                    route_kind=route_kind,
                                    error=f"fresh_observation_failed: {fresh_exc}",
                                    approvals=approvals,
                                    latency_ms=self._elapsed_ms(started),
                                )
                            if self._same_target_identity(
                                current_observation.target, proposal.target
                            ) and self._active_identity(
                                current_observation.context
                            ) == self._active_identity(packet.context):
                                stale_retries += 1
                                self.telemetry.stale_recoveries += 1
                                forget_changed_scene(packet, current_observation)
                                memory.append({"event": "stale_observation"})
                                recovered_stale = True
                                break
                            self._release(current_observation)
                            current_observation = None
                        if not released_packet:
                            self._release(packet)
                    else:
                        self._release(packet)
                    return LoopResult(
                        ok=False,
                        model_calls=model_calls,
                        executed_actions=executed_actions,
                        retries=error_retries,
                        route_kind=route_kind,
                        error=str(exc),
                        approvals=approvals,
                        latency_ms=self._elapsed_ms(started),
                    )
                except Exception as exc:
                    self._release(packet)
                    return LoopResult(
                        ok=False,
                        model_calls=model_calls,
                        executed_actions=executed_actions,
                        retries=error_retries,
                        route_kind=route_kind,
                        error=str(exc),
                        approvals=approvals,
                        latency_ms=self._elapsed_ms(started),
                    )
                if self._stopped():
                    self._release(packet)
                    return LoopResult(
                        ok=False,
                        state="paused",
                        model_calls=model_calls,
                        executed_actions=executed_actions,
                        retries=max(0, attempt),
                        route_kind=route_kind,
                        error="stopped before dispatch",
                        approvals=approvals,
                        latency_ms=self._elapsed_ms(started),
                    )

                # A cached plan may outlive the model process between steps.
                health = getattr(self._model, "health", None)
                if route_kind not in {"structured", "atspi"} and callable(health):
                    ready = False
                    try:
                        report = health()
                        if inspect.isawaitable(report):
                            report = _run_awaitable(
                                asyncio.wait_for(
                                    report, timeout=min(1.0, max(0.0, deadline - time.monotonic()))
                                )
                            )
                        ready = isinstance(report, Mapping) and report.get("status") == "ok"
                    except ModelError, OSError, TimeoutError:
                        pass
                    if not ready:
                        recovered = retry_after_model_outage(packet)
                        if recovered is not None:
                            current_observation = recovered
                            recovered_stale = True
                            break
                        if time.monotonic() >= deadline:
                            return budget_result(packet, "time budget exhausted")
                        return model_down(packet)
                if self._stopped():
                    self._release(packet)
                    return LoopResult(
                        ok=False,
                        state="paused",
                        error="stopped before dispatch",
                        model_calls=model_calls,
                        executed_actions=executed_actions,
                    )

                if time.monotonic() >= deadline:
                    return budget_result(packet, "time budget exhausted")
                repeated_failures = memory.repeated_failure(proposal)
                if repeated_failures:
                    self.telemetry.suppressed_dispatches += 1
                    return repeat_result(packet, repeated_failures, decision_meta, suppressed=True)
                self._action_seq += 1
                wire_action = proposal.model_dump(by_alias=True, exclude_none=True, mode="json")
                if self._audit is not None and hasattr(self._audit, "before_propose"):
                    try:
                        self._audit.before_propose(
                            session_id=self._session_id,
                            action_id=proposal.id,
                            action=wire_action,
                            target=packet.target.model_dump(mode="json", exclude_none=True),
                        )
                    except Exception as exc:
                        self._release(packet)
                        return LoopResult(
                            ok=False,
                            model_calls=model_calls,
                            executed_actions=executed_actions,
                            retries=max(0, attempt),
                            route_kind=route_kind,
                            state="paused",
                            error=f"audit_error: {exc}",
                            approvals=approvals,
                            latency_ms=self._elapsed_ms(started),
                        )
                if proposal.action in _SPATIAL_PLAN_ACTIONS or proposal.action == "type":
                    self._call_state("pointing")
                self._call_state("acting")
                # Audit I/O, inference, and ownership revocation can race dispatch.
                guard_blocked = self._execution_guard is not None and not self._execution_guard()
                if self._stopped() or guard_blocked:
                    self._release(packet)
                    if self._audit is not None and hasattr(self._audit, "after_result"):
                        self._audit.after_result(
                            session_id=self._session_id,
                            action_id=proposal.id,
                            ok=False,
                            error_code="injection_suspended",
                        )
                    return LoopResult(
                        ok=False,
                        state="paused",
                        model_calls=model_calls,
                        executed_actions=executed_actions,
                        retries=error_retries,
                        route_kind=route_kind,
                        error="stopped before dispatch",
                        approvals=approvals,
                        latency_ms=self._elapsed_ms(started),
                    )
                if time.monotonic() >= deadline:
                    if self._audit is not None and hasattr(self._audit, "after_result"):
                        try:
                            self._audit.after_result(
                                session_id=self._session_id,
                                action_id=proposal.id,
                                ok=False,
                                error_code="time_budget_exhausted",
                            )
                        except Exception:
                            return audit_failed(packet)
                    return budget_result(packet, "time budget exhausted")
                rpc_started = time.monotonic()
                try:
                    with self.metrics.span(
                        "dispatch",
                        action_id=proposal.id,
                        frame_id=str(packet.target.observation_seq),
                    ) as span:
                        response = self._daemon.propose(wire_action)
                        request = response.get("id") if isinstance(response, Mapping) else None
                        span.request_id = request if isinstance(request, str) else None
                        span.attributes["ok"] = (
                            isinstance(response, Mapping) and response.get("ok") is True
                        )
                except Exception as exc:
                    return unknown_outcome(packet, f"daemon_error: {type(exc).__name__}")
                proposal_rpc_ms = self._elapsed_ms(rpc_started)
                request = response.get("id") if isinstance(response, Mapping) else None
                request_id = request if isinstance(request, str) else None
                self.metrics.bind_frame(str(packet.target.observation_seq), proposal.id, request_id)
                if self._stopped():
                    self._release(packet)
                    return LoopResult(
                        ok=False,
                        state="paused",
                        model_calls=model_calls,
                        executed_actions=executed_actions,
                        retries=max(0, attempt),
                        route_kind=route_kind,
                        error="stopped during execution",
                        approvals=approvals,
                        latency_ms=self._elapsed_ms(started),
                    )
                if not isinstance(response, Mapping) or not response.get("ok"):
                    error = response.get("error") if isinstance(response, Mapping) else None
                    if isinstance(error, Mapping):
                        code = str(error.get("code", "internal"))
                        message = str(error.get("message", "daemon rejected action"))
                    else:
                        code = "internal"
                        message = "daemon rejected action"
                    state = "paused" if code == "injection_suspended" else "idle"
                    if self._audit is not None and hasattr(self._audit, "after_result"):
                        try:
                            self._audit.after_result(
                                session_id=self._session_id,
                                action_id=proposal.id,
                                ok=False,
                                error_code=code,
                            )
                        except Exception:
                            return audit_failed(packet)
                    if (
                        code == "stale_target"
                        and stale_retries < min(1, self._max_retries)
                        and step + 1 < step_budget
                    ):
                        try:
                            fresh_context = probe()
                            latest_target = extract_observation_target(fresh_context)
                        except Exception:
                            latest_target = None
                        same_identity = latest_target is not None and (
                            latest_target[0].get("kind") == packet.target.kind
                            and latest_target[0].get("address") == packet.target.address
                            and latest_target[0].get("connector") == packet.target.connector
                        )
                        if same_identity:
                            self._release(packet)
                            try:
                                current_observation = self._capture(
                                    instruction, [dict(item) for item in history]
                                )
                            except Exception as fresh_exc:
                                return LoopResult(
                                    ok=False,
                                    model_calls=model_calls,
                                    executed_actions=executed_actions,
                                    retries=error_retries + 1,
                                    route_kind=route_kind,
                                    error=f"fresh_observation_failed: {fresh_exc}",
                                    approvals=approvals,
                                    latency_ms=self._elapsed_ms(started),
                                )
                            if self._same_target_identity(
                                current_observation.target, proposal.target
                            ) and self._active_identity(
                                current_observation.context
                            ) == self._active_identity(packet.context):
                                stale_retries += 1
                                self.telemetry.stale_recoveries += 1
                                forget_changed_scene(packet, current_observation)
                                memory.append({"event": "stale_observation"})
                                recovered_stale = True
                                break
                            self._release(current_observation)
                            current_observation = None
                            return LoopResult(
                                ok=False,
                                state=state,
                                model_calls=model_calls,
                                executed_actions=executed_actions,
                                retries=max(0, attempt),
                                route_kind=route_kind,
                                error=f"{code}: {message}",
                                approvals=approvals,
                                latency_ms=self._elapsed_ms(started),
                            )
                    self._release(packet)
                    return LoopResult(
                        ok=False,
                        state=state,
                        model_calls=model_calls,
                        executed_actions=executed_actions,
                        retries=max(0, attempt),
                        route_kind=route_kind,
                        error=f"{code}: {message}",
                        approvals=approvals,
                        latency_ms=self._elapsed_ms(started),
                    )
                result = response.get("result")
                result_map = dict(result) if isinstance(result, Mapping) else {}
                approved_this_action = False
                if result_map.get("pending") is True or result_map.get("decision") == "confirm":
                    if self._audit is not None and hasattr(self._audit, "append_event"):
                        try:
                            self._audit.append_event(
                                "confirmation.requested",
                                session_id=self._session_id,
                                action_id=proposal.id,
                                confirmation_id=result_map.get("confirmation_session_id"),
                            )
                        except Exception:
                            return audit_failed(packet)
                    self._call_state("confirming")
                    wait_result = (
                        self._wait_confirmation(result_map.get("confirmation_session_id"))
                        if wait_for_confirmation
                        else None
                    )
                    if wait_result is None:
                        self._release(packet)
                        return LoopResult(
                            ok=False,
                            state="idle",
                            model_calls=model_calls,
                            executed_actions=executed_actions,
                            retries=max(0, attempt),
                            route_kind=route_kind,
                            error="confirmation_pending",
                            confirmation_pending=True,
                            approvals=approvals,
                            latency_ms=self._elapsed_ms(started),
                            details={"daemon": result_map, "model": decision_meta},
                        )
                    wait_status, wait_data = wait_result
                    if wait_status == "stopped":
                        self._release(packet)
                        return LoopResult(
                            ok=False,
                            state="paused",
                            model_calls=model_calls,
                            executed_actions=executed_actions,
                            retries=max(0, attempt),
                            route_kind=route_kind,
                            error="stopped during confirmation",
                            approvals=approvals,
                            latency_ms=self._elapsed_ms(started),
                        )
                    if wait_status != "approved":
                        error_code = (
                            "confirmation_approved_not_executed"
                            if wait_status == "approved_failed"
                            else f"confirmation_{wait_status}"
                        )
                        detail_error = (
                            wait_data.get("error") if isinstance(wait_data, Mapping) else None
                        )
                        if wait_status == "approved_failed":
                            approvals += 1
                            error_msg = (
                                f"confirmation_approved_not_executed: {detail_error}"
                                if isinstance(detail_error, str) and detail_error
                                else "confirmation_approved_not_executed"
                            )
                            state = (
                                "paused"
                                if isinstance(detail_error, str)
                                and detail_error.startswith(("paused:", "model_unavailable:"))
                                else "idle"
                            )
                        else:
                            error_msg = f"confirmation_{wait_status}"
                            state = "idle"
                        if self._audit is not None and hasattr(self._audit, "after_result"):
                            try:
                                self._audit.after_result(
                                    session_id=self._session_id,
                                    action_id=proposal.id,
                                    ok=False,
                                    error_code=error_code,
                                )
                            except Exception:
                                return audit_failed(packet)
                        self._release(packet)
                        return LoopResult(
                            ok=False,
                            state=state,
                            model_calls=model_calls,
                            executed_actions=executed_actions,
                            retries=max(0, attempt),
                            route_kind=route_kind,
                            error=error_msg,
                            needs_user=True,
                            ask_user=True,
                            approvals=approvals,
                            latency_ms=self._elapsed_ms(started),
                            details={
                                "daemon": result_map,
                                "confirmation": dict(wait_data),
                                "model": decision_meta,
                            },
                        )
                    approvals += 1
                    approved_this_action = True
                    result_map = {
                        "decision": "allow",
                        "approval": True,
                        "executed": wait_data.get("executed") is True,
                        "confirmation_id": result_map.get("confirmation_session_id"),
                    }
                if result_map.get("executed") is not True:
                    return unknown_outcome(packet, "unknown execution outcome")
                if self._audit is not None and hasattr(self._audit, "after_result"):
                    try:
                        self._audit.after_result(
                            session_id=self._session_id,
                            action_id=proposal.id,
                            ok=True,
                            decision="confirm"
                            if approved_this_action
                            else str(result_map.get("decision", "allow")),
                        )
                    except Exception:
                        return audit_failed(packet)
                last_result_map = result_map
                stale_retries = 0
                executed_actions += 1
                if decision_meta.get("controller") == "atspi_step":
                    control_window = packet.target.address
                    if proposal.action != "drag":
                        control_fields_started = True
                        control_identity = self._active_identity(packet.context)
                    if bounded_goal:
                        if proposal.action == "type":
                            control_stage = (3 if control_stage <= 2 else 5) if draft_goal else 2
                        else:
                            control_stage += 1
                elif search_stage:
                    control_failed = True
                commit_state = getattr(self._model, "commit_jedi_state", None)
                if (
                    callable(commit_state)
                    and route_kind in {"visual", "fallback_vision"}
                    and decision_meta.get("controller") != "atspi_scroll_fallback"
                ):
                    commit_kwargs: dict[str, Any] = {
                        "target": proposal.target,
                        "pointer": self._proposal_pointer(proposal),
                    }
                    if action_line_committed:
                        commit_kwargs["action_line"] = ""
                    commit_state(**commit_kwargs)
                    action_line_committed = True
                elif proposal.action in _SPATIAL_PLAN_ACTIONS:
                    invalidate_pointer = getattr(self._model, "invalidate_jedi_pointer", None)
                    if callable(invalidate_pointer):
                        invalidate_pointer()
                settle_started = time.monotonic()
                if proposal.action in _MUTATING_PLAN_ACTIONS:
                    self._settle_after_mutation()
                initial_settle_ms = self._elapsed_ms(settle_started)
                if self._stopped():
                    self._release(packet)
                    return LoopResult(
                        ok=False,
                        state="paused",
                        model_calls=model_calls,
                        executed_actions=executed_actions,
                        retries=max(0, attempt),
                        route_kind=route_kind,
                        error="stopped before verification",
                        approvals=approvals,
                        latency_ms=self._elapsed_ms(started),
                    )
                self._call_state("verifying")
                try:
                    fresh_observation = self._capture(packet, fresh=True)
                except Exception as exc:
                    self._release(packet)
                    return LoopResult(
                        ok=False,
                        model_calls=model_calls,
                        executed_actions=executed_actions,
                        retries=max(0, attempt),
                        route_kind=route_kind,
                        error=f"fresh_observation_failed: {exc}",
                        approvals=approvals,
                        latency_ms=self._elapsed_ms(started),
                    )
                settle_started = time.monotonic()
                fresh_observation = self._settle_observation(fresh_observation, proposal.action)
                settle_poll_ms = self._elapsed_ms(settle_started)
                dialogs = self._blocking_dialogs(fresh_observation)
                if dialogs - known_dialogs:
                    self._release(packet)
                    return dialog_handoff(fresh_observation)
                known_dialogs = dialogs

                if decision_meta.get("controller") == "atspi_step":
                    if proposal.action == "type":
                        field = verified_typed_field(packet, fresh_observation)
                        if field is None:
                            control_failed = True
                        else:
                            typed_controls.add(field)
                            if instruction.strip().casefold().startswith("search"):
                                search_stage = 1
                    elif search_stage == 1:
                        # A submitted query must produce a newly discoverable ordered result.
                        control_failed = (
                            control_step(packet, instruction, proposal.id, 2) is not None
                            or control_step(fresh_observation, instruction, proposal.id, 2) is None
                        )
                        if not control_failed:
                            search_stage = 2
                    elif search_stage == 2:
                        control_failed = True
                    elif proposal.action == "click" and not (draft_goal and control_stage == 1):
                        control_failed = not verified_editable_click(
                            packet, fresh_observation, proposal
                        )

                progress_start = time.monotonic()
                last_in_plan = plan_index == len(plan) - 1
                if not last_in_plan:
                    handoff_result = self._maybe_handoff(
                        fresh_observation,
                        model_calls=model_calls,
                        executed_actions=executed_actions,
                        retries=error_retries,
                        approvals=approvals,
                        started=started,
                    )
                    if handoff_result is not None:
                        self._release(packet)
                        return handoff_result
                reobserve_after_step = not last_in_plan and self._requires_reobservation(
                    proposal, packet, fresh_observation
                )
                replan_reason = (
                    None
                    if last_in_plan
                    else self._followup_replan_reason(
                        proposal,
                        plan[plan_index + 1],
                        packet,
                        fresh_observation,
                        reobserve=reobserve_after_step,
                    )
                )
                after_fixture_state = self._fixture_state()
                step_visual_change = not self._images_safely_unchanged(
                    packet.image,
                    fresh_observation.image,
                    before_packet=None if proposal.action == "type" else packet,
                    after_packet=None if proposal.action == "type" else fresh_observation,
                )
                scene_changed = (
                    step_visual_change
                    or not self._same_scene_context(packet, fresh_observation)
                    or packet.untrusted_screen != fresh_observation.untrusted_screen
                )
                step_made_progress = step_visual_change or (
                    self._same_target_identity(packet.target, fresh_observation.target)
                    and packet.untrusted_screen != fresh_observation.untrusted_screen
                )
                made_progress = made_progress or step_made_progress
                action_expects = (
                    expected_list if task_mode else expectations_from_wire(proposal.expect)
                )
                raw_click = proposal.action == "click" and not action_expects and not wizard_action
                control_predicate = None
                if raw_click and atspi_click is not None:
                    fresh_control = self._atspi_click_control(fresh_observation, instruction)
                    before_node = atspi_click[0]
                    if (
                        fresh_control is not None
                        and self._same_target_identity(packet.target, fresh_observation.target)
                        and fresh_observation.target.observation_seq > packet.target.observation_seq
                        and self._same_scene_context(packet, fresh_observation)
                        and (before_node.role, before_node.name, before_node.bounds)
                        == (fresh_control[0].role, fresh_control[0].name, fresh_control[0].bounds)
                    ):
                        new_state = fresh_control[0].state
                        focus_gained = "focused" in new_state and "focused" not in before_node.state
                        selection_changed = _ATSPI_CLICK_STATES.intersection(
                            before_node.state
                        ) != _ATSPI_CLICK_STATES.intersection(new_state)
                        if focus_gained or (
                            selection_changed
                            and re.match(r"(?:please )?click\b", instruction.strip(), re.I)
                        ):
                            control_predicate = "atspi_control_changed"
                elif raw_click and self._click_focused_control(proposal, packet, fresh_observation):
                    control_predicate = "atspi_focused_control"
                unverified_click = unverified_click or (raw_click and control_predicate is None)
                if not action_expects and last_in_plan and not (raw_click or unverified_click):
                    action_expects = (FrameStable(),)
                if not action_expects and not last_in_plan:
                    memory.append(
                        self._history_entry(
                            proposal,
                            packet,
                            result_map,
                            "not_checked",
                        )
                    )
                    memory.record_outcome(proposal, stalled=False, approved=approved_this_action)
                    if scene_changed:
                        forget_scene()
                    self._release(packet)
                    packet = fresh_observation
                    if replan_reason:
                        self.telemetry.deferred_followups += 1
                        history[-1]["replan_reason"] = replan_reason
                        deferred_followup = True
                        break
                    continue

                receipt = ActionReceipt(
                    action_id=proposal.id,
                    action=proposal.action,
                    effect=proposal.effect,
                    observation_seq=packet.target.observation_seq,
                    target=proposal.target,
                    daemon_result=result_map,
                    before_image=packet.image,
                    approval=approved_this_action,
                    manual_rescue=False,
                    expects=action_expects,
                )
                with self.metrics.span(
                    "verify",
                    action_id=proposal.id,
                    request_id=request_id,
                    frame_id=str(fresh_observation.target.observation_seq),
                    proposal_rpc_ms=proposal_rpc_ms,
                    revalidation_ms=decision_meta.get("reval_ms"),
                    initial_settle_ms=initial_settle_ms,
                    settle_poll_ms=settle_poll_ms,
                    progress_ms=self._elapsed_ms(progress_start),
                    route=route_kind,
                ) as verification_span:
                    verification: VerifierResult
                    if control_predicate and not unverified_click:
                        verification = Verified(
                            "AT-SPI confirmed a state change at the click target",
                            predicates=(control_predicate,),
                            approval=approved_this_action,
                        )
                    else:
                        verification = self._verifier.check(
                            receipt,
                            fresh_observation,
                            after_fixture_state,
                        )
                    if wizard_action and wizard is not None:
                        if not wizard.advance(packet, fresh_observation, proposal):
                            verification = Mismatch("wizard progress unverified")
                            unverified_click = True
                        elif wizard.phase != "done":
                            verification = Mismatch("wizard in progress")
                            step_made_progress = made_progress = True
                        elif not expected_list:
                            verification = Verified(
                                "draft saved after verified review",
                                predicates=("atspi_wizard",),
                                approval=approved_this_action,
                            )
                        elif not isinstance(verification, Verified):
                            unverified_click = True
                    if field_goal and control_stage == 2 and isinstance(verification, Verified):
                        if (
                            self._active_identity(fresh_observation.context) != control_identity
                            or not self._same_target_identity(
                                packet.target, fresh_observation.target
                            )
                            or not single_field_filled(fresh_observation, instruction)
                        ):
                            verification = Unknown("field fill state unverified")
                    verification_span.attributes["result"] = type(verification).__name__
                history_verification = (
                    "in_progress"
                    if task_mode and not isinstance(verification, Verified) and step_made_progress
                    else "mismatch"
                    if isinstance(verification, Mismatch)
                    or (task_mode and not isinstance(verification, Verified))
                    else "unknown"
                    if isinstance(verification, Unknown)
                    else "verified"
                )
                memory.append(
                    self._history_entry(
                        proposal,
                        packet,
                        result_map,
                        history_verification,
                        verification.reason,
                    )
                )
                no_progress = (
                    not step_made_progress
                    and not scene_changed
                    and not isinstance(verification, Verified)
                )
                if no_progress:
                    self.telemetry.no_effect_actions += 1
                    # Keep verified no-effect feedback and discard the model's
                    # description of the ineffective action.
                    if callable(forget_model_history):
                        forget_model_history()
                    if decision_meta.get("controller") == "atspi_step":
                        control_failed = True
                    history[-1]["status_hint"] = "no_state_change"
                repeated_approval = memory.record_outcome(
                    proposal, stalled=no_progress, approved=approved_this_action
                )
                if (
                    workflow is not None
                    and self._contextual_memory is not None
                    and decision_meta.get("controller") == "memory_workflow"
                    and not isinstance(verification, Verified)
                ):
                    try:
                        self._contextual_memory.invalidate_workflow(*workflow)
                    except OSError, sqlite3.Error, ValueError:
                        pass
                if (
                    workflow is not None
                    and self._contextual_memory is not None
                    and isinstance(verification, Verified)
                    and not verification.manual_rescue
                    and executed_actions == 1
                    and model_calls == 1
                    and len(plan) == 1
                    and attempt == 0
                    and proposal.action == "key"
                    and tuple(proposal.keys or ()) in SHORTCUTS
                    and workflow_identity(packet, instruction, expected_list) == workflow
                ):
                    try:
                        self._contextual_memory.learn_workflow(
                            *workflow, tuple(proposal.keys or ())
                        )
                    except OSError, sqlite3.Error, ValueError:
                        pass
                if scene_changed:
                    forget_scene()
                self._release(packet)
                packet = fresh_observation
                if repeated_approval:
                    return repeat_result(packet, repeated_approval, decision_meta, suppressed=False)
                if isinstance(verification, Verified) and (not field_goal or control_stage == 2):
                    self._release(packet)
                    self._call_state("idle")
                    return LoopResult(
                        ok=not verification.manual_rescue,
                        state="idle",
                        model_calls=model_calls,
                        executed_actions=executed_actions,
                        retries=max(0, attempt),
                        route_kind=route_kind,
                        verification="verified",
                        approvals=approvals,
                        manual_rescue=verification.manual_rescue,
                        latency_ms=self._elapsed_ms(started),
                        details={
                            "daemon": result_map,
                            "model": decision_meta,
                            "predicates": list(verification.predicates),
                            "verification_reason": verification.reason,
                            "approval": verification.approval,
                            "plan_size": len(plan),
                        },
                    )
                plan_failure = None if isinstance(verification, Verified) else verification
                if not task_mode or plan_index + 1 >= len(plan):
                    break
                if replan_reason:
                    self.telemetry.deferred_followups += 1
                    history[-1]["replan_reason"] = replan_reason
                    deferred_followup = True
                    break

            if recovered_stale:
                plan_limit = 1
                continue
            if deferred_followup:
                plan_limit = 1
            elif task_mode and made_progress and executed_actions - plan_start_actions >= 2:
                plan_limit = 3
            else:
                plan_limit = _PLAN_MAX_ACTIONS
            verification_name = "mismatch" if isinstance(plan_failure, Mismatch) else "unknown"
            final_reason = (
                plan_failure.reason
                if plan_failure is not None
                else "plan ended without a verifiable expectation"
            )
            if not unverified_click and (plan_failure is None or made_progress):
                error_retries = 0
                current_observation = packet
                continue
            # A final verification failure can exhaust both limits at once.
            # Report the hard step stop consistently, even on the last retry.
            if not unverified_click and step + 1 >= step_budget:
                self._release(packet)
                break
            if not unverified_click and error_retries < self._max_retries:
                error_retries += 1
                current_observation = packet
                continue
            self._release(packet)
            self._call_state("idle")
            return LoopResult(
                ok=False,
                state="idle",
                model_calls=model_calls,
                executed_actions=executed_actions,
                retries=max(0, attempt),
                route_kind=route_kind,
                error=f"ask_user: verification {verification_name}: {final_reason}",
                verification=verification_name,
                needs_user=True,
                ask_user=True,
                approvals=approvals,
                latency_ms=self._elapsed_ms(started),
                details={
                    "daemon": last_result_map,
                    "model": decision_meta,
                    "predicates": (
                        list(plan_failure.predicates) if plan_failure is not None else []
                    ),
                    "verification_reason": final_reason,
                },
            )

        return budget_result(current_observation, "step budget exhausted")


AgentLoop = VisualLoop


__all__ = [
    "AgentLoop",
    "LoopResult",
    "VisualLoop",
]
