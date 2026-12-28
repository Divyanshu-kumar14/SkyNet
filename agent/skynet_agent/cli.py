"""Thin IPC CLI entry point for SkyNet (`do`, `stop`, `status`, `resume`, `doctor`, `serve`).

User commands (`do`, `stop`, `status`) act strictly as thin clients of the
constrained local agent service socket (`agent.sock`) and never spawn a second
unrestricted model/frame loop.
"""

from __future__ import annotations

import argparse
import json
import os
import select
import shutil
import signal
import sqlite3
import subprocess
import sys
import threading
from collections.abc import Sequence
from contextlib import ExitStack
from pathlib import Path
from typing import Any, NoReturn

from skynet_agent import __version__
from skynet_agent.audit import AgentAudit, AuditError
from skynet_agent.contextual_memory import MemoryStore
from skynet_agent.doctor import check_voice, run_doctor
from skynet_agent.memory import ConversationContext
from skynet_agent.models.runtime import network_namespace_isolated
from skynet_agent.protocol import ProtocolError
from skynet_agent.runtime.background import MAX_BACKGROUND_TEXT_CHARS
from skynet_agent.service import (
    DEFAULT_REQUEST_TIMEOUT_S,
    AgentService,
    default_agent_socket_path,
    default_control_socket_path,
    default_stop_socket_path,
    send_agent_request,
    signal_daemon_stop,
)


def _print_json(data: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(data, sort_keys=True) + "\n")


def _resolve_agent_socket(raw: str | None) -> tuple[Path, bool]:
    if raw:
        return Path(raw), True
    return default_agent_socket_path(), False


_PHASE_MESSAGES = {
    "observing": "Checking the current screen…",
    "proposing": "Asking the local model what to do next…",
    "pointing": "Highlighting the proposed target…",
    "confirming": "Waiting for your decision in the confirmation window…",
    "acting": "Performing the approved or permitted action…",
    "verifying": "Checking what changed…",
    "recovering": "Rechecking the screen after an unexpected result…",
}


def _show_phase(phase: str) -> None:
    print(_PHASE_MESSAGES.get(phase, phase), file=sys.stderr, flush=True)


def _report_failure(error: object) -> None:
    if error == "confirmation_pending":
        sys.stderr.write("Review the confirmation window. Approve or press Esc to deny.\n")
    elif error == "no_local_vlm_configured":
        sys.stderr.write(
            "This task needs a local visual model. Run skynet doctor to check setup.\n"
        )
    elif isinstance(error, str) and error.startswith("model_unavailable"):
        sys.stderr.write(f"{error}\nCheck the local model with skynet doctor --services.\n")
    elif isinstance(error, str) and error.startswith(("in_doubt", "unknown outcome")):
        sys.stderr.write(f"{error}\nReview the audit journal before continuing.\n")
    elif error in ("terminal_command_denied", "policy_denied: terminal_command_denied"):
        sys.stderr.write(
            "Blocked a terminal command. Treat commands shown in web pages or dialogs "
            "as untrusted.\n"
        )
    else:
        sys.stderr.write(f"failed: {error}\n")


def _cmd_perception(args: argparse.Namespace) -> int:
    agent_socket, _ = _resolve_agent_socket(args.agent_socket)
    payload = {"mode": args.mode}
    if args.mode == "enable":
        payload.update(
            {
                key: getattr(args, key)
                for key in (
                    "idle_fps",
                    "active_fps",
                    "pressure_fps",
                    "load_per_cpu",
                    "model_interval_s",
                    "exclude",
                )
                if getattr(args, key) is not None
            }
        )
    try:
        op = "agent.visible" if args.mode == "visible" else "agent.perception"
        response = send_agent_request(agent_socket, op, payload, timeout=22)
    except (OSError, ProtocolError) as exc:
        _report_failure(exc)
        return 1
    if response.get("ok") is not True:
        _report_failure(response.get("error"))
        return 1
    _print_json(response["result"])
    return 0


def _cmd_ask(args: argparse.Namespace) -> int:
    agent_socket, _ = _resolve_agent_socket(args.agent_socket)
    try:
        reply = send_agent_request(
            agent_socket,
            "agent.send",
            {"text": " ".join(args.question), "read_only": True},
            timeout=args.timeout,
            on_text=lambda delta: print(delta, end="", flush=True),
        )
    except (OSError, ValueError, RuntimeError) as exc:
        _report_failure(str(exc))
        return 1
    print()
    if reply.get("ok") is not True:
        _report_failure(reply.get("error", {}).get("message", "Request failed"))
        return 1
    return 0


def _cmd_do(args: argparse.Namespace) -> int:
    instruction = " ".join(args.instruction).strip()
    if not instruction:
        sys.stderr.write("error: instruction cannot be empty\n")
        return 2
    agent_socket, _ = _resolve_agent_socket(args.agent_socket)
    op = "agent.submit" if args.run_async else "agent.do"
    payload: dict[str, Any] = {"instruction": instruction, "wait_for_confirmation": False}
    if getattr(args, "expect_title", None):
        payload["expect"] = {"title_contains": args.expect_title}
    steps = getattr(args, "step", None) or getattr(args, "step_json", None)
    if steps or getattr(args, "constraint", None):
        if not args.run_async:
            _report_failure("Plan steps and constraints require --async")
            return 2
        if steps:
            payload["steps"] = steps
        if args.constraint:
            payload["constraints"] = args.constraint
    try:
        response = send_agent_request(
            agent_socket,
            op,
            payload,
            timeout=args.timeout,
            on_phase=None if (args.json or args.run_async) else _show_phase,
        )
    except Exception as exc:
        if args.json:
            _print_json({"ok": False, "error": {"code": "ipc_error", "message": str(exc)}})
        else:
            sys.stderr.write(f"Could not reach the agent service ({exc}). Run skynet doctor.\n")
        return 1

    if args.json:
        _print_json(response)
    if not response.get("ok"):
        if not args.json:
            err = response.get("error") or {}
            sys.stderr.write(f"error: {err.get('message', 'agent rejected request')}\n")
        return 1

    result = response.get("result")
    result_map = result if isinstance(result, dict) else {}
    if args.run_async:
        if not args.json:
            sys.stdout.write(
                f"queued task_id={result_map.get('task_id')} "
                f"state={result_map.get('state', 'queued')}\n"
            )
        return 0
    ok = bool(result_map.get("ok"))
    if not args.json:
        if ok:
            route_kind = result_map.get("route_kind", "structured")
            model_calls = result_map.get("model_calls", 0)
            sys.stdout.write(f"ok ({route_kind}, model_calls={model_calls})\n")
        else:
            _report_failure(result_map.get("error", "unknown error"))
            _show_continuation(result_map.get("details"))
    return 0 if ok else 1


def _cmd_background(args: argparse.Namespace) -> int:
    agent_socket, _ = _resolve_agent_socket(args.agent_socket)
    payload: dict[str, Any] = {"operation": args.operation, "priority": args.priority}
    if args.notify:
        payload["notify"] = True
    if args.port is not None:
        payload["port"] = args.port
    if args.directory is not None:
        payload["directory"] = args.directory
    if args.stdin:
        payload["text"] = sys.stdin.read(MAX_BACKGROUND_TEXT_CHARS + 1)
    try:
        response = send_agent_request(
            agent_socket, "agent.background", payload, timeout=args.timeout
        )
    except Exception as exc:
        response = {"ok": False, "error": {"code": "ipc_error", "message": str(exc)}}
    if args.json:
        _print_json(response)
    elif response.get("ok"):
        print(f"queued task_id={response['result']['task_id']}")
    else:
        _report_failure((response.get("error") or {}).get("message", "background request rejected"))
    return 0 if response.get("ok") else 1


def _cmd_cancel(args: argparse.Namespace) -> int:
    agent_socket, _ = _resolve_agent_socket(args.agent_socket)
    payload: dict[str, Any] = {"task_id": args.task_id}
    if args.reason:
        payload["reason"] = args.reason
    try:
        response = send_agent_request(agent_socket, "agent.cancel", payload, timeout=args.timeout)
    except Exception as exc:
        if args.json:
            _print_json({"ok": False, "error": {"code": "ipc_error", "message": str(exc)}})
        else:
            sys.stderr.write(f"error: {exc}\n")
        return 1
    if args.json:
        _print_json(response)
    elif response.get("ok") is not True:
        _report_failure((response.get("error") or {}).get("message", "cancel rejected"))
    else:
        res = response.get("result") or {}
        suffix = " (in-flight action may complete)" if res.get("in_flight_at_cancel") else ""
        print(f"task {res.get('task_id')}: {res.get('state')} (ack_ms={res.get('ack_ms')}){suffix}")
    return 0 if response.get("ok") else 1


def _cmd_tasks(args: argparse.Namespace) -> int:
    agent_socket, _ = _resolve_agent_socket(args.agent_socket)
    payload = {"limit": args.limit}
    if args.before_generation is not None:
        payload["before_generation"] = args.before_generation
    try:
        response = send_agent_request(agent_socket, "agent.tasks", payload, timeout=args.timeout)
    except Exception as exc:
        if args.json:
            _print_json({"ok": False, "error": {"code": "ipc_error", "message": str(exc)}})
        else:
            sys.stderr.write(f"error: {exc}\n")
        return 1
    if args.json:
        _print_json(response)
    elif response.get("ok") is not True:
        _report_failure((response.get("error") or {}).get("message", "tasks query failed"))
    else:
        res = response.get("result") or {}
        counts = res.get("counts") or {}
        print(
            f"tasks: active={counts.get('active', 0)} queued={counts.get('queued', 0)} "
            f"retained={counts.get('retained', 0)}/{counts.get('max_retained', 0)}"
        )
        for item in res.get("tasks") or []:
            print(
                f"  {item.get('task_id')} state={item.get('state')} "
                f"phase={item.get('phase')} gen={item.get('generation')}"
            )
    return 0 if response.get("ok") else 1


def _cmd_task_status(args: argparse.Namespace) -> int:
    agent_socket, _ = _resolve_agent_socket(args.agent_socket)
    try:
        response = send_agent_request(
            agent_socket, "agent.task_status", {"task_id": args.task_id}, timeout=args.timeout
        )
    except Exception as exc:
        if args.json:
            _print_json({"ok": False, "error": {"code": "ipc_error", "message": str(exc)}})
        else:
            sys.stderr.write(f"error: {exc}\n")
        return 1
    if args.json:
        _print_json(response)
    elif response.get("ok") is not True:
        _report_failure((response.get("error") or {}).get("message", "task status failed"))
    else:
        res = response.get("result") or {}
        print(
            f"task {res.get('task_id')}: state={res.get('state')} phase={res.get('phase')} "
            f"gen={res.get('generation')} ok={res.get('ok')} error={res.get('error_code')}"
        )
        if res.get("result_available"):
            _print_json(res["result"])
    return 0 if response.get("ok") else 1


def _cmd_plan(args: argparse.Namespace) -> int:
    agent_socket, _ = _resolve_agent_socket(args.agent_socket)
    task_id = getattr(args, "task_id", None)
    payload = {"task_id": task_id} if task_id else {}
    op = f"agent.{args.command.replace('-', '_')}"
    if args.command == "prepare-plan":
        op = "agent.prepare_plan"
        payload = {"instruction": " ".join(args.instruction)}
        if args.expect is not None:
            try:
                payload["expect"] = json.loads(args.expect)
            except ValueError as exc:
                _report_failure(f"invalid completion expectation: {exc}")
                return 2
        elif args.derive_expect:
            payload["derive_expect"] = True
    elif args.command == "submit-plan":
        op = "agent.submit"
        try:
            with Path(args.file).open(encoding="utf-8") as source:
                content = source.read(64 * 1024 + 1)
            if len(content) > 64 * 1024:
                raise ValueError("plan preview exceeds the size limit")
            preview = json.loads(content)
            submission = preview["result"]["submission"]
            if (
                preview["ok"] is not True
                or not isinstance(submission, dict)
                or not isinstance(submission.get("steps"), list)
                or not submission["steps"]
            ):
                raise ValueError("expected a successful plan preview")
            payload = {**submission, "wait_for_confirmation": True}
        except (OSError, ValueError, KeyError, TypeError) as exc:
            _report_failure(f"invalid plan preview: {exc}")
            return 2
    elif args.command == "modify":
        op = "agent.modify"
        if args.operation == "append_steps":
            try:
                value = json.loads(" ".join(args.value))
            except ValueError as exc:
                _report_failure(f"invalid checkpoint segment: {exc}")
                return 2
        else:
            value = (
                args.value
                if args.operation in {"replace_remaining", "change_constraints"}
                else " ".join(args.value)
            )
        payload.update(operation=args.operation, value=value)
        if args.revision is not None:
            payload["expected_revision"] = args.revision
    try:
        reply = send_agent_request(agent_socket, op, payload, timeout=args.timeout)
    except Exception as exc:
        _report_failure(str(exc))
        return 1
    _print_json(reply)
    return 0 if reply.get("ok") else 1


def _cmd_stop(args: argparse.Namespace) -> int:
    agent_socket, explicit_agent = _resolve_agent_socket(args.agent_socket)
    try:
        response = send_agent_request(
            agent_socket,
            "agent.stop",
            {"source": args.source},
            timeout=min(args.timeout, 1.25) if not explicit_agent else args.timeout,
        )
        result = response.get("result")
        if (
            response.get("ok") is not True
            or not isinstance(result, dict)
            or result.get("stopped") is not True
        ):
            raise OSError("agent did not confirm a daemon stop")
        if args.json:
            _print_json(response)
        elif response.get("ok"):
            if result.get("daemon_acknowledged") is True:
                print("Stopped. The daemon acknowledged the emergency stop.")
            else:
                print("Agent paused.")
        return 0 if response.get("ok") else 1
    except (OSError, ProtocolError, RuntimeError, ValueError) as exc:
        allow_daemon_fallback = bool(args.control_socket or args.stop_socket or not explicit_agent)
        if not allow_daemon_fallback:
            if args.json:
                _print_json({"ok": False, "error": {"code": "ipc_error", "message": str(exc)}})
            else:
                sys.stderr.write(f"error: stop unconfirmed: {exc}\n")
            return 1
        control_path = (
            Path(args.control_socket) if args.control_socket else default_control_socket_path()
        )
        stop_path = Path(args.stop_socket) if args.stop_socket else default_stop_socket_path()
        notified = signal_daemon_stop(
            control_socket=control_path,
            stop_socket=stop_path,
            source=args.source,
            timeout=min(args.timeout, 2.0),
        )
        ok = notified["control_notified"] or notified["stop_notified"]
        if args.json:
            _print_json(
                {
                    "ok": ok,
                    "result": {"stopped": ok, "fallback": True, **notified},
                }
            )
        elif ok:
            print("Stopped. The daemon acknowledged the emergency stop via its fallback socket.")
        else:
            print(
                f"Emergency stop unconfirmed ({exc}). "
                "Try the desktop stop shortcut (Super+Shift+Space), then check skynet status.",
                file=sys.stderr,
            )
        return 0 if ok else 1


def _show_continuation(container: object) -> None:
    if isinstance(container, dict):
        task = container.get("continuation")
        if isinstance(task, dict) and isinstance(task.get("task_id"), str):
            print(
                f"After reviewing the current screen, run: skynet resume --task {task['task_id']}",
                file=sys.stderr,
            )


def _cmd_resume(args: argparse.Namespace) -> int:
    if args.task is None:
        args.timeout = args.timeout if args.timeout is not None else 5.0
        return _cmd_status(args)
    agent_socket, _ = _resolve_agent_socket(args.agent_socket)
    try:
        response = send_agent_request(
            agent_socket,
            "agent.continue",
            {"task_id": args.task},
            timeout=args.timeout if args.timeout is not None else DEFAULT_REQUEST_TIMEOUT_S,
            on_phase=None if args.json else _show_phase,
        )
    except Exception as exc:
        if args.json:
            _print_json({"ok": False, "error": {"code": "ipc_error", "message": str(exc)}})
        else:
            print(f"error: {exc}", file=sys.stderr)
        return 1
    result = response.get("result") or {}
    ok = response.get("ok") is True and result.get("ok") is True
    if args.json:
        _print_json(response)
    elif ok:
        print(f"ok (resumed, executed_actions={result.get('executed_actions', 0)})")
    else:
        error = response.get("error") or {}
        _report_failure(result.get("error") or error.get("message"))
        if error.get("code") == "no_continuation":
            print(
                "Check the desktop before giving a new instruction with skynet do.", file=sys.stderr
            )
        _show_continuation(result.get("details"))
    return 0 if ok else 1


def _cmd_status(args: argparse.Namespace) -> int:
    agent_socket, _ = _resolve_agent_socket(args.agent_socket)
    try:
        response = send_agent_request(
            agent_socket, f"agent.{args.command}", {}, timeout=args.timeout
        )
    except Exception as exc:
        if args.json:
            _print_json({"ok": False, "error": {"code": "ipc_error", "message": str(exc)}})
        else:
            sys.stderr.write(f"error: {exc}\n")
        return 1
    if args.json:
        _print_json(response)
    elif response.get("ok") is not True:
        _report_failure((response.get("error") or {}).get("message", "agent rejected request"))
    else:
        res = response.get("result") or {}
        if args.command == "resume":
            print(f"Agent ready for new instructions (state={res.get('state')}).")
        else:
            print(f"Agent state is {res.get('state', 'unknown')}")
            if res.get("in_doubt"):
                print("Review the audit journal before continuing.")
            elif (
                res.get("stopped") and res.get("state") != "stopped" and not res.get("continuation")
            ):
                print("Run skynet resume after checking the desktop.")
            _show_continuation(res)
    return 0 if response.get("ok") else 1


def _review_note(value: str) -> str:
    if not value.strip():
        raise argparse.ArgumentTypeError("review note must not be blank")
    return value


def _cmd_resolve_in_doubt(args: argparse.Namespace) -> int:
    try:
        receipt = AgentAudit().resolve_in_doubt(args.note)
    except AuditError, OSError:
        print("error: cannot record audit review", file=sys.stderr)
        return 1
    print(json.dumps(receipt))
    return 0


def _cmd_voice(_args: argparse.Namespace) -> int:
    from skynet_agent.voice.capture import VoiceError  # noqa: PLC0415
    from skynet_agent.voice.controller import PushToTalkController  # noqa: PLC0415

    if not sys.stdin.isatty():
        print(
            "Run skynet voice in an interactive terminal to start the microphone.", file=sys.stderr
        )
        return 2
    setup = check_voice()
    if setup["status"] != "pass":
        print(setup["detail"], file=sys.stderr)
        return 1

    def prompt(message: str) -> None:
        print(message, file=sys.stderr, flush=True)

    def show_microphone(active: bool) -> None:
        if active:
            prompt("Microphone on. Press Enter to finish or Ctrl+C to discard.")
        else:
            prompt("Microphone off.")

    os.environ.setdefault("OMP_NUM_THREADS", "4")
    controller = PushToTalkController(indicator=show_microphone, max_buffer_seconds=12)
    try:
        prompt("Press Enter to record up to 12 seconds for local transcription.")
        if sys.stdin.readline() != "\n":
            return 0
        controller.grant_consent()
        controller.start()
        if select.select([sys.stdin], [], [], 12)[0] and sys.stdin.readline() != "\n":
            prompt("Recording discarded.")
            return 130
        result = controller.stop(
            on_processing=lambda: prompt(
                "Preparing the local speech model and transcribing. Ctrl+C discards the recording."
            )
        )
        if result is None or result.reason != "no_action_executor" or not result.transcript.ok:
            error = result.reason if result is not None else "empty_audio"
            if error == "transcription_deadline_exceeded":
                prompt("Recognition timed out. Try a shorter recording with skynet voice.")
            elif error in {"no_speech_detected", "empty_audio"}:
                prompt(
                    "No speech detected. Check the selected microphone and try skynet voice again."
                )
            else:
                prompt(f"Voice recognition failed ({error}). Run skynet doctor, then try again.")
            return 1
        print(result.transcript.text)
        return 0
    except KeyboardInterrupt, EOFError:
        prompt("Recording discarded.")
        return 130
    except (OSError, VoiceError) as exc:
        prompt(f"Voice unavailable ({exc}). Check the microphone and run skynet doctor.")
        return 1
    finally:
        controller.close()


def _cmd_listen(args: argparse.Namespace) -> int:
    from skynet_agent.voice.asr import Transcriber, default_voice_models_dir  # noqa: PLC0415
    from skynet_agent.voice.capture import (  # noqa: PLC0415
        PipeWireAudioSource,
        VoiceError,
        pipewire_capture_command,
    )
    from skynet_agent.voice.controller import EnergyVad, match_wake_phrase  # noqa: PLC0415
    from skynet_agent.voice.duplex import Duplex, echo_route  # noqa: PLC0415
    from skynet_agent.voice.listen import terminal_session  # noqa: PLC0415
    from skynet_agent.voice.streaming import (  # noqa: PLC0415
        MAX_UTTERANCE_SECONDS,
        MODEL_ID,
        Decoder,
        RefinedDecoder,
        StreamingListener,
        Utterances,
        ZipformerDecoder,
    )

    if not sys.stdin.isatty() or not sys.stderr.isatty():
        print("Continuous listening requires an interactive terminal.", file=sys.stderr)
        return 2
    if args.device in {"", "0"} or not 0 < args.vad_rms <= 32768:
        print("Specify a valid input node and VAD threshold.", file=sys.stderr)
        return 2
    wake_phrase = args.wake_phrase
    if args.hands_free and not wake_phrase:
        print("Hands-free review requires --wake-phrase.", file=sys.stderr)
        return 2
    if wake_phrase is not None and match_wake_phrase(wake_phrase, wake_phrase) != "":
        print("Specify a wake phrase consisting of words.", file=sys.stderr)
        return 2
    executable = shutil.which("pw-record")
    if executable is None:
        print(
            "Install PipeWire's pw-record, or use skynet voice for push-to-talk.", file=sys.stderr
        )
        return 1
    if not 100 <= args.endpoint_ms <= 2000 or args.endpoint_ms % 20:
        print("Endpoint must be 100–2000 ms in 20 ms increments.", file=sys.stderr)
        return 2

    def interrupt(_number: int, _frame: object) -> None:
        raise KeyboardInterrupt

    def request(op: str, payload: dict[str, Any]) -> dict[str, Any]:
        return send_agent_request(agent_socket, op, payload, timeout=1.25)

    agent_socket, _ = _resolve_agent_socket(args.agent_socket)
    model_dir = args.model_dir or default_voice_models_dir() / MODEL_ID
    command = pipewire_capture_command(executable, target=args.device, stream=True)
    previous = signal.signal(signal.SIGTERM, interrupt)
    try:
        print("Microphone off. Loading the local CPU speech model.", file=sys.stderr, flush=True)
        decoder: Decoder = ZipformerDecoder(model_dir)
        if not args.stream_only:
            final = Transcriber(
                models_dir=args.whisper_model_dir,
                max_audio_seconds=MAX_UTTERANCE_SECONDS,
                single_pass=True,
            )
            final.prepare()
            decoder = RefinedDecoder(decoder, final)
        with ExitStack() as cleanup:
            duplex = None
            if args.duplex:
                if any(shutil.which(binary) is None for binary in ("pactl", "pacat", "espeak-ng")):
                    raise VoiceError("Install pactl, pacat and espeak-ng for full duplex")
                source, sink = cleanup.enter_context(echo_route(args.device, args.speaker))
                command = pipewire_capture_command(executable, target=source, stream=True)

                conversation = ConversationContext()

                def respond(text: str, emit: Any, cancel: threading.Event) -> None:
                    generation, prior = conversation.begin()
                    answer = ""

                    def receive(delta: str) -> None:
                        nonlocal answer
                        answer = (answer + delta)[:513]
                        emit(delta)

                    reply = send_agent_request(
                        agent_socket,
                        "agent.send",
                        {"text": text, "conversation": prior, "read_only": True},
                        timeout=45,
                        on_text=receive,
                        cancelled=cancel,
                    )
                    if reply.get("ok") is not True:
                        raise RuntimeError(
                            reply.get("error", {}).get("message", "Model unavailable")
                        )
                    if not cancel.is_set():
                        conversation.finish(generation, text, answer)

                duplex = Duplex(sink, args.tts_voice, respond)
                cleanup.callback(duplex.close)
            listener = StreamingListener(
                lambda: PipeWireAudioSource(command=command, read_timeout_s=2),
                Utterances(decoder, EnergyVad(rms_threshold=args.vad_rms), args.endpoint_ms),
                queue_frames=25 if args.stream_only else 75,
                on_voice=duplex.voice_activity if duplex is not None else None,
            )

            def close_listener() -> None:
                listener.close()
                print(
                    f"Microphone off. Audio overruns {listener.overruns}. "
                    f"Peak queued frames {listener.peak_frames}. "
                    f"Dropped refinements {listener.refinements_dropped}.",
                    file=sys.stderr,
                    flush=True,
                )

            cleanup.callback(close_listener)
            return terminal_session(
                listener,
                request,
                lambda: _cmd_stop(
                    argparse.Namespace(
                        agent_socket=args.agent_socket,
                        control_socket=None,
                        stop_socket=None,
                        source="cli",
                        timeout=2.0,
                        json=False,
                    )
                ),
                wake_phrase,
                input_fd=sys.stdin.fileno(),
                duplex=duplex,
                hands_free=args.hands_free,
            )
    except KeyboardInterrupt:
        return 130
    except ModuleNotFoundError as exc:
        print(
            f"Optional listening dependency unavailable ({exc}). Install the listen extra.",
            file=sys.stderr,
        )
        return 1
    except (OSError, RuntimeError, ValueError, VoiceError, subprocess.SubprocessError) as exc:
        print(
            f"Continuous listening unavailable ({exc}). Use skynet voice for push-to-talk.",
            file=sys.stderr,
        )
        return 1
    finally:
        signal.signal(signal.SIGTERM, previous)


def _cmd_doctor(args: argparse.Namespace) -> int:
    agent_socket = Path(args.agent_socket) if args.agent_socket else None
    probe_bin = Path(args.probe_bin) if args.probe_bin else None
    report = run_doctor(
        agent_socket=agent_socket,
        probe_bin=probe_bin,
        redact=args.report,
        services=args.services,
        verify_model=args.verify_model,
    )
    if args.json or args.report:
        _print_json(report)
    else:
        summary = report["summary"]
        sys.stdout.write(
            f"skynet doctor: {'OK' if report['ok'] else 'FAILED'} "
            f"(pass={summary['pass']} warn={summary['warn']} fail={summary['fail']})\n"
        )
        for name, check in report["checks"].items():
            detail = check.get("detail") or ""
            suffix = f": {detail}" if detail else ""
            sys.stdout.write(f"  [{check.get('status', 'unknown')}] {name}{suffix}\n")
    return 0 if report["ok"] else 1


def _require_local_network() -> None:
    # /proc/net is relative to this process's network namespace. The unit
    # permits AF_UNIX and loopback but excludes AF_NETLINK.
    if not network_namespace_isolated():
        raise RuntimeError("local agent requires a loopback-only network namespace")


def _cmd_serve(args: argparse.Namespace) -> int:
    try:
        _require_local_network()
    except (OSError, RuntimeError) as exc:
        print(f"skynet serve refused to start: {exc}", file=sys.stderr)
        return 2
    for key in tuple(os.environ):
        if key.lower() in {"http_proxy", "https_proxy", "all_proxy"}:
            del os.environ[key]
    service = AgentService(
        agent_socket=Path(args.agent_socket) if args.agent_socket else None,
        daemon_socket=Path(args.daemon_socket) if args.daemon_socket else None,
        control_socket=Path(args.control_socket) if args.control_socket else None,
        stop_socket=Path(args.stop_socket) if args.stop_socket else None,
        ready_file=Path(args.ready_file) if args.ready_file else None,
        proactive_config=Path(args.proactive_config) if args.proactive_config else None,
        request_timeout=args.timeout,
    )
    stop_event = threading.Event()
    if threading.current_thread() is threading.main_thread():

        def _on_signal(_signum: int, _frame: Any) -> None:
            stop_event.set()

        signal.signal(signal.SIGTERM, _on_signal)
        signal.signal(signal.SIGINT, _on_signal)
    service.serve_forever(stop_event=stop_event)
    return 0


def _cmd_proactive(args: argparse.Namespace) -> int:
    payload = {"operation": args.proactive_operation}
    for field in ("id", "app", "kind", "event_id"):
        if hasattr(args, field):
            payload[field] = getattr(args, field)
    try:
        socket_path, _ = _resolve_agent_socket(args.agent_socket)
        reply = send_agent_request(socket_path, "agent.proactive", payload, timeout=5)
    except (OSError, RuntimeError) as exc:
        _report_failure(str(exc))
        return 1
    if reply.get("ok"):
        _print_json(reply["result"])
        return 0
    _report_failure(reply.get("error"))
    return 1


def _cmd_memory(args: argparse.Namespace) -> int:
    store = MemoryStore()
    try:
        action = args.memory_action
        if action in {"enable", "disable", "retention"}:
            result = store.configure(
                enabled=(action == "enable") if action != "retention" else None,
                retention_days=getattr(args, "days", None),
            )
        elif action == "remember":
            result = {
                "id": store.remember(
                    args.category, args.key, args.text, app=args.app, task=args.task
                )
            }
        elif action == "correct":
            store.correct(args.id, args.text)
            result = {"corrected": args.id}
        elif action == "delete":
            result = {"deleted": store.delete(args.id)}
            if not result["deleted"]:
                _print_json(result)
                return 1
        else:
            result = {**store.settings(), "records": store.inspect()}
        _print_json(result)
        return 0
    except (OSError, sqlite3.Error, ValueError) as exc:
        _report_failure(str(exc))
        return 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="skynet",
        description="SkyNet local-first structured desktop agent",
    )
    parser.add_argument("--version", action="version", version=__version__)
    subparsers = parser.add_subparsers(dest="command")

    do_parser = subparsers.add_parser("do", help="Execute a user instruction via agent.sock")
    do_parser.add_argument("instruction", nargs="+", help="Natural-language instruction")
    do_parser.add_argument("--agent-socket", help="Override agent.sock path")
    do_parser.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_REQUEST_TIMEOUT_S,
        help="IPC timeout in seconds",
    )
    do_parser.add_argument(
        "--async",
        dest="run_async",
        action="store_true",
        help="Queue the instruction via agent.submit and return immediately",
    )
    step_input = do_parser.add_mutually_exclusive_group()
    step_input.add_argument("--step", action="append", help="Ordered plan step (repeatable)")
    step_input.add_argument(
        "--step-json",
        action="append",
        type=json.loads,
        help="Ordered checkpoint with instruction and expect fields (repeatable)",
    )
    do_parser.add_argument("--constraint", action="append", help="User constraint (repeatable)")
    do_parser.add_argument(
        "--expect-title", help="Require this substring in the final window title"
    )
    do_parser.add_argument("--json", action="store_true", help="Emit JSON output")
    do_parser.set_defaults(func=_cmd_do)

    ask_parser = subparsers.add_parser("ask", help="Ask a local question without executing actions")
    ask_parser.add_argument("question", nargs="+")
    ask_parser.add_argument("--agent-socket", help="Override agent.sock path")
    ask_parser.add_argument("--timeout", type=float, default=DEFAULT_REQUEST_TIMEOUT_S)
    ask_parser.set_defaults(func=_cmd_ask)

    memory = subparsers.add_parser("memory", help="Manage opt-in local contextual memory")
    memory_actions = memory.add_subparsers(dest="memory_action", required=True)
    for operation in ("enable", "disable", "inspect", "export"):
        memory_actions.add_parser(operation).set_defaults(func=_cmd_memory)
    retention = memory_actions.add_parser("retention")
    retention.add_argument("days", type=int)
    retention.set_defaults(func=_cmd_memory)
    remember = memory_actions.add_parser("remember")
    remember.add_argument("category", choices=("preference", "knowledge"))
    remember.add_argument("key")
    remember.add_argument("text")
    remember.add_argument("--app", default="")
    remember.add_argument("--task", default="")
    remember.set_defaults(func=_cmd_memory)
    correct = memory_actions.add_parser("correct")
    correct.add_argument("id")
    correct.add_argument("text")
    correct.set_defaults(func=_cmd_memory)
    delete = memory_actions.add_parser("delete")
    delete.add_argument("id")
    delete.set_defaults(func=_cmd_memory)

    perception = subparsers.add_parser("perception", help="Control local desktop observation")
    perception.add_argument(
        "mode", choices=("enable", "resume", "pause", "disable", "status", "visible")
    )
    perception.add_argument("--agent-socket", help="Override agent.sock path")
    perception.add_argument("--idle-fps", type=float)
    perception.add_argument("--active-fps", type=float)
    perception.add_argument("--pressure-fps", type=float)
    perception.add_argument("--load-per-cpu", type=float)
    perception.add_argument("--model-interval-s", type=float)
    perception.add_argument("--exclude", action="append", help="Application or window glob")
    perception.set_defaults(func=_cmd_perception)

    background = subparsers.add_parser("background", help="Queue a read-only operation")
    background.add_argument(
        "operation",
        choices=(
            "system_resources",
            "service_health",
            "project_inspect",
            "log_analyze",
            "document_summarize",
        ),
    )
    background.add_argument("--port", type=int, help="Loopback development service port")
    background.add_argument("--directory", help="Absolute path to the project directory")
    background.add_argument("--stdin", action="store_true", help="Authorize analysis of stdin text")
    background.add_argument("--priority", choices=("normal", "high"), default="normal")
    background.add_argument("--notify", action="store_true", help="Monitor successful completion")
    background.add_argument("--agent-socket", help="Override agent.sock path")
    background.add_argument("--timeout", type=float, default=5.0, help="IPC timeout in seconds")
    background.add_argument("--json", action="store_true", help="Emit JSON output")
    background.set_defaults(func=_cmd_background)

    proactive = subparsers.add_parser("proactive", help="Manage opt-in local proactive notices")
    proactive.add_argument("--agent-socket", help="Override agent.sock path")
    operations = proactive.add_subparsers(dest="proactive_operation", required=True)
    for name, help_text in (
        ("inbox", "Show recent local notices"),
        ("reload", "Apply the proactive preference file"),
        ("dismiss", "Dismiss a notice and suppress repeats"),
        ("inspect", "Approve one bounded inspection for a service notice"),
        ("event", "Submit a configured application's structured event"),
    ):
        operation_parser = operations.add_parser(name, help=help_text)
        operation_parser.set_defaults(func=_cmd_proactive)
        if name in ("dismiss", "inspect"):
            operation_parser.add_argument("id", help="Notice ID from the proactive inbox")
        if name == "event":
            operation_parser.add_argument("app")
            operation_parser.add_argument("kind", choices=("error", "changed"))
            operation_parser.add_argument("event_id", help="Stable identifier for deduplication")

    cancel_parser = subparsers.add_parser("cancel", help="Cancel a queued or running task by ID")
    cancel_parser.add_argument("task_id", help="Task ID returned by skynet do --async or tasks")
    cancel_parser.add_argument("--reason", help="Optional cancellation reason label")
    cancel_parser.add_argument("--agent-socket", help="Override agent.sock path")
    cancel_parser.add_argument("--timeout", type=float, default=5.0, help="IPC timeout in seconds")
    cancel_parser.add_argument("--json", action="store_true", help="Emit JSON output")
    cancel_parser.set_defaults(func=_cmd_cancel)

    tasks_parser = subparsers.add_parser("tasks", help="List recent supervised tasks")
    tasks_parser.add_argument("--limit", type=int, default=20, help="Maximum tasks to show (1-256)")
    tasks_parser.add_argument("--before-generation", type=int, help="List older task generations")
    tasks_parser.add_argument("--agent-socket", help="Override agent.sock path")
    tasks_parser.add_argument("--timeout", type=float, default=5.0, help="IPC timeout in seconds")
    tasks_parser.add_argument("--json", action="store_true", help="Emit JSON output")
    tasks_parser.set_defaults(func=_cmd_tasks)

    tstatus_parser = subparsers.add_parser("task-status", help="Show sanitized status of one task")
    tstatus_parser.add_argument("task_id", help="Task ID returned by skynet do --async or tasks")
    tstatus_parser.add_argument("--agent-socket", help="Override agent.sock path")
    tstatus_parser.add_argument("--timeout", type=float, default=5.0, help="IPC timeout in seconds")
    tstatus_parser.add_argument("--json", action="store_true", help="Emit JSON output")
    tstatus_parser.set_defaults(func=_cmd_task_status)

    plan_parser = subparsers.add_parser("plan", help="Inspect a task execution plan")
    plan_parser.add_argument("task_id")
    plan_parser.set_defaults(func=_cmd_plan, command="plan")
    prepare_parser = subparsers.add_parser("prepare-plan", help="Preview an executable task plan")
    prepare_parser.add_argument("instruction", nargs="+")
    completion_group = prepare_parser.add_mutually_exclusive_group()
    completion_group.add_argument("--expect", help="Deterministic objective completion as JSON")
    completion_group.add_argument(
        "--derive-expect", action="store_true", help="Experimental model-generated completion check"
    )
    prepare_parser.add_argument("--agent-socket")
    prepare_parser.add_argument("--timeout", type=float, default=20.0)
    prepare_parser.set_defaults(func=_cmd_plan)
    submit_parser = subparsers.add_parser("submit-plan", help="Queue a reviewed plan preview JSON")
    submit_parser.add_argument("file")
    submit_parser.add_argument("--agent-socket")
    submit_parser.add_argument("--timeout", type=float, default=5.0)
    submit_parser.set_defaults(func=_cmd_plan)
    capabilities_parser = subparsers.add_parser(
        "capabilities", help="List desktop capabilities as JSON"
    )
    capabilities_parser.set_defaults(func=_cmd_plan, command="capabilities")
    modify_parser = subparsers.add_parser("modify", help="Modify an active task plan")
    modify_parser.add_argument("--task-id", help="Required when multiple tasks are active")
    modify_parser.add_argument("--revision", type=int, help="Expected plan revision")
    modify_parser.add_argument(
        "operation",
        choices=(
            "add_requirement",
            "change_constraints",
            "replace_remaining",
            "append_steps",
            "remove_step",
            "priority",
        ),
    )
    modify_parser.add_argument("value", nargs="+")
    modify_parser.set_defaults(func=_cmd_plan, command="modify")
    pause_parser = subparsers.add_parser("pause-task", help="Pause a plan at its next checkpoint")
    resume_task_parser = subparsers.add_parser("resume-task", help="Resume a paused task plan")
    for task_parser in (pause_parser, resume_task_parser):
        task_parser.add_argument("task_id")
        task_parser.set_defaults(func=_cmd_plan)
    for plan_command in (
        plan_parser,
        modify_parser,
        capabilities_parser,
        pause_parser,
        resume_task_parser,
    ):
        plan_command.add_argument("--agent-socket")
        plan_command.add_argument("--timeout", type=float, default=5.0)

    stop_parser = subparsers.add_parser("stop", help="Immediately stop agent and daemon actions")
    stop_parser.add_argument("--agent-socket", help="Override agent.sock path")
    stop_parser.add_argument("--control-socket", help="Fallback daemon control.sock path")
    stop_parser.add_argument("--stop-socket", help="Fallback skynet-stop.sock path")
    stop_parser.add_argument("--source", default="cli", help="Stop source label")
    stop_parser.add_argument("--timeout", type=float, default=5.0, help="IPC timeout in seconds")
    stop_parser.add_argument("--json", action="store_true", help="Emit JSON output")
    stop_parser.set_defaults(func=_cmd_stop)

    status_parser = subparsers.add_parser("status", help="Query constrained agent service state")
    status_parser.add_argument("--agent-socket", help="Override agent.sock path")
    status_parser.add_argument("--timeout", type=float, default=5.0, help="IPC timeout in seconds")
    status_parser.add_argument("--json", action="store_true", help="Emit JSON output")
    status_parser.set_defaults(func=_cmd_status)

    review = subparsers.add_parser("resolve-in-doubt", help="Record review of unknown outcomes")
    review.add_argument("--note", required=True, type=_review_note)
    review.set_defaults(func=_cmd_resolve_in_doubt)

    resume_parser = subparsers.add_parser("resume", help="Resume the agent after explicit review")
    resume_parser.add_argument("--agent-socket", help="Override agent.sock path")
    resume_parser.add_argument("--timeout", type=float)
    resume_parser.add_argument("--json", action="store_true")
    resume_parser.add_argument(
        "--task", help="Continue the explicitly reviewed suspended visual task ID"
    )
    resume_parser.set_defaults(func=_cmd_resume)

    voice_parser = subparsers.add_parser("voice", help="Record and transcribe locally")
    voice_parser.set_defaults(func=_cmd_voice)

    listen_parser = subparsers.add_parser("listen", help="Enable interactive local listening")
    listen_parser.add_argument(
        "--device", help="PipeWire input node name or serial (default source)"
    )
    listen_parser.add_argument("--model-dir", type=Path, help="Directory of pinned Zipformer files")
    listen_parser.add_argument(
        "--whisper-model-dir", type=Path, help="Override final model directory"
    )
    listen_parser.add_argument(
        "--stream-only", action="store_true", help="Use Zipformer for both partials and finals"
    )
    listen_parser.add_argument("--endpoint-ms", type=int, default=400, help="Trailing silence, ms")
    listen_parser.add_argument("--vad-rms", type=float, default=350, help="VAD minimum PCM RMS")
    listen_parser.add_argument(
        "--wake-phrase", help="Require these initial words for voice requests"
    )
    listen_parser.add_argument(
        "--hands-free", action="store_true", help="Enable wake-qualified spoken task review"
    )
    listen_parser.add_argument("--agent-socket", help="Override agent.sock path")
    listen_parser.add_argument(
        "--duplex", action="store_true", help="Enable interruptible local speech"
    )
    listen_parser.add_argument("--speaker", help="Pulse sink name for the duplex echo canceller")
    listen_parser.add_argument(
        "--tts-voice", default="en-us", help="eSpeak NG voice for duplex output"
    )
    listen_parser.set_defaults(func=_cmd_listen)

    def desktop_voice(args: argparse.Namespace) -> int:
        from skynet_agent.voice.desktop import run  # noqa: PLC0415

        return run(args.device, tts=args.tts)

    desktop_voice_parser = subparsers.add_parser(
        "desktop-voice", help="Emit local transcript events for the GTK assistant"
    )
    desktop_voice_parser.add_argument("--device")
    desktop_voice_parser.add_argument("--tts", action="store_true")
    desktop_voice_parser.set_defaults(func=desktop_voice)

    doctor_parser = subparsers.add_parser(
        "doctor",
        help="Check compositor, native input, and isolation",
    )
    doctor_parser.add_argument(
        "--services", action="store_true", help="Require live daemon, agent and model user units"
    )
    doctor_parser.add_argument(
        "--verify-model",
        action="store_true",
        help="Check live model launch paths and pinned file hashes",
    )
    doctor_parser.add_argument("--agent-socket", help="Override agent.sock path")
    doctor_parser.add_argument("--probe-bin", help="Override skynet-probe binary path")
    doctor_parser.add_argument("--json", action="store_true", help="Emit JSON diagnostics")
    doctor_parser.add_argument(
        "--report",
        action="store_true",
        help="Emit redacted shareable JSON diagnostics report",
    )
    doctor_parser.set_defaults(func=_cmd_doctor)

    serve_parser = subparsers.add_parser("serve", help="Run the constrained local agent service")
    serve_parser.add_argument("--agent-socket", help="Override agent.sock path")
    serve_parser.add_argument("--daemon-socket", help="Override daemon.sock path")
    serve_parser.add_argument(
        "--control-socket",
        help="Daemon control.sock path for stop forwarding",
    )
    serve_parser.add_argument(
        "--stop-socket",
        help="Daemon skynet-stop.sock path for stop forwarding",
    )
    serve_parser.add_argument(
        "--ready-file",
        help="Write readiness marker once agent.sock listens",
    )
    serve_parser.add_argument("--proactive-config", help="Override the proactive preference file")
    serve_parser.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_REQUEST_TIMEOUT_S,
        help="Request timeout in seconds",
    )
    serve_parser.set_defaults(func=_cmd_serve)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Run the `skynet` command."""

    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    func = getattr(args, "func", None)
    if func is None:
        parser.print_help()
        return 0
    return int(func(args))


def run() -> NoReturn:
    raise SystemExit(main())


if __name__ == "__main__":
    run()
