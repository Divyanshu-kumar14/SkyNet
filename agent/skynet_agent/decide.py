"""Model proposal validation, target propagation, and bounded inference calls."""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from skynet_agent.action import ActionProposal, Target
from skynet_agent.models.base import load_action_schema
from skynet_agent.observe import ObservationPacket


class DecisionError(RuntimeError):
    """Base error for model decision validation and cancellation."""


class InvalidModelProposal(DecisionError):
    """The model returned something outside the strict action schema."""


class StaleObservationError(DecisionError):
    """A proposal or observation no longer matches the fresh target/frame."""


class ModelDecisionCancelled(DecisionError):
    """Inference was cancelled before producing an acceptable proposal."""


@dataclass(frozen=True)
class PreparedRequest:
    observation: dict[str, Any]
    instruction: str
    history: list[dict[str, Any]]
    schema: dict[str, Any]


@dataclass(frozen=True)
class ValidatedDecision:
    proposal: ActionProposal
    observation_seq: int
    typed_target: Target
    confidence: float | None = None
    confidence_is_calibrated: bool = False
    model_latency_ms: float = 0.0
    target_kind: str | None = None
    target_label: str | None = None
    retries: int = 0
    metadata: dict[str, Any] = field(default_factory=dict)


def _extract_context_target(
    context: Mapping[str, Any],
) -> tuple[dict[str, Any], int] | None:
    observation = context.get("observation")
    if isinstance(observation, Mapping):
        raw_target = observation.get("target")
        if isinstance(raw_target, Mapping):
            raw_seq = observation.get("seq")
            if raw_seq is None:
                raw_seq = raw_target.get("observation_seq")
            try:
                seq = int(raw_seq) if raw_seq is not None else 0
            except TypeError, ValueError:
                return None
            target = dict(raw_target)
            target["observation_seq"] = seq
            return target, seq
    return None


def assert_observation_fresh(
    target: Target | Mapping[str, Any],
    *,
    fresh_context: Mapping[str, Any],
) -> None:
    """Reject a target whose identity or observation sequence changed."""

    expected = target if isinstance(target, Target) else Target.model_validate(target)
    extracted = _extract_context_target(fresh_context)
    if extracted is None:
        raise StaleObservationError("stale_target: observation target disappeared")
    raw_target, seq = extracted
    try:
        fresh_target = Target.model_validate(raw_target)
    except Exception as exc:
        raise StaleObservationError(f"stale_target: fresh target invalid: {exc}") from exc
    if fresh_target != expected or seq != expected.observation_seq:
        raise StaleObservationError(
            "stale_target: observation target/sequence changed before execution"
        )


def _element_match(
    context: Mapping[str, Any],
    *,
    x: float | None,
    y: float | None,
) -> tuple[str | None, str | None]:
    if x is None or y is None:
        return None, None
    elements = context.get("elements")
    if not isinstance(elements, list):
        return None, None
    for element in elements:
        if not isinstance(element, Mapping):
            continue
        bbox = element.get("bbox")
        if not isinstance(bbox, list) or len(bbox) != 4:
            continue
        try:
            x0, y0, width, height = (float(value) for value in bbox)
        except TypeError, ValueError:
            continue
        if x0 <= x <= x0 + width and y0 <= y <= y0 + height:
            kind = element.get("kind")
            label = element.get("label")
            return (
                str(kind) if isinstance(kind, str) else None,
                str(label) if isinstance(label, str) else None,
            )
    return None, None


def validate_model_output(
    output: Any,
    *,
    observation: ObservationPacket,
) -> ActionProposal:
    """Validate strict schema fields and exact target identity."""

    if isinstance(output, ActionProposal):
        proposal = output
    else:
        if isinstance(output, str):
            try:
                raw: Any = json.loads(output)
            except ValueError as exc:
                raise InvalidModelProposal(f"model response is not valid JSON: {exc}") from exc
        else:
            raw = output
        try:
            proposal = ActionProposal.model_validate(raw)
        except Exception as exc:
            raise InvalidModelProposal(
                f"model response is not a valid ActionProposal: {exc}"
            ) from exc
    if proposal.action.startswith("adapter."):
        raise InvalidModelProposal("model proposals cannot declare trusted adapter actions")
    if proposal.target != observation.target:
        raise StaleObservationError(
            "stale_target: proposal target does not match supplied observation target"
        )
    return proposal


def _bound_history(history: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    bounded = [dict(entry) for entry in history]
    if len(bounded) > 32:
        bounded = bounded[-32:]
    try:
        encoded = json.dumps(bounded, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise InvalidModelProposal(f"history is not JSON-serializable: {exc}") from exc
    if len(encoded.encode("utf-8")) > 32 * 1024:
        raise InvalidModelProposal("history exceeds bounded size")
    return bounded


class ModelDecider:
    """Prepare bounded model requests and validate every proposal strictly."""

    def __init__(
        self,
        model: Any,
        *,
        schema: dict[str, Any] | None = None,
    ) -> None:
        self._model = model
        self._schema = schema if schema is not None else load_action_schema()

    @property
    def model(self) -> Any:
        return self._model

    def prepare(
        self,
        packet: ObservationPacket,
        *,
        instruction: str | None = None,
        history: Sequence[Mapping[str, Any]] | None = None,
    ) -> PreparedRequest:
        if not isinstance(packet, ObservationPacket):
            raise InvalidModelProposal("packet must be an ObservationPacket")
        effective_instruction = packet.user_instruction if instruction is None else instruction
        if not isinstance(effective_instruction, str) or not effective_instruction.strip():
            raise InvalidModelProposal("instruction must be non-empty")
        source_history = packet.action_history if history is None else history
        return PreparedRequest(
            observation=packet.to_model_observation(),
            instruction=effective_instruction,
            history=_bound_history(source_history),
            schema=dict(self._schema),
        )

    def validate_plan(
        self,
        packet: ObservationPacket,
        outputs: Any,
        *,
        latency_ms: float = 0.0,
        retries: int = 0,
    ) -> list[ValidatedDecision]:
        if isinstance(outputs, (list, tuple)):
            items = list(outputs)
        else:
            items = [outputs]
        if not items:
            raise InvalidModelProposal("model returned an empty action plan")
        if len(items) > 8:
            raise InvalidModelProposal("model action plan exceeds 8 actions")
        return [
            self.validate(packet, output, latency_ms=latency_ms, retries=retries)
            for output in items
        ]

    def validate(
        self,
        packet: ObservationPacket,
        output: Any,
        *,
        latency_ms: float = 0.0,
        retries: int = 0,
    ) -> ValidatedDecision:
        proposal = validate_model_output(output, observation=packet)
        target_kind, target_label = _element_match(
            packet.context,
            x=proposal.x,
            y=proposal.y,
        )
        return ValidatedDecision(
            proposal=proposal,
            observation_seq=packet.target.observation_seq,
            typed_target=packet.target,
            confidence=proposal.confidence,
            confidence_is_calibrated=False,
            model_latency_ms=latency_ms,
            target_kind=target_kind,
            target_label=target_label,
            retries=retries,
        )

    def decide(
        self,
        packet: ObservationPacket,
        *,
        instruction: str | None = None,
        history: Sequence[Mapping[str, Any]] | None = None,
    ) -> ValidatedDecision:
        prepared = self.prepare(packet, instruction=instruction, history=history)
        started = time.monotonic()
        try:
            output = call_model_sync(
                self._model,
                observation=prepared.observation,
                instruction=prepared.instruction,
                history=prepared.history,
                schema=prepared.schema,
            )
        except DecisionError:
            raise
        except Exception as exc:
            raise InvalidModelProposal(f"model proposal failed: {exc}") from exc
        latency_ms = (time.monotonic() - started) * 1000.0
        return self.validate(packet, output, latency_ms=latency_ms)

    async def decide_async(
        self,
        packet: ObservationPacket,
        *,
        cancel: asyncio.Event | None = None,
        instruction: str | None = None,
        history: Sequence[Mapping[str, Any]] | None = None,
    ) -> ValidatedDecision:
        prepared = self.prepare(packet, instruction=instruction, history=history)
        started = time.monotonic()
        try:
            output = await await_model(
                self._model,
                prepared,
                cancel=cancel,
            )
        except DecisionError:
            raise
        except asyncio.CancelledError:
            raise ModelDecisionCancelled("model inference cancelled") from None
        except Exception as exc:
            raise InvalidModelProposal(f"model proposal failed: {exc}") from exc
        latency_ms = (time.monotonic() - started) * 1000.0
        return self.validate(packet, output, latency_ms=latency_ms)


def call_model_sync(
    model: Any,
    *,
    observation: dict[str, Any],
    instruction: str,
    history: list[dict[str, Any]],
    schema: dict[str, Any],
) -> Any:
    result = model.propose(
        observation=observation,
        instruction=instruction,
        history=history,
        schema=schema,
        cancel=None,
    )
    if not inspect.isawaitable(result):
        return result
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(result)
    outcome: dict[str, Any] = {}

    def runner() -> None:
        try:
            outcome["value"] = asyncio.run(result)
        except BaseException as exc:  # noqa: BLE001 - propagated to caller below
            outcome["error"] = exc

    thread = threading.Thread(target=runner, daemon=True)
    thread.start()
    thread.join()
    if "error" in outcome:
        raise outcome["error"]
    return outcome.get("value")


async def await_model(
    model: Any,
    prepared: PreparedRequest,
    *,
    cancel: asyncio.Event | None = None,
) -> Any:
    result = model.propose(
        observation=prepared.observation,
        instruction=prepared.instruction,
        history=prepared.history,
        schema=prepared.schema,
        cancel=cancel,
    )
    if inspect.isawaitable(result):
        return await result
    return result


async def await_model_cancellable(
    model: Any,
    prepared: PreparedRequest,
    *,
    stop_event: threading.Event,
) -> Any:
    """Call the model while converting a session stop into cancellation."""

    if stop_event.is_set():
        raise ModelDecisionCancelled("stopped during inference")
    cancel = asyncio.Event()

    async def watch_stop() -> None:
        while not stop_event.is_set():
            await asyncio.sleep(0.01)
        cancel.set()

    watcher = asyncio.create_task(watch_stop())
    try:
        result = model.propose(
            observation=prepared.observation,
            instruction=prepared.instruction,
            history=prepared.history,
            schema=prepared.schema,
            cancel=cancel,
        )
        if not inspect.isawaitable(result):
            if stop_event.is_set():
                raise ModelDecisionCancelled("stopped during inference")
            return result
        task: asyncio.Task[Any] = asyncio.ensure_future(result)
        done, pending = await asyncio.wait(
            {task, watcher},
            return_when=asyncio.FIRST_COMPLETED,
        )
        if task in done and not stop_event.is_set():
            return task.result()
        cancel.set()
        if task in done and stop_event.is_set():
            # The model raced with stop; never use its result after stop.
            if not task.cancelled():
                with contextlib.suppress(BaseException):
                    task.exception()
            raise ModelDecisionCancelled("stopped during inference")
        task.cancel()
        with contextlib.suppress(BaseException):
            await task
        raise ModelDecisionCancelled("stopped during inference")
    finally:
        watcher.cancel()
        with contextlib.suppress(BaseException):
            await watcher


async def await_model_plan_cancellable(
    model: Any,
    prepared: PreparedRequest,
    *,
    stop_event: threading.Event,
    max_actions: int | None = None,
    register_cancel: Callable[[asyncio.AbstractEventLoop, asyncio.Event], Callable[[], None]]
    | None = None,
) -> Any:
    """Call the model plan method (or single propose fallback) with cancellation."""

    if stop_event.is_set():
        raise ModelDecisionCancelled("stopped during inference")
    cancel = asyncio.Event()
    unregister: Callable[[], None] | None = None
    if register_cancel is not None:
        unregister = register_cancel(asyncio.get_running_loop(), cancel)

    async def watch_stop() -> None:
        if register_cancel is not None:
            await cancel.wait()
            return
        while not stop_event.is_set():
            await asyncio.sleep(0.01)
        cancel.set()

    plan_method = getattr(model, "propose_plan", None)
    caller = plan_method if callable(plan_method) else model.propose
    call_kwargs: dict[str, Any] = {
        "observation": prepared.observation,
        "instruction": prepared.instruction,
        "history": prepared.history,
        "schema": prepared.schema,
        "cancel": cancel,
    }
    if max_actions is not None:
        try:
            has_max_actions = "max_actions" in inspect.signature(caller).parameters
        except TypeError, ValueError:
            has_max_actions = False
        if has_max_actions:
            call_kwargs["max_actions"] = max_actions
    watcher = asyncio.create_task(watch_stop())
    task: asyncio.Task[Any] | None = None
    try:
        result = caller(**call_kwargs)
        if not inspect.isawaitable(result):
            if stop_event.is_set() or cancel.is_set():
                raise ModelDecisionCancelled("stopped during inference")
            return result
        task = asyncio.ensure_future(result)
        done, _pending = await asyncio.wait(
            {task, watcher},
            return_when=asyncio.FIRST_COMPLETED,
        )
        if task in done and not stop_event.is_set() and not cancel.is_set():
            return task.result()
        cancel.set()
        if task in done and (stop_event.is_set() or cancel.is_set()):
            if not task.cancelled():
                with contextlib.suppress(BaseException):
                    task.exception()
            raise ModelDecisionCancelled("stopped during inference")
        task.cancel()
        with contextlib.suppress(BaseException):
            await task
        raise ModelDecisionCancelled("stopped during inference")
    except asyncio.CancelledError:
        cancel.set()
        if task is not None:
            task.cancel()
            with contextlib.suppress(BaseException):
                await task
        raise
    finally:
        if unregister is not None:
            unregister()
        watcher.cancel()
        with contextlib.suppress(BaseException):
            await watcher


__all__ = [
    "DecisionError",
    "InvalidModelProposal",
    "ModelDecider",
    "ModelDecisionCancelled",
    "PreparedRequest",
    "StaleObservationError",
    "ValidatedDecision",
    "assert_observation_fresh",
    "await_model",
    "await_model_cancellable",
    "await_model_plan_cancellable",
    "call_model_sync",
    "validate_model_output",
]
