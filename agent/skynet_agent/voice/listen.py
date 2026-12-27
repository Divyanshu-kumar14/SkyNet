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

from skynet_agent.perception import VISIBLE_QUESTIONS
from skynet_agent.protocol import ProtocolError
from skynet_agent.router import Router
from skynet_agent.voice.asr import TranscriptValidationError, validate_transcript_text
from skynet_agent.voice.controller import match_wake_phrase
from skynet_agent.voice.duplex import Duplex
from skynet_agent.voice.streaming import Speech, StreamingListener

IntentKind = Literal[
    "conversation",
    "task",
    "status",
    "visible",
    "cancel",
    "stop",
    "clarify",
    "silence",
    "discard",
    "system",
    "result",
    "modify",
    "plan",
    "confirm",
    "decline",
]
ACTIVE_STATES = {"queued", "running", "cancelling"}
CONFIRM_SECONDS = 15


@dataclass(frozen=True)
class Intent:
    kind: IntentKind
    value: str = ""


def route_final(
    event: Speech, wake_phrase: str | None, *, router: Router | None = None
) -> Intent | None:
    if event.kind != "final":
        return None
    try:
        text = validate_transcript_text(event.text)
    except TranscriptValidationError:
        return None
    return _route_transcript(text, wake_phrase, router=router)


def _route_transcript(text: str, wake_phrase: str | None, *, router: Router | None) -> Intent:
    if wake_phrase is not None:
        remainder = match_wake_phrase(text, wake_phrase)
        if remainder is None:
            return Intent("conversation", text)
        text = remainder
    command = text.rstrip(".?!").casefold()
    if router is not None and wake_phrase is not None:
        if command == "confirm request":
            return Intent("confirm")
        if command == "decline request":
            return Intent("decline")
    if command in VISIBLE_QUESTIONS:
        return Intent("visible")
    if command == "emergency stop":
        return Intent("stop")
    if command == "stop speaking":
        return Intent("silence")
    if command in {"cancel response", "cancel current response"}:
        return Intent("discard")
    if command == "check system status":
        return Intent("system")
    if command == "system status result":
        return Intent("result")
    if command in {"task status", "show task status", "list tasks", "what is the task status"}:
        return Intent("status")
    if command in {"cancel task", "cancel running task"}:
        return Intent("cancel", "running" if command == "cancel running task" else "")
    if task_id := re.fullmatch(r"cancel task ([0-9a-f]{32})", command):
        return Intent("cancel", task_id[1])
    if change := re.fullmatch(
        r"modify (?:task ([0-9a-f]{32})|(?:the )?(?:current |running )?task) to (.+)",
        text,
        re.IGNORECASE,
    ):
        return Intent(
            "modify", f"{(change[1] or 'current').casefold()} replace_remaining {change[2]}"
        )
    if re.match(r"^(?:please )?(?:restrict|limit) (?:the )?(?:results|task) to ", text, re.I):
        return Intent("modify", f"current add_requirement {text}")
    if requirement := re.fullmatch(r"add requirement (.+)", text, re.I):
        return Intent("modify", f"current add_requirement {requirement[1]}")
    if constraints := re.fullmatch(r"(?:change|set) task constraints to (.+)", text, re.I):
        return Intent("modify", f"current change_constraints {constraints[1]}")
    if removal := re.fullmatch(r"remove step (s[0-9]+)", command):
        return Intent("modify", f"current remove_step {removal[1]}")
    if priority := re.fullmatch(r"(?:change|set) task priority to (high|normal)", command):
        return Intent("modify", f"current priority {priority[1]}")
    if plan := re.fullmatch(r"(?:show|inspect) (?:task )?plan(?: ([0-9a-f]{32}))?", command):
        return Intent("plan", plan[1] or "")

    task = re.fullmatch(r"(?:start|new) task[ :]+(.+)", text, re.IGNORECASE)
    if task:
        return Intent("task", task[1])
    if router is not None and wake_phrase is not None:
        decision = router.classify_input(text)
        if decision.route in {"structured", "visual_task"}:
            return Intent("task", decision.text)
    if not command or re.match(
        r"^(?:cancel|stop|emergency|task|start|new|open|close|delete|send|run|move|modify|"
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
    duplex: Duplex | None = None,
    hands_free: bool = False,
) -> int:
    """Poll the keyboard and microphone while short IPC calls run independently."""
    if hands_free and not wake_phrase:
        raise ValueError("Hands-free review requires a wake phrase")
    router = Router() if hands_free else None
    # One read-only query and one confirmed action may be in flight.
    results: SimpleQueue[tuple[str, int, Intent | None, str]] = SimpleQueue()
    busy: set[str] = set()
    pending: Review | None = None
    system_task: str | None = None
    system_result: str | None = None
    next_status = 0.0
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
            "system": "Check system resources in the background",
            "modify": f"Modify active task {intent.value!r}",
        }[intent.kind]
        show(f"{label}. Type confirm {sequence} within {CONFIRM_SECONDS}s or type decline.")
        if hands_free:
            spoken = (
                f"{label}. Say {wake_phrase}, confirm request, or {wake_phrase}, decline request."
            )
            show(spoken)
            if duplex is not None:
                duplex.answer(f"{label}. Please review the request.", show, verbatim=True)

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
                                "wait_for_confirmation": True,
                            },
                        )
                    elif confirmed and intent.kind == "system":
                        op, payload = "agent.background", {"operation": "system_resources"}
                    elif confirmed and intent.kind == "modify":
                        task_id, revision, operation, instruction = intent.value.split(" ", 3)
                        op, payload = (
                            "agent.modify",
                            {
                                "task_id": task_id,
                                "expected_revision": int(revision),
                                "operation": operation,
                                "value": [instruction]
                                if operation in {"replace_remaining", "change_constraints"}
                                else instruction,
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
                    elif intent.kind in {"modify", "plan"}:
                        target, _, instruction = intent.value.partition(" ")
                        if target in {"current", ""}:
                            task_reply = request("agent.tasks", {"limit": 20})
                            tasks, running, queued = _describe_tasks(task_reply)
                            active = [tid for tid, state in tasks if state in {"running", "queued"}]
                            if running + queued != 1 or len(active) != 1:
                                raise ValueError("Specify a task ID to resolve the active task")
                            target = active[0]
                        op, payload = "agent.plan", {"task_id": target}
                    elif intent.kind == "visible":
                        op, payload = "agent.visible", {}
                    elif intent.kind == "result":
                        op, payload = "agent.task_status", {"task_id": intent.value}
                    else:
                        op, payload = "agent.tasks", {"limit": 20}
                    reply = request(op, payload)
                    if reply.get("ok") is not True:
                        message = f"SkyNet rejected the request ({reply.get('error', {})!r})."
                    elif op == "agent.visible":
                        view = reply["result"]
                        if not view.get("fresh"):
                            message = "No fresh desktop observation is available."
                        else:
                            window = view["focused_window"]["title"] or view["active_application"]
                            names = [name for _, name, _ in view["untrusted_ui"][:5] if name]
                            details = view.get("untrusted_visual_description") or ", ".join(names)
                            message = f"Focused window: {window or 'none'}. {details}"
                    elif op == "agent.plan":
                        result = reply["result"]
                        if intent.kind == "modify":
                            if result["state"] not in {"running", "queued"}:
                                raise ValueError("Specify an active planned task")
                            followup = Intent(
                                "modify", f"{target} {result['plan_revision']} {instruction}"
                            )
                            message = ""
                        else:
                            remaining = ", ".join(
                                f"{step['step_id']}: {step['instruction']}"
                                for step in result["remaining_steps"]
                            )
                            message = (
                                f"Task {target}, revision {result['plan_revision']}. "
                                f"Remaining steps: {remaining}"
                            )
                    elif op == "agent.modify":
                        result = reply["result"]
                        message = (
                            f"Task {result['task_id']} revision {result['plan_revision']} accepted."
                        )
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
                    elif op == "agent.task_status":
                        record = reply["result"]
                        if record["state"] in ACTIVE_STATES:
                            message = ""
                        else:
                            followup = Intent("result")
                            reading = record.get("result", {})
                            if record["state"] == "completed" and "logical_cpus" in reading:
                                memory = reading["physical_memory_bytes"] / 1024**3
                                load = reading["load_average"][0]
                                message = (
                                    f"System status. {reading['logical_cpus']} logical CPUs, "
                                    f"{memory:.1f} GiB RAM, one-minute load {load:.2f}."
                                )
                            else:
                                message = f"System check {record['state']}."
                    else:
                        result = reply["result"]
                        if op == "agent.background":
                            followup = Intent("system", result["task_id"])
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
            if duplex is not None and state != "listening":
                duplex.silence(cancel_response=True)
                duplex.voice_activity(False)
            previous = state
        if listener.error is not None:
            show(f"Speech recognition failed ({listener.error}).")
            return 1
        if pending is not None and (
            pending.epoch != epoch or time.monotonic() >= pending.expires or state != "listening"
        ):
            pending = None
            show("Voice review expired.")
        if system_task is not None and "query" not in busy and time.monotonic() >= next_status:
            next_status = time.monotonic() + 0.5
            dispatch(Intent("result", system_task), epoch)
        # Keyboard is serviced before any new decoder output or task lookup.
        if select.select([input_fd], [], [], 0.025)[0]:
            data = os.read(input_fd, 4096)
            command = data.decode("utf-8", errors="replace").strip().casefold()
            if not data or command == "quit":
                return 0
            if command == "mute":
                pending = None
                if duplex is not None:
                    duplex.silence(cancel_response=True)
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
                    if followup.kind == "system":
                        system_task = followup.value
                        system_result = None
                    elif followup.kind == "result":
                        system_task = None
                        system_result = message
                    else:
                        propose(followup, request_epoch)

        event_epoch, events = listener.drain()
        for event in events:
            if event_epoch != listener.epoch:
                break
            if (
                duplex is not None
                and event.kind in {"partial", "final"}
                and duplex.matches_playback(event.text, event.speech_end_at)
            ):
                continue
            if event.kind == "partial":
                try:
                    text = validate_transcript_text(event.text)
                except TranscriptValidationError:
                    continue
                preview = _route_transcript(text, wake_phrase, router=router)
                show(f"Partial (tentative {preview.kind})  {text}")
                continue
            intent = route_final(event, wake_phrase, router=router)
            if intent is None:
                continue
            show(f"Final  {validate_transcript_text(event.text)}")
            if intent.kind == "confirm":
                if (
                    pending is not None
                    and pending.epoch == listener.epoch
                    and time.monotonic() < pending.expires
                    and state == "listening"
                ):
                    dispatch(pending.intent, pending.epoch, confirmed=True)
                    pending = None
                else:
                    show("No voice request awaiting confirmation.")
            elif intent.kind == "decline":
                pending = None
                show("Voice request declined.")
            elif intent.kind == "stop":
                # Emergency stop must execute immediately without confirmation or lane blocking.
                if duplex is not None:
                    duplex.silence(cancel_response=True)
                pending = None

                def _run_stop() -> None:
                    show(
                        "Voice stop request completed."
                        if emergency_stop() == 0
                        else "Voice stop request could not be confirmed."
                    )

                threading.Thread(target=_run_stop, name="skynet-voice-stop", daemon=True).start()
            elif intent.kind == "system" and system_task is not None:
                show("A system check is pending.")
            elif intent.kind in {"task", "system"} or (
                intent.kind == "cancel" and len(intent.value) == 32
            ):
                propose(intent, event_epoch)
            elif intent.kind in {"status", "cancel", "visible", "modify", "plan"}:
                dispatch(intent, event_epoch)
            elif intent.kind == "result":
                if duplex is not None and system_result:
                    duplex.answer(system_result, show, verbatim=True)
                else:
                    show(
                        system_result
                        or (
                            "A system check is pending."
                            if system_task
                            else "No system check is pending."
                        )
                    )
            elif duplex is not None and intent.kind in {"silence", "discard"}:
                duplex.silence(cancel_response=intent.kind == "discard")
            elif duplex is not None and intent.kind == "conversation":
                if not duplex.superseded_utterance(event.speech_end_at):
                    duplex.answer(intent.value, show)
            elif intent.kind == "clarify":
                show("Say 'start task …', 'task status', 'cancel task', or 'emergency stop'.")
