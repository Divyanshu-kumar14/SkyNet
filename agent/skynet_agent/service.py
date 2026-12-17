"""Local constrained agent socket service (`skynet serve`).

Hosts `$XDG_RUNTIME_DIR/skynet/agent.sock` with `0700`/`0600` same-UID
enforcement, arbitrates thin-CLI requests (`agent.do`, `agent.stop`,
`agent.resume`, `agent.status`), and immediately forwards stop interrupts to
`skynetd` without blocking behind an active action turn.
"""

from __future__ import annotations

import json
import os
import socket
import stat
import threading
import time
from collections.abc import Callable
from dataclasses import asdict
from pathlib import Path
from typing import Any

from skynet_agent.audit import AgentAudit
from skynet_agent.router import Router
from skynet_agent.session import (
    AgentSession,
    DaemonPeer,
    SessionResult,
    SocketDaemonPeer,
    default_runtime_dir,
)
from skynet_agent.transport import JsonlConnection, verify_same_uid

AGENT_SOCKET_FILE = "agent.sock"
DAEMON_SOCKET_FILE = "daemon.sock"
CONTROL_SOCKET_FILE = "control.sock"
STOP_SOCKET_FILE = "skynet-stop.sock"
MAX_INSTRUCTION_CHARS = 2000
MAX_CONCURRENT_CLIENTS = 32


def default_agent_socket_path() -> Path:
    """Return the default `$XDG_RUNTIME_DIR/skynet/agent.sock` path."""

    return default_runtime_dir() / AGENT_SOCKET_FILE


def default_daemon_socket_path() -> Path:
    """Return the default `$XDG_RUNTIME_DIR/skynet/daemon.sock` path."""

    return default_runtime_dir() / DAEMON_SOCKET_FILE


def default_control_socket_path() -> Path:
    """Return the default `$XDG_RUNTIME_DIR/skynet/control.sock` path."""

    return default_runtime_dir() / CONTROL_SOCKET_FILE


def default_stop_socket_path() -> Path:
    """Return the default stop control socket path."""

    override = os.environ.get("SKYNET_STOP_SOCKET", "").strip()
    if override:
        return Path(override)
    return default_runtime_dir() / STOP_SOCKET_FILE


def _ensure_secure_dir(directory: Path) -> None:
    if directory.is_symlink():
        raise RuntimeError(f"refusing symlink runtime directory: {directory}")
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode):
        raise RuntimeError(f"runtime path is not a directory: {directory}")
    if info.st_uid != os.getuid():
        raise RuntimeError(f"runtime directory {directory} owned by wrong uid")
    if stat.S_IMODE(info.st_mode) != 0o700:
        os.chmod(directory, 0o700)


def _bind_agent_socket(socket_path: Path) -> socket.socket:
    _ensure_secure_dir(socket_path.parent)
    if socket_path.is_symlink():
        raise RuntimeError(f"refusing symlink at agent socket path: {socket_path}")
    try:
        info = socket_path.lstat()
    except FileNotFoundError:
        info = None
    if info is not None:
        if not stat.S_ISSOCK(info.st_mode):
            raise RuntimeError(f"agent socket path exists and is not a socket: {socket_path}")
        if info.st_uid != os.getuid():
            raise RuntimeError(f"agent socket {socket_path} is owned by another uid")
        probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        probe.settimeout(0.5)
        try:
            probe.connect(str(socket_path))
        except ConnectionRefusedError:
            socket_path.unlink(missing_ok=True)
        except OSError:
            socket_path.unlink(missing_ok=True)
        else:
            probe.close()
            raise RuntimeError(f"agent socket {socket_path} is already served")
        finally:
            try:
                probe.close()
            except OSError:
                pass

    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        listener.bind(str(socket_path))
        os.chmod(socket_path, 0o600)
        listener.listen(16)
        listener.settimeout(0.25)
    except Exception:
        listener.close()
        raise
    return listener


def _notify_systemd(message: str) -> None:
    raw_addr = os.environ.get("NOTIFY_SOCKET", "").strip()
    if not raw_addr:
        return
    addr: bytes | str = (
        b"\0" + raw_addr[1:].encode("utf-8") if raw_addr.startswith("@") else raw_addr
    )
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    try:
        sock.sendto(message.encode("utf-8"), addr)
    except OSError:
        pass
    finally:
        sock.close()


def _write_ready_file(path: Path, socket_path: Path) -> None:
    _ensure_secure_dir(path.parent)
    tmp_path = path.with_suffix(f"{path.suffix}.tmp.{os.getpid()}")
    payload = json.dumps({"ready": True, "socket": str(socket_path)}) + "\n"
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, payload.encode("utf-8"))
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(tmp_path, path)


def signal_daemon_stop(
    *,
    control_socket: Path | None,
    stop_socket: Path | None,
    source: str = "cli",
    timeout: float = 1.0,
) -> dict[str, bool]:
    """Send immediate stop commands to `skynetd` control and stop sockets."""

    control_notified = False
    stop_notified = False
    if control_socket is not None and control_socket.exists():
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(timeout)
        try:
            sock.connect(str(control_socket))
            verify_same_uid(sock)
            sock.sendall(b"stop\n")
            _ = sock.recv(4096)
            control_notified = True
        except OSError:
            pass
        finally:
            sock.close()

    if stop_socket is not None and stop_socket.exists():
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(timeout)
        try:
            sock.connect(str(stop_socket))
            verify_same_uid(sock)
            payload = json.dumps({"command": "stop", "source": source}) + "\n"
            sock.sendall(payload.encode("utf-8"))
            _ = sock.recv(4096)
            stop_notified = True
        except OSError:
            pass
        finally:
            sock.close()

    return {"control_notified": control_notified, "stop_notified": stop_notified}


def send_agent_request(
    socket_path: Path,
    op: str,
    payload: dict[str, Any] | None = None,
    *,
    timeout: float = 15.0,
) -> dict[str, Any]:
    """Send one JSONL request to the constrained agent socket and return its reply."""

    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    try:
        sock.connect(str(socket_path))
        verify_same_uid(sock)
        conn = JsonlConnection(sock)
        req_id = f"cli-{time.monotonic_ns()}"
        conn.send_frame({"id": req_id, "op": op, "payload": payload or {}})
        with conn.recv_frame() as frame:
            value = frame.value
        conn.close_pending()
    finally:
        sock.close()

    if not isinstance(value, dict) or "ok" not in value:
        raise RuntimeError(f"invalid response from agent socket {socket_path}")
    return value


def _optional_default_path(factory: Callable[[], Path]) -> Path | None:
    try:
        return factory()
    except RuntimeError:
        return None


class AgentService:
    """Single-user Unix-socket service driving structured-first `AgentSession`."""

    def __init__(
        self,
        *,
        agent_socket: Path | None = None,
        daemon_socket: Path | None = None,
        control_socket: Path | None = None,
        stop_socket: Path | None = None,
        daemon_factory: Callable[[], tuple[DaemonPeer, str]] | None = None,
        router: Router | None = None,
        audit: AgentAudit | None = None,
        ready_file: Path | None = None,
        request_timeout: float = 15.0,
    ) -> None:
        self._agent_socket = agent_socket or default_agent_socket_path()
        self._daemon_socket = daemon_socket or default_daemon_socket_path()
        if daemon_factory is None:
            self._control_socket = (
                control_socket
                if control_socket is not None
                else _optional_default_path(default_control_socket_path)
            )
            self._stop_socket = (
                stop_socket
                if stop_socket is not None
                else _optional_default_path(default_stop_socket_path)
            )
        else:
            self._control_socket = control_socket
            self._stop_socket = stop_socket
        self._daemon_factory = daemon_factory
        self._router = router if router is not None else Router()
        self._audit = audit if audit is not None else AgentAudit()
        self._ready_file = ready_file
        self._request_timeout = request_timeout

        self._do_lock = threading.Lock()
        self._control_lock = threading.Lock()
        self._client_slots = threading.BoundedSemaphore(MAX_CONCURRENT_CLIENTS)
        self._stopped_flag = threading.Event()
        self._shutdown_event = threading.Event()

        self._daemon: DaemonPeer | None = None
        self._session: AgentSession | None = None
        self._session_id: str | None = None
        self._listener: socket.socket | None = None
        self._accept_thread: threading.Thread | None = None
        self._workers: list[threading.Thread] = []

    @property
    def agent_socket(self) -> Path:
        return self._agent_socket

    def _connect_daemon(self) -> tuple[DaemonPeer, str]:
        if self._daemon_factory is not None:
            return self._daemon_factory()
        peer = SocketDaemonPeer(self._daemon_socket, timeout=self._request_timeout)
        session_id = peer.connect_and_start()
        return peer, session_id

    def _close_daemon_locked(self, *, end_session: bool) -> None:
        with self._control_lock:
            daemon = self._daemon
            self._daemon = None
        if isinstance(daemon, SocketDaemonPeer):
            daemon.close(end_session=end_session)

    def _ensure_session_locked(self) -> AgentSession:
        with self._control_lock:
            if self._session is not None and self._daemon is not None:
                return self._session
        daemon, session_id = self._connect_daemon()
        if self._stopped_flag.is_set():
            if isinstance(daemon, SocketDaemonPeer):
                daemon.close(end_session=False)
            raise RuntimeError("session is paused or stopped")
        with self._control_lock:
            session = AgentSession(
                daemon=daemon,
                router=self._router,
                audit=self._audit,
                session_id=session_id,
            )
            if self._stopped_flag.is_set():
                session.request_stop("cli")
            self._daemon = daemon
            self._session = session
            self._session_id = session_id
            return session

    def start(self) -> Path:
        """Bind `agent.sock`, emit readiness markers, and start accepting clients."""

        if self._listener is not None:
            return self._agent_socket
        self._shutdown_event.clear()
        listener = _bind_agent_socket(self._agent_socket)
        self._listener = listener
        self._accept_thread = threading.Thread(target=self._accept_loop, daemon=True)
        self._accept_thread.start()
        if self._ready_file is not None:
            _write_ready_file(self._ready_file, self._agent_socket)
        _notify_systemd("READY=1\nSTATUS=Listening on constrained agent socket\n")
        return self._agent_socket

    def serve_forever(self, stop_event: threading.Event | None = None) -> None:
        """Start serving and block until `stop_serving()` or `stop_event` triggers."""

        self.start()
        try:
            while not self._shutdown_event.is_set():
                if stop_event is not None and stop_event.is_set():
                    break
                time.sleep(0.05)
        finally:
            self.stop_serving()

    def stop_serving(self) -> None:
        """Close the listener socket, remove `agent.sock`, and release daemon resources."""

        if self._shutdown_event.is_set() and self._listener is None:
            return
        self._shutdown_event.set()
        _notify_systemd("STOPPING=1\n")
        if self._listener is not None:
            try:
                self._listener.close()
            except OSError:
                pass
            self._listener = None
        if self._accept_thread is not None:
            self._accept_thread.join(timeout=2.0)
            self._accept_thread = None
        with self._control_lock:
            workers = [worker for worker in self._workers if worker.is_alive()]
        for worker in workers:
            worker.join(timeout=1.0)
        self._close_daemon_locked(end_session=not self._stopped_flag.is_set())
        try:
            if self._agent_socket.exists() and not self._agent_socket.is_symlink():
                self._agent_socket.unlink(missing_ok=True)
        except OSError:
            pass

    def _accept_loop(self) -> None:
        listener = self._listener
        while listener is not None and not self._shutdown_event.is_set():
            try:
                client, _ = listener.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            if not self._client_slots.acquire(blocking=False):
                with client:
                    self._send_error(
                        client,
                        "cli",
                        "service_busy",
                        "too many concurrent agent client connections",
                    )
                continue
            worker = threading.Thread(target=self._handle_client, args=(client,), daemon=True)
            with self._control_lock:
                self._workers = [w for w in self._workers if w.is_alive()]
                self._workers.append(worker)
            worker.start()

    def _handle_client(self, client: socket.socket) -> None:
        try:
            self._serve_client_socket(client)
        finally:
            self._client_slots.release()

    def _serve_client_socket(self, client: socket.socket) -> None:
        with client:
            client.settimeout(self._request_timeout)
            try:
                verify_same_uid(client)
            except Exception as exc:
                self._send_error(client, "cli", "unauthorized", str(exc))
                return
            conn = JsonlConnection(client)
            try:
                try:
                    with conn.recv_frame() as frame:
                        request = frame.value
                except Exception as exc:
                    self._send_error(client, "cli", "invalid_request", str(exc))
                    return

                if not isinstance(request, dict) or not isinstance(request.get("op"), str):
                    self._send_error(client, "cli", "invalid_request", "missing string op")
                    return
                req_id = str(request.get("id") or "cli")
                op = request["op"]
                payload = request.get("payload")
                if payload is None:
                    payload = {}
                if not isinstance(payload, dict):
                    self._send_error(client, req_id, "invalid_request", "payload must be an object")
                    return

                response = self.dispatch(req_id, op, payload)
                try:
                    conn.send_frame(response)
                except OSError:
                    pass
            finally:
                conn.close_pending()

    @staticmethod
    def _send_error(sock: socket.socket, req_id: str, code: str, message: str) -> None:
        try:
            conn = JsonlConnection(sock)
            conn.send_frame(
                {"id": req_id, "ok": False, "error": {"code": code, "message": message}}
            )
        except OSError:
            pass

    def dispatch(self, req_id: str, op: str, payload: dict[str, Any]) -> dict[str, Any]:
        """Dispatch a single validated client IPC request."""

        if op == "agent.stop":
            return self._handle_stop(req_id, payload)
        if op == "agent.status":
            return self._handle_status(req_id)
        if op == "agent.resume":
            return self._handle_resume(req_id)
        if op == "agent.do":
            return self._handle_do(req_id, payload)
        return {
            "id": req_id,
            "ok": False,
            "error": {"code": "unsupported_op", "message": f"unsupported agent op {op!r}"},
        }

    def _handle_stop(self, req_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        raw_source = payload.get("source", "cli")
        source = str(raw_source) if isinstance(raw_source, str) and raw_source.strip() else "cli"
        with self._control_lock:
            self._stopped_flag.set()
            session = self._session
        if session is not None:
            session.request_stop(source=source)
            state = session.state
        else:
            state = "paused"
            self._audit.append_event(
                "session.stop",
                session_id=self._session_id or "pending",
                source=source,
            )

        daemon_stop = signal_daemon_stop(
            control_socket=self._control_socket,
            stop_socket=self._stop_socket,
            source=source,
        )
        return {
            "id": req_id,
            "ok": True,
            "result": {"stopped": True, "state": state, **daemon_stop},
        }

    def _handle_status(self, req_id: str) -> dict[str, Any]:
        with self._control_lock:
            session = self._session
            session_id = self._session_id
            stopped = self._stopped_flag.is_set()
        default_state = "paused" if stopped else "idle"
        return {
            "id": req_id,
            "ok": True,
            "result": {
                "state": session.state if session is not None else default_state,
                "stopped": stopped,
                "session_id": session_id,
                "model_calls": session.model_calls if session is not None else 0,
            },
        }

    def _handle_resume(self, req_id: str) -> dict[str, Any]:
        with self._do_lock:
            with self._control_lock:
                session = self._session
                if session is not None and session.state == "stopped":
                    return {
                        "id": req_id,
                        "ok": False,
                        "error": {
                            "code": "session_stopped",
                            "message": "terminal stop cannot resume",
                        },
                    }
                self._stopped_flag.clear()
                if session is not None:
                    session.resume()
                    state = session.state
                else:
                    state = "idle"
            return {"id": req_id, "ok": True, "result": {"resumed": True, "state": state}}

    def _handle_do(self, req_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        raw_instruction = payload.get("instruction")
        if not isinstance(raw_instruction, str) or not raw_instruction.strip():
            return {
                "id": req_id,
                "ok": False,
                "error": {
                    "code": "invalid_request",
                    "message": "instruction must be a non-empty string",
                },
            }
        instruction = raw_instruction.strip()
        if len(instruction) > MAX_INSTRUCTION_CHARS:
            return {
                "id": req_id,
                "ok": False,
                "error": {
                    "code": "invalid_request",
                    "message": f"instruction exceeds {MAX_INSTRUCTION_CHARS} characters",
                },
            }

        if self._stopped_flag.is_set():
            with self._control_lock:
                state = self._session.state if self._session is not None else "paused"
            return {
                "id": req_id,
                "ok": True,
                "result": asdict(
                    SessionResult(
                        ok=False,
                        state=state,
                        error="session is paused or stopped",
                    )
                ),
            }

        with self._do_lock:
            if self._stopped_flag.is_set():
                with self._control_lock:
                    state = self._session.state if self._session is not None else "paused"
                return {
                    "id": req_id,
                    "ok": True,
                    "result": asdict(
                        SessionResult(
                            ok=False,
                            state=state,
                            error="session is paused or stopped",
                        )
                    ),
                }
            try:
                session = self._ensure_session_locked()
            except Exception as exc:
                self._close_daemon_locked(end_session=False)
                return {
                    "id": req_id,
                    "ok": False,
                    "error": {"code": "daemon_unavailable", "message": str(exc)},
                }

            try:
                result = session.run_instruction(instruction)
            except Exception as exc:
                self._close_daemon_locked(end_session=False)
                return {
                    "id": req_id,
                    "ok": False,
                    "error": {"code": "execution_failed", "message": str(exc)},
                }

            if result.error and (
                "injection_suspended" in result.error
                or "stopped" in result.error
                or result.state in {"paused", "stopped"}
            ):
                if result.state in {"paused", "stopped"}:
                    self._stopped_flag.set()

            return {"id": req_id, "ok": True, "result": asdict(result)}
