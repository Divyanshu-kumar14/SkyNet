"""Bounded visual proposal loop: observe → route → propose → validate → execute → verify."""

from __future__ import annotations

import asyncio
import inspect
import io
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from skynet_agent.action import ActionProposal, Target
from skynet_agent.audit import load_daemon_records
from skynet_agent.context import UiNode, needs_handoff, sanitize_nodes
from skynet_agent.decide import (
    InvalidModelProposal,
    ModelDecider,
    ModelDecisionCancelled,
    StaleObservationError,
    ValidatedDecision,
    assert_observation_fresh,
    await_model_plan_cancellable,
)
from skynet_agent.models.base import ModelCancelledError, ModelError
from skynet_agent.observe import (
    MAX_OBSERVATION_HISTORY_ITEMS,
    ImageBuffer,
    ObservationPacket,
    extract_observation_target,
)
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


_MUTATING_PLAN_ACTIONS = frozenset({"click", "drag", "type", "key", "scroll"})
_NON_SPATIAL_PLAN_ACTIONS = frozenset({"type", "key", "wait"})
_PLAN_MAX_ACTIONS = 2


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
        confirmation_timeout_s: float = 10.0,
    ) -> None:
        if type(max_retries) is not int or max_retries < 0:
            raise ValueError("max_retries must be a non-negative integer")
        if type(max_steps) is not int or not 1 <= max_steps <= 12:
            raise ValueError("max_steps must be between 1 and 12")
        if type(max_seconds) is not int or not 1 <= max_seconds <= 300:
            raise ValueError("max_seconds must be between 1 and 300")
        self._observer = observer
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
        self._confirmation_timeout_s = max(0.1, float(confirmation_timeout_s))
        self._pre_dispatch_probe: Callable[[], dict[str, Any]] | None = None
        self._decider = ModelDecider(model)
        self.model_calls = 0
        self._action_seq = 0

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

    def _call_state(self, state: str) -> None:
        if self._state_callback is not None:
            self._state_callback(state)

    def _stopped(self) -> bool:
        return self._stop_event.is_set()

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
            while not stop.wait(0.7):
                try:
                    heartbeat()
                except Exception:
                    return

        thread = threading.Thread(target=beat, name="skynet-agent-heartbeat", daemon=True)
        thread.start()
        return stop, thread

    @staticmethod
    def _stop_heartbeat(heartbeat: tuple[threading.Event, threading.Thread] | None) -> None:
        if heartbeat is not None:
            heartbeat[0].set()
            heartbeat[1].join(timeout=1.0)

    def _model_plan(
        self,
        packet: ObservationPacket,
        *,
        instruction: str,
        history: Sequence[Mapping[str, Any]],
        attempt: int,
    ) -> tuple[list[ValidatedDecision], dict[str, Any]]:
        prepared = self._decider.prepare(packet, instruction=instruction, history=history)
        started = time.monotonic()
        heartbeat = self._start_heartbeat()

        async def run() -> Any:
            return await await_model_plan_cancellable(
                self._model,
                prepared,
                stop_event=self._stop_event,
                max_actions=_PLAN_MAX_ACTIONS,
            )

        try:
            output = _run_awaitable(run())
        finally:
            self._stop_heartbeat(heartbeat)
        latency_ms = (time.monotonic() - started) * 1000.0
        decisions = self._decider.validate_plan(
            packet,
            output,
            latency_ms=latency_ms,
            retries=attempt,
        )
        first = decisions[0]
        metadata = {
            "target_kind": first.target_kind,
            "target_label": first.target_label,
            "confidence_is_calibrated": False,
            "model_latency_ms": first.model_latency_ms,
            "plan_size": len(decisions),
        }
        return decisions, metadata

    @staticmethod
    def _image_rgb_signature(image: Any) -> tuple[tuple[int, int], bytes] | None:
        if isinstance(image, ImageBuffer):
            pil = image.to_pil()
            return pil.size, pil.convert("RGB").tobytes()
        if isinstance(image, bytes):
            from PIL import Image, UnidentifiedImageError

            try:
                with Image.open(io.BytesIO(image)) as decoded:
                    return decoded.size, decoded.convert("RGB").tobytes()
            except OSError, UnidentifiedImageError, ValueError, EOFError:
                return None
        return None

    @classmethod
    def _images_safely_unchanged(cls, first: Any, second: Any) -> bool:
        """Return True only when both observations have identical RGB pixels."""

        if first is None or second is None:
            return False
        if first is second:
            return isinstance(first, (ImageBuffer, bytes))
        if isinstance(first, ImageBuffer) and isinstance(second, ImageBuffer):
            return first.identical(second)
        if isinstance(first, bytes) and isinstance(second, bytes) and first == second:
            return True
        first_sig = cls._image_rgb_signature(first)
        second_sig = cls._image_rgb_signature(second)
        return first_sig is not None and first_sig == second_sig

    @staticmethod
    def _same_target_identity(first: Target, second: Target) -> bool:
        return (
            first.kind == second.kind
            and first.address == second.address
            and first.connector == second.connector
        )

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
    def _requires_reobservation(
        cls,
        proposal: ActionProposal,
        pre_packet: ObservationPacket,
        fresh_packet: ObservationPacket,
    ) -> bool:
        return (
            proposal.action in _MUTATING_PLAN_ACTIONS
            or not cls._same_target_identity(proposal.target, fresh_packet.target)
            or not cls._images_safely_unchanged(pre_packet.image, fresh_packet.image)
        )

    def _refresh_identical_observation(
        self,
        packet: ObservationPacket,
        probe: Callable[[], dict[str, Any]],
    ) -> ObservationPacket | None:
        """Rebind a proposal only when a newer frame is pixel-identical and same target.

        Continuous capture advances observation sequence numbers even while the
        screen is unchanged. Refreshing the target sequence is only safe after
        proving the newer frame has the same target identity and exact pixels;
        any real change returns None and remains a stale rejection.
        """

        for _ in range(8):
            try:
                fresh_observation = self._observer.fresh(packet)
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
            if not self._images_safely_unchanged(packet.image, fresh_observation.image):
                self._release(fresh_observation)
                return None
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
        try:
            assert_observation_fresh(packet.target, fresh_context=fresh_context)
        except StaleObservationError:
            refreshed = self._refresh_identical_observation(packet, probe)
            if refreshed is None:
                raise
            old_packet = packet
            packet = refreshed
            self._release(old_packet)
            proposal = self._rebind_proposal_target(proposal, packet.target)
            decision_meta["refreshed_observation_seq"] = packet.target.observation_seq
        return packet, proposal

    def _wait_confirmation(
        self,
        confirmation_id: Any,
    ) -> tuple[str, Mapping[str, Any]] | None:
        if not isinstance(confirmation_id, str) or not confirmation_id:
            return None
        journal_dir = getattr(self._audit, "journal_dir", None)
        if journal_dir is None:
            return None
        heartbeat = self._start_heartbeat()
        try:
            deadline = time.monotonic() + self._confirmation_timeout_s
            while time.monotonic() < deadline:
                if self._stopped():
                    return "stopped", {}
                try:
                    records = load_daemon_records(Path(journal_dir))
                except Exception:
                    records = []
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
                time.sleep(0.05)
            return "timeout", {}
        finally:
            self._stop_heartbeat(heartbeat)

    @staticmethod
    def _history_entry(
        proposal: ActionProposal,
        packet: ObservationPacket,
        result_map: Mapping[str, Any],
        verification_name: str,
        reason: str | None = None,
    ) -> dict[str, Any]:
        entry: dict[str, Any] = {
            "action": {
                "id": proposal.id,
                "action": proposal.action,
                "target_seq": packet.target.observation_seq,
                "effect": proposal.effect,
            },
            "result": {
                "decision": result_map.get("decision"),
                "executed": result_map.get("executed"),
            },
            "verification": verification_name,
        }
        if reason:
            entry["reason"] = reason
        return entry

    @staticmethod
    def _atspi_nodes(packet: ObservationPacket) -> tuple[UiNode, ...]:
        sources: list[Any] = []
        if (
            isinstance(packet.untrusted_screen, Mapping)
            and packet.untrusted_screen.get("provenance") == "untrusted_atspi"
        ):
            sources.append(packet.untrusted_screen.get("nodes"))
        raw_ctx = packet.context.get("atspi")
        if isinstance(raw_ctx, Mapping):
            sources.append(raw_ctx.get("nodes"))
        for raw_nodes in sources:
            if isinstance(raw_nodes, Sequence) and not isinstance(
                raw_nodes, (str, bytes, bytearray)
            ):
                nodes = sanitize_nodes(raw_nodes)
                if nodes:
                    return nodes
        return ()

    def run_instruction(
        self,
        instruction: str,
        *,
        expects: Sequence[Expect] | Expect | None = None,
        action_history: Sequence[Mapping[str, Any]] | None = None,
    ) -> LoopResult:
        started = time.monotonic()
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
        history: list[dict[str, Any]] = [dict(entry) for entry in (action_history or ())][
            -MAX_OBSERVATION_HISTORY_ITEMS:
        ]
        model_calls = 0
        executed_actions = 0
        error_retries = 0
        stale_retries = 0
        approvals = 0
        current_observation: ObservationPacket | None = None
        route_kind = "visual"
        baseline_seeded = False
        prior_satisfied: set[str] = set()

        for step in range(self._max_steps):
            attempt = error_retries
            if time.monotonic() - started >= self._max_seconds:
                return LoopResult(
                    ok=False,
                    model_calls=model_calls,
                    executed_actions=executed_actions,
                    retries=error_retries,
                    route_kind=route_kind,
                    error="time budget exhausted",
                    needs_user=True,
                    ask_user=True,
                    approvals=approvals,
                    latency_ms=self._elapsed_ms(started),
                )
            if self._stopped():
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
                    current_observation = self._observer.capture(
                        instruction,
                        [dict(item) for item in history],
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

            self._call_state("proposing")
            atspi_nodes = self._atspi_nodes(packet)
            handoff, handoff_reason = needs_handoff(atspi_nodes)
            if handoff:
                self._release(packet)
                self._call_state("paused")
                if self._audit is not None and hasattr(self._audit, "append_event"):
                    self._audit.append_event(
                        "atspi.handoff",
                        session_id=self._session_id,
                        reason=handoff_reason or "sensitive role requires user handoff",
                    )
                return LoopResult(
                    ok=False,
                    state="paused",
                    model_calls=model_calls,
                    executed_actions=executed_actions,
                    retries=max(0, attempt),
                    route_kind="handoff",
                    error=handoff_reason or "sensitive role requires user handoff",
                    needs_user=True,
                    ask_user=True,
                    approvals=approvals,
                    latency_ms=self._elapsed_ms(started),
                )
            route_kind = "visual"
            recovered_stale = False
            decision_meta: dict[str, Any] = {}
            plan: list[ActionProposal] = []
            if self._router is not None:
                route = self._router.route(
                    instruction,
                    target=packet.target.model_dump(mode="json", exclude_none=True),
                    context=dict(packet.context),
                    action_id_prefix=f"act-{self._action_seq + 1}",
                )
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
            if not plan:
                try:
                    model_calls += 1
                    decisions, decision_meta = self._model_plan(
                        packet,
                        instruction=instruction,
                        history=history,
                        attempt=attempt,
                    )
                    plan = [decision.proposal for decision in decisions]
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
                    if error_retries < self._max_retries and step + 1 < self._max_steps:
                        error_retries += 1
                        self._release(packet)
                        try:
                            current_observation = self._observer.fresh(packet)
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

            task_mode = bool(expected_list)
            if not baseline_seeded and task_mode:
                baseline_seeded = True
                baseline_expects = tuple(
                    expect for expect in expected_list if not isinstance(expect, FrameStable)
                )
                if baseline_expects:
                    baseline_receipt = ActionReceipt(
                        action_id="baseline",
                        action="wait",
                        effect="unknown",
                        observation_seq=packet.target.observation_seq,
                        target=packet.target,
                        daemon_result={"decision": "allow", "executed": True},
                        before_image=packet.image,
                        approval=False,
                        manual_rescue=False,
                        expects=baseline_expects,
                    )
                    baseline_check = Verifier().check(
                        baseline_receipt,
                        packet,
                        self._fixture_state(),
                    )
                    prior_satisfied.update(baseline_check.predicates)
            plan_failure: Mismatch | Unknown | None = None
            last_result_map: dict[str, Any] = {}
            made_progress = False
            for plan_index, original_proposal in enumerate(plan):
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
                try:
                    packet, proposal = self._revalidate_before_dispatch(
                        packet,
                        proposal,
                        probe,
                        decision_meta,
                    )
                except StaleObservationError as exc:
                    same_identity = self._same_target_identity(proposal.target, packet.target)
                    can_retry = (
                        same_identity
                        and stale_retries < self._max_retries
                        and step + 1 < self._max_steps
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
                                current_observation = self._observer.capture(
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
                            ):
                                stale_retries += 1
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
                            error=f"audit_error: {exc}",
                            approvals=approvals,
                            latency_ms=self._elapsed_ms(started),
                        )
                self._call_state("acting")
                try:
                    response = self._daemon.propose(wire_action)
                except Exception as exc:
                    self._release(packet)
                    return LoopResult(
                        ok=False,
                        model_calls=model_calls,
                        executed_actions=executed_actions,
                        retries=max(0, attempt),
                        route_kind=route_kind,
                        error=f"daemon_error: {exc}",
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
                            pass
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
                            pass
                    wait_result = self._wait_confirmation(result_map.get("confirmation_session_id"))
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
                                and detail_error.startswith("paused:")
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
                                pass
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
                        "executed": bool(wait_data.get("executed", True)),
                        "confirmation_id": result_map.get("confirmation_session_id"),
                    }
                else:
                    if self._audit is not None and hasattr(self._audit, "after_result"):
                        try:
                            self._audit.after_result(
                                session_id=self._session_id,
                                action_id=proposal.id,
                                ok=True,
                                decision=str(result_map.get("decision", "allow")),
                            )
                        except Exception:
                            pass
                last_result_map = result_map
                stale_retries = 0
                executed_actions += 1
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
                    fresh_observation = self._observer.fresh(packet)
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

                reobserve_after_step = self._requires_reobservation(
                    proposal, packet, fresh_observation
                )
                after_fixture_state = self._fixture_state()
                made_progress = made_progress or not self._images_safely_unchanged(
                    packet.image, fresh_observation.image
                )
                if task_mode:
                    action_expects: tuple[Expect, ...] = expected_list
                else:
                    action_expects = expectations_from_wire(proposal.expect)
                    if not action_expects and plan_index == len(plan) - 1:
                        action_expects = (FrameStable(),)
                if not action_expects:
                    history.append(
                        self._history_entry(
                            proposal,
                            packet,
                            result_map,
                            "not_checked",
                        )
                    )
                    self._release(packet)
                    packet = fresh_observation
                    if reobserve_after_step and plan_index + 1 < len(plan):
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
                verification = self._verifier.check(
                    receipt,
                    fresh_observation,
                    after_fixture_state,
                )
                newly_satisfied = set(verification.predicates) - prior_satisfied
                prior_satisfied.update(verification.predicates)
                made_progress = made_progress or bool(newly_satisfied)
                history.append(
                    self._history_entry(
                        proposal,
                        packet,
                        result_map,
                        "mismatch"
                        if isinstance(verification, Mismatch)
                        else "unknown"
                        if isinstance(verification, Unknown)
                        else "verified",
                        verification.reason,
                    )
                )
                self._release(packet)
                packet = fresh_observation
                if isinstance(verification, Verified):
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
                plan_failure = verification
                if not task_mode or plan_index + 1 >= len(plan):
                    break
                if reobserve_after_step:
                    next_proposal = plan[plan_index + 1]
                    if (
                        next_proposal.action in _NON_SPATIAL_PLAN_ACTIONS
                        and self._same_target_identity(
                            next_proposal.target, fresh_observation.target
                        )
                    ):
                        # Re-observe and rebind non-spatial follow-ups after a
                        # fresh frame; spatial actions still require re-proposal.
                        continue
                    break

            if recovered_stale:
                continue
            verification_name = "mismatch" if isinstance(plan_failure, Mismatch) else "unknown"
            final_reason = (
                plan_failure.reason
                if plan_failure is not None
                else "plan ended without a verifiable expectation"
            )
            if plan_failure is None or made_progress:
                error_retries = 0
                current_observation = packet
                continue
            if error_retries < self._max_retries:
                if step + 1 >= self._max_steps:
                    self._release(packet)
                    break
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

        return LoopResult(
            ok=False,
            model_calls=model_calls,
            executed_actions=executed_actions,
            retries=error_retries,
            route_kind=route_kind,
            error="step budget exhausted",
            needs_user=True,
            ask_user=True,
            approvals=approvals,
            latency_ms=self._elapsed_ms(started),
        )


AgentLoop = VisualLoop


__all__ = [
    "AgentLoop",
    "LoopResult",
    "VisualLoop",
]
