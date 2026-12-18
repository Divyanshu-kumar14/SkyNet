"""Bounded visual proposal loop: observe → route → propose → validate → execute → verify."""

from __future__ import annotations

import asyncio
import inspect
import io
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from skynet_agent.action import ActionProposal
from skynet_agent.decide import (
    InvalidModelProposal,
    ModelDecider,
    ModelDecisionCancelled,
    StaleObservationError,
    ValidatedDecision,
    assert_observation_fresh,
    await_model_cancellable,
)
from skynet_agent.models.base import ModelCancelledError, ModelError
from skynet_agent.observe import ImageBuffer, ObservationPacket, extract_observation_target
from skynet_agent.router import Router
from skynet_agent.verify import (
    ActionReceipt,
    Expect,
    FixtureState,
    FrameStable,
    Mismatch,
    TitleContains,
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
    """One visual action step with strict validation, fresh verification, and retry-once."""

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
        fixture_state_provider: Callable[[], Any] | None = None,
        state_callback: Callable[[str], None] | None = None,
        stop_event: threading.Event | None = None,
    ) -> None:
        if type(max_retries) is not int or max_retries < 0:
            raise ValueError("max_retries must be a non-negative integer")
        self._observer = observer
        self._model = model
        self._daemon = daemon
        self._verifier = verifier if verifier is not None else Verifier()
        self._router = router
        self._audit = audit
        self._session_id = session_id
        self._max_retries = max_retries
        self._fixture_state_provider = fixture_state_provider
        self._state_callback = state_callback
        self._stop_event = stop_event if stop_event is not None else threading.Event()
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

    def _call_visual_model(
        self,
        packet: ObservationPacket,
        *,
        instruction: str,
        history: Sequence[Mapping[str, Any]],
        attempt: int,
    ) -> ValidatedDecision:
        prepared = self._decider.prepare(packet, instruction=instruction, history=history)
        started = time.monotonic()
        heartbeat = self._start_heartbeat()

        async def run() -> Any:
            output = await await_model_cancellable(
                self._model,
                prepared,
                stop_event=self._stop_event,
            )
            return output

        try:
            output = _run_awaitable(run())
        finally:
            if heartbeat is not None:
                heartbeat[0].set()
                heartbeat[1].join(timeout=1.0)
        latency_ms = (time.monotonic() - started) * 1000.0
        return self._decider.validate(
            packet,
            output,
            latency_ms=latency_ms,
            retries=attempt,
        )

    @staticmethod
    def _images_identical(first: Any, second: Any) -> bool:
        if first is second:
            return True
        if isinstance(first, ImageBuffer) and isinstance(second, ImageBuffer):
            return first.identical(second)
        if isinstance(first, bytes) and isinstance(second, bytes):
            return first == second
        try:
            from PIL import Image

            with Image.open(io.BytesIO(first if isinstance(first, bytes) else b"")) as a:
                with Image.open(io.BytesIO(second if isinstance(second, bytes) else b"")) as b:
                    return a.convert("RGB").tobytes() == b.convert("RGB").tobytes()
        except Exception:
            return False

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
            if not self._images_identical(packet.image, fresh_observation.image):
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

        history: list[dict[str, Any]] = [dict(entry) for entry in (action_history or ())]
        attempts = self._max_retries + 1
        model_calls = 0
        executed_actions = 0
        previous_observation: ObservationPacket | None = None
        current_observation: ObservationPacket | None = None

        for attempt in range(attempts):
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
            previous_observation = packet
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
            route_kind = "visual"
            decision_meta: dict[str, Any] = {}
            proposal: ActionProposal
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
                    proposal = route.proposal
                    route_kind = "structured"
                    decision_meta = {"intent_id": route.intent_id}
                    try:
                        expected_proposal_target = packet.target
                        if proposal.target != expected_proposal_target:
                            raise StaleObservationError(
                                "stale_target: structured proposal does not "
                                "match observation target"
                            )
                    except StaleObservationError as exc:
                        self._release(packet)
                        return LoopResult(
                            ok=False,
                            model_calls=model_calls,
                            executed_actions=executed_actions,
                            retries=max(0, attempt),
                            route_kind=route_kind,
                            error=str(exc),
                            latency_ms=self._elapsed_ms(started),
                        )
                else:
                    route_kind = "fallback_vision"
                    try:
                        model_calls += 1
                        validated = self._call_visual_model(
                            packet,
                            instruction=instruction,
                            history=history,
                            attempt=attempt,
                        )
                    except (
                        ModelDecisionCancelled,
                        ModelCancelledError,
                    ):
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
                        if attempt < self._max_retries:
                            self._release(packet)
                            current_observation = self._observer.fresh(packet)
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
                            latency_ms=self._elapsed_ms(started),
                        )
                    proposal = validated.proposal
                    decision_meta = {
                        "target_kind": validated.target_kind,
                        "target_label": validated.target_label,
                        "confidence_is_calibrated": False,
                        "model_latency_ms": validated.model_latency_ms,
                    }
            else:
                try:
                    model_calls += 1
                    validated = self._call_visual_model(
                        packet,
                        instruction=instruction,
                        history=history,
                        attempt=attempt,
                    )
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
                    if attempt < self._max_retries:
                        self._release(packet)
                        current_observation = self._observer.fresh(packet)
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
                        latency_ms=self._elapsed_ms(started),
                    )
                proposal = validated.proposal
                decision_meta = {
                    "target_kind": validated.target_kind,
                    "target_label": validated.target_label,
                    "confidence_is_calibrated": False,
                    "model_latency_ms": validated.model_latency_ms,
                }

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
                    latency_ms=self._elapsed_ms(started),
                )

            # Freshness revalidation immediately before dispatch.
            probe = self._pre_dispatch_probe or self._daemon.get_context
            try:
                fresh_context = probe()
                assert_observation_fresh(packet.target, fresh_context=fresh_context)
            except StaleObservationError as stale:
                refreshed = self._refresh_identical_observation(packet, probe)
                if refreshed is None:
                    self._release(packet)
                    return LoopResult(
                        ok=False,
                        model_calls=model_calls,
                        executed_actions=executed_actions,
                        retries=max(0, attempt),
                        route_kind=route_kind,
                        error=str(stale),
                        latency_ms=self._elapsed_ms(started),
                    )
                old_packet = packet
                packet = refreshed
                self._release(old_packet)
                refreshed_payload = proposal.model_dump(
                    by_alias=True,
                    exclude_none=True,
                    mode="json",
                )
                refreshed_payload["target"] = packet.target.model_dump(
                    mode="json",
                    exclude_none=True,
                )
                proposal = ActionProposal.model_validate(refreshed_payload)
                decision_meta["refreshed_observation_seq"] = packet.target.observation_seq
            except Exception as exc:
                self._release(packet)
                return LoopResult(
                    ok=False,
                    model_calls=model_calls,
                    executed_actions=executed_actions,
                    retries=max(0, attempt),
                    route_kind=route_kind,
                    error=str(exc),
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
                    latency_ms=self._elapsed_ms(started),
                )
            result = response.get("result")
            result_map = dict(result) if isinstance(result, Mapping) else {}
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
                    approvals=0,
                    latency_ms=self._elapsed_ms(started),
                    details={"daemon": result_map, "model": decision_meta},
                )
            executed_actions += 1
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
                    latency_ms=self._elapsed_ms(started),
                )

            action_expects = expected_list
            if not action_expects and proposal.expect is not None:
                action_expects = expectations_from_wire(proposal.expect)
            if not action_expects:
                # Screenshot diff is the verification fallback when no
                # deterministic state predicate was supplied or produced.
                action_expects = (FrameStable(),)
            receipt = ActionReceipt(
                action_id=proposal.id,
                action=proposal.action,
                effect=proposal.effect,
                observation_seq=packet.target.observation_seq,
                target=proposal.target,
                daemon_result=result_map,
                before_image=packet.image,
                approval=bool(result_map.get("approval")),
                manual_rescue=False,
                expects=action_expects,
            )
            verification = self._verifier.check(
                receipt,
                fresh_observation,
                self._fixture_state(),
            )
            history.append(
                {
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
                    "verification": type(verification).__name__.lower(),
                }
            )
            self._release(packet)
            if isinstance(verification, Verified):
                self._release(fresh_observation)
                self._call_state("idle")
                return LoopResult(
                    ok=not verification.manual_rescue,
                    state="idle",
                    model_calls=model_calls,
                    executed_actions=executed_actions,
                    retries=max(0, attempt),
                    route_kind=route_kind,
                    verification="verified",
                    approvals=1 if verification.approval else 0,
                    manual_rescue=verification.manual_rescue,
                    latency_ms=self._elapsed_ms(started),
                    details={
                        "daemon": result_map,
                        "model": decision_meta,
                        "predicates": list(verification.predicates),
                        "verification_reason": verification.reason,
                        "approval": verification.approval,
                    },
                )

            verification_name = "mismatch" if isinstance(verification, Mismatch) else "unknown"
            if attempt < self._max_retries:
                current_observation = fresh_observation
                continue
            self._release(fresh_observation)
            self._call_state("idle")
            reason = verification.reason
            return LoopResult(
                ok=False,
                state="idle",
                model_calls=model_calls,
                executed_actions=executed_actions,
                retries=max(0, attempt),
                route_kind=route_kind,
                error=f"ask_user: verification {verification_name}: {reason}",
                verification=verification_name,
                needs_user=True,
                ask_user=True,
                latency_ms=self._elapsed_ms(started),
                details={
                    "daemon": result_map,
                    "model": decision_meta,
                    "predicates": list(verification.predicates),
                    "verification_reason": verification.reason,
                },
            )

        self._release(previous_observation)
        return LoopResult(
            ok=False,
            model_calls=model_calls,
            executed_actions=executed_actions,
            retries=max(0, attempts - 1),
            error="loop exhausted attempts",
            needs_user=True,
            ask_user=True,
            latency_ms=self._elapsed_ms(started),
        )


AgentLoop = VisualLoop


__all__ = [
    "AgentLoop",
    "LoopResult",
    "VisualLoop",
]
