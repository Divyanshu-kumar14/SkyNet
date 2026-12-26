"""Thin IPC CLI entry point for SkyNet (`do`, `stop`, `status`, `resume`, `doctor`, `serve`).

User commands (`do`, `stop`, `status`) act strictly as thin clients of the
constrained local agent service socket (`agent.sock`) and never spawn a second
unrestricted model/frame loop.
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import sys
import threading
from collections.abc import Sequence
from pathlib import Path
from typing import Any, NoReturn

from skynet_agent import __version__
from skynet_agent.audit import AgentAudit, AuditError
from skynet_agent.doctor import run_doctor
from skynet_agent.models.runtime import network_namespace_isolated
from skynet_agent.protocol import ProtocolError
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


def _report_failure(error: object) -> None:
    if error == "confirmation_pending":
        sys.stderr.write("confirmation pending — approve or cancel on the overlay\n")
    elif error in ("terminal_command_denied", "policy_denied: terminal_command_denied"):
        sys.stderr.write(
            "Blocked a terminal command. Treat commands shown in web pages or dialogs "
            "as untrusted.\n"
        )
    else:
        sys.stderr.write(f"failed: {error}\n")


def _cmd_do(args: argparse.Namespace) -> int:
    instruction = " ".join(args.instruction).strip()
    if not instruction:
        sys.stderr.write("error: instruction cannot be empty\n")
        return 2
    agent_socket, _ = _resolve_agent_socket(args.agent_socket)

    def show_phase(phase: str) -> None:
        print(phase, file=sys.stderr, flush=True)

    try:
        response = send_agent_request(
            agent_socket,
            "agent.do",
            {"instruction": instruction, "wait_for_confirmation": False},
            timeout=args.timeout,
            on_phase=None if args.json else show_phase,
        )
    except Exception as exc:
        if args.json:
            _print_json({"ok": False, "error": {"code": "ipc_error", "message": str(exc)}})
        else:
            sys.stderr.write(f"error: failed to reach agent service: {exc}\n")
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
            sys.stdout.write("stopped\n")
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
            sys.stdout.write("stopped daemon via fallback socket\n")
        else:
            sys.stderr.write(f"error: stop failed ({exc})\n")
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
            on_phase=None if args.json else lambda phase: print(phase, file=sys.stderr, flush=True),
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
        _report_failure(result.get("error") or (response.get("error") or {}).get("message"))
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
    else:
        res = response.get("result") or {}
        field = "resumed" if args.command == "resume" else "stopped"
        sys.stdout.write(f"state={res.get('state')} {field}={res.get(field)}\n")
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
    do_parser.add_argument("--json", action="store_true", help="Emit JSON output")
    do_parser.set_defaults(func=_cmd_do)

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
