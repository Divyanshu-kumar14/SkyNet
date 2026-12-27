"""Interactive listening and local review of speech-derived task requests."""

from __future__ import annotations

import os
import re
import select
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from queue import Empty, SimpleQueue
from typing import Any, Literal

from skynet_agent.protocol import ProtocolError
from skynet_agent.voice.asr import TranscriptValidationError, validate_transcript_text
from skynet_agent.voice.controller import match_wake_phrase
from skynet_agent.voice.streaming import Speech, StreamingListener

IntentKind = Literal["conversation", "task", "status", "cancel", "stop", "clarify"]
ACTIVE_STATES = {"queued", "running", "cancelling"}
CONFIRM_SECONDS = 15


@dataclass(frozen=True)
class Intent:
    kind: IntentKind
    value: str = ""


def route_final(event: Speech, wake_phrase: str | None) -> Intent | None:
    if event.kind != "final":
        return None
    try:
        text = validate_transcript_text(event.text)
    except TranscriptValidationError:
        return None
    if wake_phrase is not None:
        remainder = match_wake_phrase(text, wake_phrase)
        if remainder is None:
            return Intent("conversation", text)
        text = remainder
    command = text.rstrip(".?!").casefold()
    if command == "emergency stop":
        return Intent("stop")
    if command in {"task status", "show task status", "list tasks", "what is the task status"}:
        return Intent("status")
    if command in {"cancel task", "cancel running task"}:
        return Intent("cancel", "running" if command == "cancel running task" else "")
    task = re.fullmatch(r"(?:start|new) task[ :]+(.+)", text, re.IGNORECASE)
    if task:
        return Intent("task", task[1])
    if wake_phrase is not None or re.match(
        r"^(?:cancel|stop|emergency|task|start|new|open|close|delete|send|run|move|"
        r"please|can you|could you)\b",
        command,
    ):
        return Intent("clarify")
    return Intent("conversation", text)


@dataclass(frozen=True)
class Review:
    intent: Intent
    epoch: int
    number: int
    expires: float


Request = Callable[[str, dict[str, Any]], dict[str, Any]]


def _describe_tasks(reply: dict[str, Any]) -> tuple[list[tuple[str, str]], int, int]:
    result = reply["result"]
    tasks = [
        (task["task_id"], task["state"])
        for task in result["tasks"]
        if re.fullmatch(r"[0-9a-f]{32}", task["task_id"])
    ]
    return tasks, result["counts"]["active"], result["counts"]["queued"]


def terminal_session(
    listener: StreamingListener,
    request: Request,
    emergency_stop: Callable[[], int],
    wake_phrase: str | None,
    *,
    input_fd: int,
) -> int:
    """Poll the keyboard and microphone while short IPC calls run independently."""
    # One read-only query and one confirmed action may be in flight.
    results: SimpleQueue[tuple[str, int, Intent | None, str]] = SimpleQueue()
    busy: set[str] = set()
    pending: Review | None = None
    sequence = 0

    def show(message: str) -> None:
        print(message, file=sys.stderr, flush=True)

    def propose(intent: Intent, epoch: int) -> None:
        nonlocal pending, sequence
        if pending is not None:
            show("Review or decline the pending request first.")
            return
        sequence += 1
        pending = Review(intent, epoch, sequence, time.monotonic() + CONFIRM_SECONDS)
        label = {
            "task": f"Start task {intent.value!r}",
            "cancel": f"Cancel task {intent.value}",
            "stop": "Emergency stop all tasks",
        }[intent.kind]
        show(f"{label}. Type confirm {sequence} within {CONFIRM_SECONDS}s or type decline.")

    def dispatch(intent: Intent, epoch: int, *, confirmed: bool = False) -> None:
        lane = "action" if confirmed else "query"
        if lane in busy:
            show("A voice request is still pending.")
            return
        busy.add(lane)

        def work() -> None:
            followup = None
            try:
                if confirmed and intent.kind == "stop":
                    message = (
                        "Voice stop request completed."
                        if emergency_stop() == 0
                        else "Voice stop request could not be confirmed."
                    )
                else:
                    if confirmed and intent.kind == "task":
                        op, payload = (
                            "agent.submit",
                            {
                                "instruction": intent.value,
                                "wait_for_confirmation": False,
                            },
                        )
                    elif confirmed and intent.kind == "cancel":
                        op, payload = (
                            "agent.cancel",
                            {
                                "task_id": intent.value,
                                "reason": "user_voice_confirmed",
                            },
                        )
                    else:
                        op, payload = "agent.tasks", {"limit": 20}
                    reply = request(op, payload)
                    if reply.get("ok") is not True:
                        message = f"SkyNet rejected the request ({reply.get('error', {})!r})."
                    elif op == "agent.tasks":
                        tasks, running, queued = _describe_tasks(reply)
                        states = {"running"} if intent.value == "running" else ACTIVE_STATES
                        active = [task_id for task_id, state in tasks if state in states]
                        active_count = running if intent.value == "running" else running + queued
                        if intent.kind == "cancel" and active_count == len(active) == 1:
                            followup = Intent("cancel", active[0])
                            message = ""
                        elif intent.kind == "cancel":
                            message = "Specify a task ID with skynet cancel. " + ", ".join(active)
                        else:
                            message = ", ".join(f"{tid} {state}" for tid, state in tasks)
                            message = message or "No tasks."
                    else:
                        result = reply["result"]
                        message = f"Task {result['task_id']!r} {result['state']!r}."
            except (OSError, ProtocolError, RuntimeError, ValueError, KeyError, TypeError) as exc:
                message = f"Voice request failed ({exc!r})."
            results.put((lane, epoch, followup, message))

        threading.Thread(target=work, name="skynet-voice-ipc", daemon=True).start()

    show(
        "Continuous listening enabled. Type mute, unmute, decline, or quit. Ctrl+C closes the mic."
    )
    listener.enable()
    previous = ""
    while True:
        state = listener.service()
        epoch = listener.epoch
        if state != previous:
            show(f"Microphone {state}.")
            previous = state
        if listener.error is not None:
            show(f"Speech recognition failed ({listener.error}).")
            return 1
        if pending is not None and (
            pending.epoch != epoch or time.monotonic() >= pending.expires or state != "listening"
        ):
            pending = None
            show("Voice review expired.")
        # Keyboard is serviced before any new decoder output or task lookup.
        if select.select([input_fd], [], [], 0.025)[0]:
            data = os.read(input_fd, 4096)
            command = data.decode("utf-8", errors="replace").strip().casefold()
            if not data or command == "quit":
                return 0
            if command == "mute":
                pending = None
                listener.mute()
                continue
            if command == "unmute":
                listener.enable()
            elif command == "decline":
                pending = None
            elif pending is not None and command == f"confirm {pending.number}":
                if listener.epoch == pending.epoch and time.monotonic() < pending.expires:
                    dispatch(pending.intent, pending.epoch, confirmed=True)
                pending = None

        while True:
            try:
                lane, request_epoch, followup, message = results.get_nowait()
            except Empty:
                break
            busy.remove(lane)
            if lane == "action" or request_epoch == listener.epoch:
                if message:
                    show(message)
                if followup is not None:
                    propose(followup, request_epoch)

        event_epoch, events = listener.drain()
        for event in events:
            if event_epoch != listener.epoch:
                break
            if event.kind == "partial":
                try:
                    show(f"Partial  {validate_transcript_text(event.text)}")
                except TranscriptValidationError:
                    pass
            intent = route_final(event, wake_phrase)
            if intent is None:
                continue
            show(f"Final  {validate_transcript_text(event.text)}")
            if intent.kind in {"task", "stop"}:
                propose(intent, event_epoch)
            elif intent.kind in {"status", "cancel"}:
                dispatch(intent, event_epoch)
            elif intent.kind == "clarify":
                show("Say 'start task …', 'task status', 'cancel task', or 'emergency stop'.")
