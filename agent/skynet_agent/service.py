"""Local constrained agent socket service (`skynet serve`).

Hosts `$XDG_RUNTIME_DIR/skynet/agent.sock` with `0700`/`0600` same-UID
enforcement, arbitrates thin-CLI requests (`agent.do`, `agent.propose`,
`agent.stop`, `agent.resume`, `agent.status`), and immediately forwards stop
interrupts to `skynetd` without blocking behind an active action turn.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import inspect
import json
import logging
import os
import queue
import re
import select
import socket
import sqlite3
import stat
import threading
import time
from collections.abc import AsyncIterator, Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager, nullcontext
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any

from skynet_agent.action import ActionProposal
from skynet_agent.audit import AgentAudit, AuditError
from skynet_agent.contextual_memory import MemoryStore
from skynet_agent.intents import TASK_ID_PREFIX_PATTERN, SemanticIntent, TaskFollowup, match_intent
from skynet_agent.loop import HEARTBEAT_INTERVAL_S
from skynet_agent.memory import conversation_history
from skynet_agent.models.admission import ModelAdmission
from skynet_agent.models.base import (
    MAX_IMAGE_BYTES,
    ModelCancelledError,
    ModelError,
    default_model_id,
    default_socket_path,
    load_action_schema,
    load_model_manifest,
    resolve_models_lock,
)
from skynet_agent.models.llama import VLMClient, model_display_name
from skynet_agent.observe import DaemonObserver
from skynet_agent.perception import Perception, Pixels, Sample, Settings, prepare_pixels
from skynet_agent.protocol import ProtocolError
from skynet_agent.router import Router
from skynet_agent.runtime import (
    AgentSupervisor,
    SubmittedTask,
    TaskExecutionContext,
    TaskOutcome,
    TaskQueueFullError,
    TaskState,
)
from skynet_agent.runtime.events import EventType
from skynet_agent.runtime.plans import MAX_INITIAL_STEPS, PlanStep, TaskPlan
from skynet_agent.runtime.proactive import LOG as PROACTIVE_LOG
from skynet_agent.runtime.proactive import Proactive, default_profile_path
from skynet_agent.runtime.proactive_sources import read_local_json, write_local_json
from skynet_agent.runtime.tasks import ExecutionClass
from skynet_agent.session import (
    AgentSession,
    DaemonPeer,
    SessionResult,
    SocketDaemonPeer,
    default_runtime_dir,
)
from skynet_agent.transport import JsonlConnection, verify_same_uid
from skynet_agent.verify import Expect, FrameStable, expects_from_payload
from skynet_agent.voice.asr import validate_transcript_text

LOG = logging.getLogger(__name__)

AGENT_SOCKET_FILE = "agent.sock"
DAEMON_SOCKET_FILE = "daemon.sock"
CONTROL_SOCKET_FILE = "control.sock"
STOP_SOCKET_FILE = "skynet-stop.sock"
MAX_INSTRUCTION_CHARS = 2000
MAX_CONCURRENT_CLIENTS = 32
MAX_CONTROL_CLIENTS = 8
CONTROL_MAX_FRAME_BYTES = 64 * 1024
REQUEST_READ_TIMEOUT_S = 5.0
_CONTROL_CLASSES = {
    "agent.cancel": ExecutionClass.FOREGROUND_CONTROL,
    "agent.desktop_settings": ExecutionClass.FOREGROUND_CONTROL,
    "agent.capabilities": ExecutionClass.FOREGROUND_CONTROL,
    "agent.modify": ExecutionClass.FOREGROUND_CONTROL,
    "agent.pause_task": ExecutionClass.FOREGROUND_CONTROL,
    "agent.resume_task": ExecutionClass.FOREGROUND_CONTROL,
    "agent.plan": ExecutionClass.FOREGROUND_CONTROL,
    "agent.status": ExecutionClass.FOREGROUND_CONTROL,
    "agent.perception": ExecutionClass.FOREGROUND_CONTROL,
    "agent.runtime_status": ExecutionClass.FOREGROUND_CONTROL,
    "agent.task_status": ExecutionClass.FOREGROUND_CONTROL,
    "agent.tasks": ExecutionClass.FOREGROUND_CONTROL,
    "agent.resume": ExecutionClass.FOREGROUND_CONTROL,
    "agent.stop": ExecutionClass.SAFETY_CONTROL,
}


def _agent_control_path(path: Path) -> Path:
    return path.with_suffix(".ctl")


DEFAULT_MAX_SECONDS = 300
REQUEST_TIMEOUT_MARGIN_S = 30.0
DEFAULT_REQUEST_TIMEOUT_S = DEFAULT_MAX_SECONDS + REQUEST_TIMEOUT_MARGIN_S
AGENT_MAX_FRAME_BYTES = 4 * ((MAX_IMAGE_BYTES + 2) // 3) + 1024 * 1024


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


def _send_stop(path: Path, payload: bytes, timeout: float) -> bool:
    """Only count a complete positive stop acknowledgement from a same-UID peer."""
    deadline = time.monotonic() + timeout
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(timeout)
            sock.connect(str(path))
            verify_same_uid(sock)
            sock.settimeout(max(0.001, deadline - time.monotonic()))
            sock.sendall(payload)
            line = bytearray()
            while len(line) < 4096:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                sock.settimeout(remaining)
                chunk = sock.recv(4096 - len(line))
                if not chunk:
                    return False
                line.extend(chunk)
                if b"\n" in line:
                    reply = json.loads(line.partition(b"\n")[0])
                    return (
                        isinstance(reply, dict)
                        and reply.get("ok") is True
                        and reply.get("command") == "stop"
                    )
    except OSError, ProtocolError, ValueError, RecursionError, OverflowError:
        return False
    return False


def signal_daemon_stop(
    *,
    control_socket: Path | None,
    stop_socket: Path | None,
    source: str = "cli",
    timeout: float = 1.0,
) -> dict[str, bool]:
    """Allow the independent stop listener to interrupt a blocked control channel."""
    payload = (json.dumps({"command": "stop", "source": source}) + "\n").encode()
    if control_socket is not None and stop_socket is not None:
        with ThreadPoolExecutor(max_workers=1) as pool:
            independent = pool.submit(_send_stop, stop_socket, payload, timeout)
            control = _send_stop(control_socket, b"stop\n", timeout)
            stopped = independent.result()
    else:
        stopped = stop_socket is not None and _send_stop(stop_socket, payload, timeout)
        control = control_socket is not None and _send_stop(control_socket, b"stop\n", timeout)
    return {"control_notified": control, "stop_notified": stopped}


_ACTION_PHASES = frozenset(
    {"observing", "proposing", "pointing", "confirming", "acting", "verifying", "recovering"}
)


class _PhaseStream:
    """Transfer advisory phase frames to the requesting IPC thread."""

    def __init__(self, send: Callable[[str], None]) -> None:
        self._send = send
        self._pending: queue.Queue[str] = queue.Queue(maxsize=32)

    def __call__(self, phase: str) -> None:
        try:
            self._pending.put_nowait(phase)
        except queue.Full:
            pass  # Authoritative progress remains available from the registry.

    def drain(self) -> None:
        for _ in range(self._pending.maxsize):
            try:
                phase = self._pending.get_nowait()
            except queue.Empty:
                break
            self._send(phase)


def send_agent_request(
    socket_path: Path,
    op: str,
    payload: dict[str, Any] | None = None,
    *,
    timeout: float = DEFAULT_REQUEST_TIMEOUT_S,
    on_phase: Callable[[str], None] | None = None,
    on_text: Callable[[str], None] | None = None,
    cancelled: threading.Event | None = None,
) -> dict[str, Any]:
    """Return the reply, optionally reporting action phases on the same connection."""

    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    try:
        if op in _CONTROL_CLASSES:
            try:
                sock.connect(str(_agent_control_path(socket_path)))
            except FileNotFoundError:
                # Compatibility with services predating the reserved listener.
                sock.connect(str(socket_path))
        else:
            sock.connect(str(socket_path))
        verify_same_uid(sock)
        conn = JsonlConnection(sock, max_frame_bytes=AGENT_MAX_FRAME_BYTES)
        req_id = f"cli-{time.monotonic_ns()}"
        request_payload = payload or {}
        if on_phase is not None:
            request_payload = {**request_payload, "stream_phases": True}
        conn.send_frame({"id": req_id, "op": op, "payload": request_payload})
        deadline = time.monotonic() + timeout
        try:
            while True:
                if cancelled is not None and cancelled.is_set():
                    raise InterruptedError("conversation cancelled")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("agent request timed out")
                if (
                    cancelled is not None
                    and not select.select([sock], [], [], min(0.1, remaining))[0]
                ):
                    continue
                with conn.recv_frame(deadline=deadline) as frame:
                    value = frame.value
                if not isinstance(value, dict) or "ok" in value:
                    break
                phase = value.get("phase")
                if (
                    on_text is not None
                    and value.get("id") == req_id
                    and isinstance(value.get("text"), str)
                ):
                    on_text(value["text"])
                    continue
                if (
                    on_phase is None
                    or value.get("id") != req_id
                    or not isinstance(phase, str)
                    or phase not in _ACTION_PHASES
                ):
                    break
                on_phase(phase)
                if time.monotonic() >= deadline:
                    raise TimeoutError("agent request timed out")
        finally:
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


def _apply_process_hardening() -> None:
    """Disable core dumps in-process (covers piped kernel.core_pattern handlers)."""
    import ctypes
    import resource

    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(4, 0, 0, 0, 0) != 0:  # PR_SET_DUMPABLE
        raise RuntimeError("PR_SET_DUMPABLE(0) failed")
    if libc.prctl(3, 0, 0, 0, 0) != 0:  # PR_GET_DUMPABLE
        raise RuntimeError("PR_GET_DUMPABLE did not return 0")


class AgentService:
    """Single-user Unix-socket service driving structured-first `AgentSession`."""

    def __init__(
        self,
        *,
        agent_socket: Path | None = None,
        daemon_socket: Path | None = None,
        control_socket: Path | None = None,
        stop_socket: Path | None = None,
        model_socket: Path | None = None,
        daemon_factory: Callable[[], tuple[DaemonPeer, str]] | None = None,
        router: Router | None = None,
        audit: AgentAudit | None = None,
        ready_file: Path | None = None,
        proactive_config: Path | None = None,
        request_timeout: float = DEFAULT_REQUEST_TIMEOUT_S,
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
        self._model_socket = model_socket
        self._desktop_model_id: str | None = None
        state_dir = getattr(self._audit, "path", self._agent_socket).parent
        self._desktop_preferences_path = state_dir / "desktop.json"
        self._desktop_preferences: dict[str, Any] = {}
        self._desktop_watch_slots = threading.BoundedSemaphore(2)
        self._desktop_settings_lock = threading.Lock()
        self._memory = MemoryStore(state_dir / "memory" / "memory.sqlite3")
        self._ready_file = ready_file
        self._request_timeout = request_timeout

        self._do_lock = threading.Lock()
        self._model_lock = threading.Lock()
        self._model_admission = ModelAdmission()
        self._perception = Perception(
            self._sample_desktop,
            lambda foreground: self._make_vlm_client(foreground=foreground),
            model_busy=self._model_admission.busy,
        )
        self._perception_ax_at = 0.0
        self._model_phase = threading.local()
        self._active_model_cancels: set[tuple[asyncio.AbstractEventLoop, asyncio.Event]] = set()
        self._control_lock = threading.Lock()
        self._client_slots = threading.BoundedSemaphore(MAX_CONCURRENT_CLIENTS)
        self._control_slots = threading.BoundedSemaphore(MAX_CONTROL_CLIENTS)
        self._control_epoch = 0
        self._pending_stops = 0
        self._stop_acknowledged = True
        self._clients: set[socket.socket] = set()
        self._stopped_flag = threading.Event()
        self._shutdown_event = threading.Event()
        self._proactive = Proactive(
            proactive_config if proactive_config is not None else default_profile_path(),
            state_dir / "proactive-feedback.json",
            paused=lambda: self._stopped_flag.is_set() or self._shutdown_event.is_set(),
            busy=self._do_lock.locked,
        )
        self._started = False
        self._daemon_health: dict[str, Any] | None = None
        self._last_service_shutdown: dict[str, Any] | None = None

        self._daemon: DaemonPeer | None = None
        self._session: AgentSession | None = None
        self._session_id: str | None = None
        self._listener: socket.socket | None = None
        self._accept_thread: threading.Thread | None = None
        self._control_listener: socket.socket | None = None
        self._control_thread: threading.Thread | None = None
        self._idle_worker: threading.Thread | None = None
        self._workers: list[threading.Thread] = []
        self._supervisor = AgentSupervisor(
            heartbeat_interval_s=HEARTBEAT_INTERVAL_S,
            on_emergency_stop=self._on_supervisor_emergency_stop,
            on_active_cancel=self._fence_active_task,
            idle_heartbeat=self._supervised_idle_heartbeat,
            can_run_heartbeat=self._can_run_idle_heartbeat,
        )
        try:
            preferences = read_local_json(self._desktop_preferences_path, 4096)
        except OSError, ValueError:
            preferences = {}
        if isinstance(preferences, dict):
            limit = preferences.get("background_queue_limit")
            if type(limit) is int and 1 <= limit <= 16:
                self._supervisor.set_background_queue_limit(limit)
                self._desktop_preferences["background_queue_limit"] = limit
            model_id = preferences.get("model_id")
            if isinstance(model_id, str):
                try:
                    load_model_manifest(resolve_models_lock(), model_id)
                except ModelError, OSError, ValueError:
                    pass
                else:
                    self._desktop_model_id = model_id
                    self._desktop_preferences["model_id"] = model_id

    @property
    def supervisor(self) -> AgentSupervisor:
        """Return the owning ``AgentSupervisor`` instance."""

        return self._supervisor

    @property
    def agent_socket(self) -> Path:
        return self._agent_socket

    def _connect_daemon(self) -> tuple[DaemonPeer, str]:
        if self._daemon_factory is not None:
            return self._daemon_factory()
        peer = SocketDaemonPeer(
            self._daemon_socket,
            timeout=self._request_timeout,
            task_fencing=self._started,
            capture_on_demand=self._started,
            control_socket=self._control_socket,
        )
        session_id = peer.connect_and_start()
        return peer, session_id

    def _close_daemon_locked(self, *, end_session: bool) -> None:
        with self._control_lock:
            daemon = self._daemon
            self._daemon = None
            self._session = None
            self._session_id = None
        if isinstance(daemon, SocketDaemonPeer):
            daemon.close(end_session=end_session)

    @staticmethod
    def _classify_daemon_error(exc: Exception) -> str:
        msg = str(exc).casefold()
        for code in (
            "session_exists",
            "rebind_required",
            "authorization_required",
            "session_paused",
            "in_doubt",
        ):
            if code in msg:
                return code
        return "daemon_unavailable"

    def _daemon_control_status(self) -> dict[str, Any]:
        path = self._control_socket
        if path is None or not path.is_socket():
            return {}
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                sock.settimeout(0.15)
                sock.connect(str(path))
                verify_same_uid(sock)
                sock.sendall(b"status\n")
                data = sock.recv(8192)
            parsed = json.loads(data.decode("utf-8", errors="replace").splitlines()[0])
            return parsed if isinstance(parsed, dict) and parsed.get("ok") is True else {}
        except Exception:
            return {}

    def _make_vlm_client(self, *, foreground: bool = True) -> VLMClient:
        socket_path = (
            self._model_socket if self._model_socket is not None else default_socket_path()
        )
        lock_path = resolve_models_lock()
        model_id = self._model_id(lock_path)
        manifest = load_model_manifest(lock_path, model_id)
        return VLMClient(
            socket_path,
            model=model_display_name(manifest.model_id),
            prompt_convention=manifest.prompt_convention,
            image_max_tokens=manifest.image_max_tokens,
            adaptive_image_tokens=os.environ.get("SKYNET_ADAPTIVE_IMAGE_TOKENS") == "1",
            reuse_frame=os.environ.get("SKYNET_REUSE_FRAME") == "1",
            max_output_tokens=manifest.max_output_tokens,
            admission=self._model_admission,
            foreground=foreground,
            on_phase=getattr(self._model_phase, "callback", None),
        )

    def _model_id(self, lock_path: Path) -> str:
        return self._desktop_model_id or (
            os.environ.get("SKYNET_MODEL_ID", "").strip() or default_model_id(lock_path)
        )

    def _read_fixture_state(self) -> Any | None:
        raw = os.environ.get("SKYNET_FIXTURE_STATE_DIR", "").strip()
        if not raw:
            return None
        path = Path(raw) / "state.json"
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except OSError, ValueError:
            return None

    def _sample_desktop(
        self, seq: int | None, accept: Callable[[dict[str, Any]], bool], previous: Sample | None
    ) -> tuple[dict[str, Any], dict[str, Any] | None, float, float, Pixels | None] | None:
        if not self._do_lock.acquire(blocking=False):
            return None
        try:
            if (
                self._stopped_flag.is_set()
                or self._shutdown_event.is_set()
                or self._audit.is_blocked
            ):
                return None
            self._wait_idle_heartbeat()
            self._ensure_session_locked()
            daemon = self._daemon
            if not isinstance(daemon, SocketDaemonPeer):
                return None
            started = time.monotonic()
            while True:
                sent_at = time.monotonic()
                try:
                    frame = daemon.get_frame(fresh_after_seq=seq, accept=accept)
                    break
                except RuntimeError as exc:
                    if not str(exc).startswith("no_fresh_frame:"):
                        raise
                    if time.monotonic() - started > 0.25:
                        return None
                    time.sleep(0.015)
            now = time.monotonic()
            if not frame["image"]:
                return frame, None, now, (now - started) * 1000, None
            capture = frame["capture"]
            pixels = prepare_pixels(frame, previous)
            focus = capture.get("active_window") or {}
            context = None
            elapsed = now - self._perception_ax_at
            if (
                previous is None
                or previous.generation != capture["generation"]
                or previous.focus != (focus.get("address"), focus.get("class"), focus.get("title"))
                or elapsed >= 0.5
                or (pixels.signature.exact != previous.pixels.exact and elapsed >= 0.15)
            ):
                context = daemon.get_context(perception=True)
                self._perception_ax_at = time.monotonic()
            return (
                frame,
                context,
                sent_at - capture["age_ms"] / 1000,
                (now - started) * 1000,
                pixels,
            )
        finally:
            self._do_lock.release()

    def _handle_perception(self, req_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        mode = payload.get("mode", "status")
        if mode not in ("enable", "resume", "pause", "disable", "status"):
            return self._model_error(req_id, "invalid_request", "unknown perception mode")
        if mode == "enable":
            try:
                settings = Settings.from_payload(payload)
            except ValueError as exc:
                return self._model_error(req_id, "invalid_request", str(exc))
            with self._control_lock:
                if self._stopped_flag.is_set() or self._shutdown_event.is_set():
                    return self._model_error(req_id, "runtime_unavailable", "session is paused")
                self._perception.control("enabled", settings)
        elif mode == "resume":
            with self._control_lock:
                if self._stopped_flag.is_set() or not self._perception.resume():
                    return self._model_error(
                        req_id, "runtime_unavailable", "perception is not resumable"
                    )
        elif mode == "pause":
            self._perception.suspend()
        elif mode == "disable":
            self._perception.control("disabled")
        return self._perception_reply(req_id)

    def _perception_reply(self, req_id: str, *, visible: bool = False) -> dict[str, Any]:
        result = self._perception.snapshot(query=visible)
        result["active_task_id"] = self._supervisor.status_snapshot()["active_task_id"]
        return {"id": req_id, "ok": True, "result": result}

    def _ensure_session_locked(self) -> AgentSession:
        with self._control_lock:
            if self._session is not None and self._daemon is not None:
                return self._session
        daemon, session_id = self._connect_daemon()
        if self._stopped_flag.is_set() or self._shutdown_event.is_set():
            if isinstance(daemon, SocketDaemonPeer):
                daemon.close(end_session=False)
            raise RuntimeError("session is paused or stopped")
        with self._control_lock:
            session = AgentSession(
                daemon=daemon,
                router=self._router,
                audit=self._audit,
                session_id=session_id,
                model_factory=self._make_vlm_client,
                visual_observer=DaemonObserver(daemon, on_frame=self._perception.ingest_foreground)
                if isinstance(daemon, SocketDaemonPeer)
                else None,
                fixture_state_provider=self._read_fixture_state,
                contextual_memory=self._memory,
            )
            if self._stopped_flag.is_set() or self._shutdown_event.is_set():
                session.request_stop("cli")
            self._daemon = daemon
            self._session = session
            self._session_id = session_id
            return session

    def start(self) -> Path:
        """Bind `agent.sock`, emit readiness markers, and start accepting clients."""

        if self._listener is not None:
            return self._agent_socket
        with self._control_lock:
            if any(worker.is_alive() for worker in self._workers):
                raise RuntimeError("previous agent clients have not quiesced")
        if self._model_admission.snapshot()["worker_alive"]:
            raise RuntimeError("previous model worker has not quiesced")
        _apply_process_hardening()
        self._shutdown_event.clear()
        if not self._stopped_flag.is_set():
            self._model_admission.resume()
        self._started = True
        self._supervisor.start()
        if self._stopped_flag.is_set():
            self._supervisor.close_admission()
        try:
            listener = _bind_agent_socket(self._agent_socket)
        except Exception:
            self._supervisor.shutdown()
            raise
        try:
            control_listener = _bind_agent_socket(_agent_control_path(self._agent_socket))
        except Exception:
            listener.close()
            self._agent_socket.unlink(missing_ok=True)
            self._supervisor.shutdown()
            raise
        self._listener = listener
        self._control_listener = control_listener
        self._accept_thread = threading.Thread(
            target=self._accept_loop, args=(listener, False), daemon=True
        )
        self._control_thread = threading.Thread(
            target=self._accept_loop, args=(control_listener, True), daemon=True
        )
        try:
            self._proactive.start()
        except ValueError as exc:
            PROACTIVE_LOG.warning("%s", exc)
        self._accept_thread.start()
        self._control_thread.start()
        if self._ready_file is not None:
            _write_ready_file(self._ready_file, self._agent_socket)
        _notify_systemd("READY=1\nSTATUS=Listening on constrained agent socket\n")
        return self._agent_socket

    def serve_forever(self, stop_event: threading.Event | None = None) -> None:
        """Start serving and block until `stop_serving()` or `stop_event` triggers."""

        self.start()
        try:
            if stop_event is None:
                self._shutdown_event.wait()
            else:
                while not self._shutdown_event.is_set() and not stop_event.wait(timeout=0.25):
                    pass
        finally:
            self.stop_serving()

    def stop_serving(self) -> None:
        """Close the listener socket, remove `agent.sock`, and release daemon resources."""

        self._shutdown_event.set()
        self._proactive.close()
        self._perception.close()
        self._model_admission.pause()
        _notify_systemd("STOPPING=1\n")
        self._cancel_active_models()
        shutdown = self._supervisor.shutdown()
        if not shutdown["clean"]:
            with self._control_lock:
                daemon = self._daemon
            if isinstance(daemon, SocketDaemonPeer):
                daemon.abort_transport()
        owned_paths = [
            path
            for listener, path in (
                (self._listener, self._agent_socket),
                (self._control_listener, _agent_control_path(self._agent_socket)),
            )
            if listener is not None
        ]
        for listener in (self._listener, self._control_listener):
            if listener is not None:
                listener.close()
        for thread in (self._accept_thread, self._control_thread):
            if thread is not None:
                thread.join(timeout=2.0)
        self._listener = self._control_listener = None
        self._accept_thread = self._control_thread = None
        self._wait_idle_heartbeat()
        with self._control_lock:
            workers = [worker for worker in self._workers if worker.is_alive()]
        deadline = time.monotonic() + 1.0
        for worker in workers:
            worker.join(timeout=max(0.0, deadline - time.monotonic()))
        with self._control_lock:
            clients = list(self._clients)
        for client in clients:
            try:
                client.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        for worker in workers:
            worker.join(timeout=max(0.0, deadline + 1.0 - time.monotonic()))
        model_clean = self._model_admission.wait(5.0)
        backend_unconfirmed = self._model_admission.snapshot()["backend_termination_unconfirmed"]
        self._last_service_shutdown = {
            "clean": (
                shutdown["clean"]
                and model_clean
                and not backend_unconfirmed
                and not any(w.is_alive() for w in workers)
            ),
            "unresolved_clients": sum(w.is_alive() for w in workers),
            "model_worker_quiesced": model_clean,
            "backend_termination_unconfirmed": backend_unconfirmed,
        }
        if shutdown["clean"]:
            self._close_daemon_locked(end_session=not self._stopped_flag.is_set())
        try:
            for path in owned_paths:
                if not path.is_symlink():
                    path.unlink(missing_ok=True)
        except OSError:
            pass

    def _on_supervisor_emergency_stop(self, source: str) -> None:
        with self._control_lock:
            self._stopped_flag.set()
            self._perception.suspend()
            session = self._session
            if session is not None:
                session.preempt()
        self._model_admission.pause()
        self._cancel_active_models()
        # Internal failures have no CLI stop handler to signal the daemon.
        if source in {
            "supervisor_failed",
            "event_dispatcher_failed",
            "critical_subscriber_failure",
            "heartbeat_failed",
            "task_fence_failed",
            "execution_worker_failed",
        }:
            with self._control_lock:
                daemon = self._daemon
            if isinstance(daemon, SocketDaemonPeer):
                daemon.abort_transport()
            signal_daemon_stop(
                control_socket=self._control_socket, stop_socket=self._stop_socket, source=source
            )

    def _fence_active_task(self, generation: int, timeout: float) -> bool | None:
        with self._control_lock:
            daemon = self._daemon
        if not isinstance(daemon, SocketDaemonPeer):
            # No real daemon authority has been acquired by this task, or this
            # is a controlled fake backend. Do not claim a Rust fence for either.
            return None
        try:
            if daemon.fence_task(generation, timeout=timeout):
                return True
            raise RuntimeError("daemon did not confirm task fence")
        except Exception:
            daemon.abort_transport()
            self._stopped_flag.set()
            return False

    def _can_run_idle_heartbeat(self) -> bool:
        with self._control_lock:
            daemon, session = self._daemon, self._session
            return (
                isinstance(daemon, SocketDaemonPeer)
                and session is not None
                and not self._stopped_flag.is_set()
                and not self._shutdown_event.is_set()
                and not self._audit.is_blocked
            )

    def _supervised_idle_heartbeat(self) -> None:
        with self._control_lock:
            daemon, session = self._daemon, self._session
        if not isinstance(daemon, SocketDaemonPeer) or session is None:
            return
        try:
            # Only idle owner traffic renews the watchdog. Active work has its
            # existing owner heartbeats; independent status cannot renew leases.
            if self._do_lock.acquire(blocking=False):
                try:
                    if session.state == "idle":
                        daemon.heartbeat(idle=True)
                finally:
                    self._do_lock.release()
            if not daemon.supports_task_fencing:
                return
            health = daemon.session_health()
            with self._control_lock:
                self._daemon_health = health
            if (
                health.get("active") is not True
                or health.get("paused") is not None
                or health.get("watchdog_expired") is True
            ):
                raise RuntimeError("daemon session unhealthy")
        except Exception:
            with self._control_lock:
                self._daemon_health = {"active": False, "connectivity": "failed"}
            # Health failure and an explicit stop share the same epoch and
            # acknowledgement transaction, including owner transport abort.
            self._handle_stop(
                "heartbeat", {"source": "daemon_health_unavailable"}, abort_peer=daemon
            )

    def _schedule_idle_heartbeat(self) -> None:
        with self._control_lock:
            daemon, session = self._daemon, self._session
            if (
                not isinstance(daemon, SocketDaemonPeer)
                or session is None
                or session.state != "idle"
                or self._do_lock.locked()
                or self._stopped_flag.is_set()
                or self._shutdown_event.is_set()
                or self._audit.is_blocked
                or (self._idle_worker is not None and self._idle_worker.is_alive())
            ):
                return
            self._idle_worker = threading.Thread(
                target=self._idle_heartbeat, args=(daemon,), daemon=True
            )
            self._idle_worker.start()

    def _idle_heartbeat(self, daemon: SocketDaemonPeer) -> None:
        if self._stopped_flag.is_set() or self._shutdown_event.is_set():
            return
        try:
            daemon.heartbeat(idle=True)
        except Exception:
            self._handle_stop("heartbeat", {"source": "heartbeat"}, abort_peer=daemon)

    def _wait_idle_heartbeat(self) -> None:
        # _do_lock or shutdown prevents a new beat. Never join under _control_lock.
        with self._control_lock:
            worker = self._idle_worker
        if worker is not None:
            worker.join()

    def _accept_loop(self, listener: socket.socket, control_only: bool) -> None:
        slots = self._control_slots if control_only else self._client_slots
        next_beat = time.monotonic()
        while listener is not None and not self._shutdown_event.is_set():
            # Supervisor owns the idle heartbeat when running; keep fallback for direct loop use.
            if not self._started and time.monotonic() >= next_beat:
                self._schedule_idle_heartbeat()
                next_beat = time.monotonic() + HEARTBEAT_INTERVAL_S
            try:
                client, _ = listener.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            if not slots.acquire(blocking=False):
                with client:
                    client.settimeout(0.05)
                    self._send_error(
                        client,
                        "cli",
                        "service_busy",
                        "too many concurrent agent client connections",
                    )
                continue
            worker = threading.Thread(
                target=self._handle_client, args=(client, slots, control_only), daemon=True
            )
            with self._control_lock:
                self._workers = [w for w in self._workers if w.is_alive()]
                self._workers.append(worker)
                self._clients.add(client)
                try:
                    worker.start()
                except RuntimeError:
                    self._workers.remove(worker)
                    self._clients.discard(client)
                    client.close()
                    slots.release()

    def _handle_client(
        self, client: socket.socket, slots: threading.BoundedSemaphore, control_only: bool
    ) -> None:
        try:
            self._serve_client_socket(client, control_only=control_only)
        finally:
            with self._control_lock:
                self._clients.discard(client)
            slots.release()

    def _serve_client_socket(self, client: socket.socket, *, control_only: bool = False) -> None:
        with client:
            client.settimeout(self._request_timeout)
            try:
                verify_same_uid(client)
            except Exception as exc:
                self._send_error(client, "cli", "unauthorized", str(exc))
                return
            conn = JsonlConnection(
                client,
                max_frame_bytes=CONTROL_MAX_FRAME_BYTES if control_only else AGENT_MAX_FRAME_BYTES,
            )
            try:
                try:
                    with conn.recv_frame(
                        deadline=time.monotonic()
                        + min(REQUEST_READ_TIMEOUT_S, self._request_timeout)
                    ) as frame:
                        request = frame.value
                    client.settimeout(self._request_timeout)
                except Exception as exc:
                    self._send_error(client, "cli", "invalid_request", str(exc))
                    return

                if not isinstance(request, dict) or not isinstance(request.get("op"), str):
                    self._send_error(client, "cli", "invalid_request", "missing string op")
                    return
                req_id = str(request.get("id") or "cli")
                if len(req_id) > 128:
                    self._send_error(client, "cli", "invalid_request", "request id is too long")
                    return
                op = request["op"]
                if control_only and op not in _CONTROL_CLASSES:
                    self._send_error(client, req_id, "unsupported_op", "control requests only")
                    return
                if self._shutdown_event.is_set():
                    self._send_error(client, req_id, "runtime_unavailable", "service shutting down")
                    return
                payload = request.get("payload")
                if payload is None:
                    payload = {}
                if not isinstance(payload, dict):
                    self._send_error(client, req_id, "invalid_request", "payload must be an object")
                    return

                if op == "agent.converse":
                    self._serve_conversation(client, conn, req_id, payload)
                    return
                if op == "agent.send":
                    self._serve_send(client, conn, req_id, payload)
                    return
                if op == "agent.prepare_plan":
                    self._serve_prepare_plan(client, conn, req_id, payload)
                    return
                if op == "agent.desktop_watch":
                    self._serve_desktop_watch(client, conn, req_id, payload)
                    return

                writable = True
                streaming = True
                last_phase = None

                def send_phase(phase: str) -> None:
                    nonlocal writable, streaming, last_phase
                    if not streaming or phase not in _ACTION_PHASES or phase == last_phase:
                        return
                    last_phase = phase
                    client.settimeout(min(0.05, self._request_timeout))
                    try:
                        conn.send_frame({"id": req_id, "phase": phase})
                    except OSError as exc:
                        streaming = False
                        writable = not isinstance(exc, (BrokenPipeError, ConnectionResetError))
                    finally:
                        client.settimeout(self._request_timeout)

                on_phase = (
                    _PhaseStream(send_phase)
                    if op in {"agent.do", "agent.continue"} and payload.get("stream_phases") is True
                    else None
                )
                response = self.dispatch(req_id, op, payload, on_phase=on_phase)
                if on_phase is not None:
                    on_phase.drain()
                if writable:
                    try:
                        conn.send_frame(response)
                    except OSError:
                        pass
            finally:
                conn.close_pending()

    def _serve_desktop_watch(
        self, client: socket.socket, conn: JsonlConnection, req_id: str, payload: dict[str, Any]
    ) -> None:
        if payload or not self._desktop_watch_slots.acquire(blocking=False):
            self._send_error(client, req_id, "desktop_watch_unavailable", "Watch unavailable")
            return
        dirty = threading.Event()
        client.settimeout(0.2)
        try:
            with self._supervisor.bus.subscribe(
                lambda _event: dirty.set(),
                event_types=frozenset(
                    event for event in EventType if event.value.startswith(("task.", "system."))
                ),
            ):
                revision = 0
                previous = None
                while not self._shutdown_event.is_set():
                    if select.select([client], [], [], 0)[0]:
                        return
                    dirty.clear()
                    snapshot = self._desktop_snapshot()
                    if snapshot == previous:
                        conn.send_frame({"id": req_id, "heartbeat": revision})
                    else:
                        revision += 1
                        conn.send_frame({"id": req_id, "revision": revision, "snapshot": snapshot})
                        previous = snapshot
                    # Coalesce bursts and recover dropped notifications from the registry.
                    dirty.wait(1.0)
                    if self._shutdown_event.wait(0.1):
                        return
        except OSError:
            pass
        except RuntimeError as exc:
            self._send_error(client, req_id, "desktop_watch_unavailable", str(exc))
        finally:
            self._desktop_watch_slots.release()

    def _desktop_snapshot(self) -> dict[str, Any]:
        runtime = self._supervisor.desktop_health()
        daemon_status = self._daemon_control_status()
        return {
            **runtime,
            "tasks": self._supervisor.registry.desktop_snapshot(),
            "stopped": self._stopped_flag.is_set() or runtime["stopped"],
            "in_doubt": self._audit.is_blocked,
            "in_doubt_count": int(daemon_status.get("in_doubt_count") or 0),
            "active_session_id": daemon_status.get("active_session_id"),
            "bound": bool(daemon_status.get("bound", False)),
            "daemon_paused": daemon_status.get("paused"),
            "observation": self._perception.mode,
            "daemon_available": self._daemon_socket.is_socket()
            and (self._daemon_health or {}).get("connectivity") != "failed",
            "model_socket_present": (self._model_socket or default_socket_path()).is_socket(),
            "model": self._model_admission.snapshot(),
        }

    def _save_desktop_preference(self, key: str, value: int | str) -> None:
        preferences = {**self._desktop_preferences, key: value}
        write_local_json(self._desktop_preferences_path, preferences)
        self._desktop_preferences = preferences

    def _desktop_settings(self, req_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        with self._desktop_settings_lock:
            try:
                lock_path = resolve_models_lock()
                match payload:
                    case {"memory": enabled, "retention_days": days} if len(payload) == 2:
                        if type(enabled) is not bool or type(days) is not int:
                            raise ValueError("invalid memory preferences")
                        self._memory.configure(enabled=enabled, retention_days=days)
                    case {"background_queue_limit": limit} if len(payload) == 1:
                        if type(limit) is not int or not 1 <= limit <= 16:
                            raise ValueError("background queue limit must be 1–16")
                        self._save_desktop_preference("background_queue_limit", limit)
                        self._supervisor.set_background_queue_limit(limit)
                    case {"model_id": str(model_id)} if len(payload) == 1:
                        load_model_manifest(lock_path, model_id)
                        self._save_desktop_preference("model_id", model_id)
                        self._desktop_model_id = model_id
                    case {"enabled": bool(), "desktop": bool()} if len(payload) == 2:
                        self._proactive.request({"operation": "desktop_settings", **payload})
                    case _ if payload:
                        raise ValueError("invalid desktop preferences")
                profile = self._proactive.profile
                lane = self._supervisor.desktop_health()["lanes"]["background_read_only"]
                return {
                    "id": req_id,
                    "ok": True,
                    "result": {
                        "memory": self._memory.settings(),
                        "background_queue_limit": lane["queue_limit"],
                        "model_id": self._model_id(lock_path),
                        "proactive": profile.enabled,
                        "notifications": profile.desktop,
                        "operation": "local",
                    },
                }
            except (ValueError, OSError, ModelError, sqlite3.Error) as exc:
                return self._model_error(req_id, "settings_unavailable", str(exc))

    def _serve_send(
        self, client: socket.socket, conn: JsonlConnection, req_id: str, payload: dict[str, Any]
    ) -> None:
        raw_text = payload.get("text")
        if not isinstance(raw_text, str) or not raw_text.strip():
            self._send_error(client, req_id, "invalid_request", "text must be a non-empty string")
            return
        decision = self._router.classify_input(raw_text)
        notice = None
        followup, task_id = decision.followup or (None, None)
        if decision.reason == "ambiguous_target":
            notice = "Please name the window, file, or other target."
        elif decision.reason == "default_chat":
            try:
                text = validate_transcript_text(decision.text)
                prior = conversation_history(payload.get("conversation", []))
            except ValueError as exc:
                self._send_error(client, req_id, "invalid_request", str(exc))
                return

            async def classify() -> SemanticIntent:
                async with self._model_cancellation(client) as cancel, asyncio.timeout(5):
                    return await self._make_vlm_client().classify_intent(
                        text, [turn["user"] for turn in prior], cancel
                    )

            try:
                intent = asyncio.run(classify())
            except ModelCancelledError as exc:
                self._send_error(client, req_id, exc.code, str(exc))
                return
            except (RuntimeError, OSError) as exc:
                # Classification failure can only fall back to text chat.
                LOG.warning("semantic_intent_fallback reason=%s", type(exc).__name__)
                intent = SemanticIntent.CONVERSATION
            match intent:
                case SemanticIntent.SCREEN_QUESTION:
                    decision = replace(decision, route="perception_qa", reason="semantic_intent")
                case SemanticIntent.DESKTOP_ACTION | SemanticIntent.COMPOUND_TASK:
                    notice = "Use /do in the desktop panel or skynet do to start that task."
                case SemanticIntent.REVISION:
                    followup = TaskFollowup.REVISION
                case SemanticIntent.CONTROL:
                    followup = TaskFollowup.CONTROL
                case SemanticIntent.CLARIFICATION:
                    notice = "What would you like me to explain or do? Please name the target."

        if followup is not None:
            try:
                text = validate_transcript_text(decision.text)
                references = set(
                    re.findall(rf"\btask ({TASK_ID_PREFIX_PATTERN})\b", text.casefold())
                )
                if len(references) > 1:
                    raise ValueError("Specify one task ID.")
                if task_id is None and references:
                    task_id = references.pop()
                plan = self._supervisor.inspect_plan(
                    task_id, repeat=followup is TaskFollowup.REPEAT
                )
            except ValueError as exc:
                notice = str(exc)
            else:
                if plan is None:
                    notice = "Specify a planned desktop task."
                elif followup in {TaskFollowup.REVISION, TaskFollowup.CONTROL} and plan[
                    "state"
                ] not in {"queued", "running", "paused"}:
                    notice = "That task is no longer active. Specify an active task."
                else:
                    task_id = plan["task_id"]
                    reference = (
                        f"Task {task_id[:8]}, revision {plan['plan_revision']} ({plan['state']}). "
                        f"Objective — {plan['objective'][:160]}."
                    )
                    guidance = {
                        TaskFollowup.STATUS: f"{len(plan['remaining_steps'])} remaining steps.",
                        TaskFollowup.REVISION: "Use Revise to enter replacement instructions.",
                        TaskFollowup.CONTROL: "Use this task's pause, resume or cancel controls.",
                        TaskFollowup.REPEAT: "Review the objective before submitting it again.",
                    }[followup]
                    conn.send_frame(
                        {"id": req_id, "route": "chat", "text": f"{reference} {guidance}"}
                    )
                    conn.send_frame(
                        {
                            "id": req_id,
                            "ok": True,
                            "result": {
                                "route": "chat",
                                "task_reference": {
                                    "task_id": task_id,
                                    "plan_revision": plan["plan_revision"],
                                    "state": plan["state"],
                                    "followup": followup.value,
                                },
                            },
                        }
                    )
                    return
        if payload.get("read_only") is True and decision.route not in {"chat", "perception_qa"}:
            notice = "Use a desktop command to start that task."
        if notice is not None:
            conn.send_frame({"id": req_id, "route": "chat", "text": notice})
            conn.send_frame({"id": req_id, "ok": True, "result": {"route": "chat"}})
            return
        if decision.route == "chat":
            self._serve_conversation(
                client,
                conn,
                req_id,
                {"text": decision.text, "conversation": payload.get("conversation", [])},
                route="chat",
            )
            return
        if decision.route == "perception_qa":
            if self._perception.mode == "disabled":
                conn.send_frame(
                    {
                        "id": req_id,
                        "route": "perception_qa",
                        "text": (
                            "Observation is off. Toggle Observation on to ask about your screen."
                        ),
                    }
                )
                conn.send_frame({"id": req_id, "ok": True, "result": {"route": "perception_qa"}})
                return
            snap = self._perception.snapshot(query=True)
            screen_ctx = None
            if snap.get("sensitive") is not True:
                screen_ctx = json.dumps(
                    {
                        key: snap.get(key)
                        for key in ("active_app", "focused_title", "dialogs", "recent_changes")
                        if snap.get(key) is not None
                    },
                    ensure_ascii=False,
                )
            self._serve_conversation(
                client,
                conn,
                req_id,
                {"text": decision.text, "conversation": payload.get("conversation", [])},
                screen_context=screen_ctx,
                route="perception_qa",
            )
            return
        if decision.route == "background":
            reply = self._handle_background(
                req_id,
                {"operation": decision.background_op or "system_resources", "notify": False},
            )
            if reply.get("ok"):
                reply["result"]["route"] = "background"
            conn.send_frame(reply)
            return
        if payload.get("prepare_action") is True:
            # The panel must release keyboard focus and unmap before capturing a target.
            # Return the normalized instruction without starting a foreground task.
            parsed = self._parse_do_payload(req_id, {"instruction": decision.text})
            if isinstance(parsed, dict):
                conn.send_frame(parsed)
                return
            conn.send_frame(
                {
                    "id": req_id,
                    "ok": True,
                    "result": {
                        "route": decision.route,
                        "prepared_instruction": parsed[0],
                        "needs_unmap": True,
                    },
                }
            )
            return
        # structured or visual_task: preempt active chat stream on single-slot (-np 1) llama-server.
        if decision.route == "visual_task":
            self._cancel_active_models()
        reply = self._handle_submit(
            req_id,
            {
                "instruction": decision.text,
                "wait_for_confirmation": False,
            },
        )
        if reply.get("ok"):
            reply["result"]["route"] = decision.route
            reply["result"]["needs_unmap"] = decision.route == "visual_task"
        conn.send_frame(reply)

    def _serve_prepare_plan(
        self, client: socket.socket, conn: JsonlConnection, req_id: str, payload: dict[str, Any]
    ) -> None:
        objective = payload.get("instruction")
        derive_expect = payload.get("derive_expect", False)
        if (
            set(payload) - {"instruction", "expect", "derive_expect"}
            or type(derive_expect) is not bool
            or (derive_expect and "expect" in payload)
            or not isinstance(objective, str)
            or not objective.strip()
            or len(objective) > MAX_INSTRUCTION_CHARS
        ):
            self._send_error(client, req_id, "invalid_request", "invalid planning objective")
            return
        objective = objective.strip()
        completion_expects: tuple[Expect, ...] = ()
        expect_payload = payload.get("expect")
        if "expect" in payload:
            try:
                completion_expects = expects_from_payload(payload["expect"])
                if not completion_expects or any(
                    isinstance(predicate, FrameStable) for predicate in completion_expects
                ):
                    raise ValueError("objective completion requires deterministic state predicates")
            except ValueError as exc:
                self._send_error(client, req_id, "invalid_request", str(exc))
                return
        apps = self._router.planning_apps()
        model_calls = 0
        try:
            instructions = self._router.decompose(
                objective, max_steps=MAX_INITIAL_STEPS, strict=True
            )
            if instructions is None and match_intent(objective, list(self._router.intents)):
                instructions = [objective]
            if instructions is not None:
                steps, capabilities = self._router.checkpoint_steps(instructions, apps)
                if derive_expect:
                    expect_payload = steps[-1]["expect"]
                    completion_expects = expects_from_payload(expect_payload)
            else:

                async def generate() -> tuple[list[dict[str, Any]], list[str], int, Any]:
                    async with self._model_cancellation(client) as cancel, asyncio.timeout(15):
                        model = self._make_vlm_client()
                        steps, capabilities, calls = await self._router.generate_checkpoint_plan(
                            model, objective, apps, cancel
                        )
                        if not derive_expect:
                            return steps, capabilities, calls, expect_payload
                        completion = await model.generate_task_completion(objective, cancel)
                        if cancel.is_set():
                            raise ModelCancelledError("plan generation cancelled")
                        if not completion:
                            raise ValueError("objective has no supported final state predicate")
                        return steps, capabilities, calls + 1, completion

                steps, capabilities, model_calls, expect_payload = asyncio.run(generate())
                completion_expects = expects_from_payload(expect_payload)
            TaskPlan.create(
                objective,
                "desktop",
                "deterministic checkpoints",
                steps=list(steps),
                completion_expects=completion_expects,
            )
        except ModelError as exc:
            self._send_error(client, req_id, exc.code, str(exc))
            return
        except TimeoutError:
            self._send_error(client, req_id, "model_timeout", "plan generation timed out")
            return
        except ValueError as exc:
            self._send_error(client, req_id, "unsupported_plan", str(exc))
            return
        conn.send_frame(
            {
                "id": req_id,
                "ok": True,
                "result": {
                    "submission": {
                        "instruction": objective,
                        "steps": steps,
                        "max_steps": MAX_INITIAL_STEPS,
                        "max_seconds": DEFAULT_MAX_SECONDS,
                        "wait_for_confirmation": True,
                        **({"expect": expect_payload} if completion_expects else {}),
                    },
                    "required_capabilities": capabilities,
                    "model_calls": model_calls,
                    "requires_review": True,
                },
            }
        )

    @asynccontextmanager
    async def _model_cancellation(self, client: socket.socket) -> AsyncIterator[asyncio.Event]:
        cancel = asyncio.Event()

        async def watch() -> None:
            while not cancel.is_set():
                if select.select([client], [], [], 0)[0] or self._stopped_flag.is_set():
                    cancel.set()
                else:
                    await asyncio.sleep(0.05)

        entry = (asyncio.get_running_loop(), cancel)
        with self._control_lock:
            if self._stopped_flag.is_set() or self._shutdown_event.is_set():
                raise ModelCancelledError("session is stopped")
            with self._model_lock:
                self._active_model_cancels.add(entry)
        watcher = asyncio.create_task(watch())
        try:
            yield cancel
        finally:
            with self._model_lock:
                self._active_model_cancels.discard(entry)
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)

    def _serve_conversation(
        self,
        client: socket.socket,
        conn: JsonlConnection,
        req_id: str,
        payload: dict[str, Any],
        *,
        screen_context: str | None = None,
        route: str = "chat",
    ) -> None:
        async def run() -> None:
            text = validate_transcript_text(payload.get("text"))
            prior = conversation_history(payload.get("conversation", []))
            loop = asyncio.get_running_loop()
            async with self._model_cancellation(client) as cancel:

                def emit(delta: str) -> None:
                    try:
                        conn.send_frame({"id": req_id, "text": delta, "route": route})
                    except OSError:
                        loop.call_soon_threadsafe(cancel.set)

                await self._make_vlm_client().converse(
                    text, emit, cancel, history=prior, screen_context=screen_context
                )

        client.settimeout(min(0.05, self._request_timeout))
        try:
            asyncio.run(run())
            conn.send_frame({"id": req_id, "ok": True, "result": {"route": route}})
        except ModelError as exc:
            self._send_error(client, req_id, exc.code, str(exc))
        except TimeoutError:
            self._send_error(client, req_id, "conversation_timeout", "Local model took too long")
        except (ValueError, OSError, RuntimeError) as exc:
            self._send_error(client, req_id, "conversation_unavailable", str(exc))

    @staticmethod
    def _send_error(sock: socket.socket, req_id: str, code: str, message: str) -> None:
        try:
            conn = JsonlConnection(sock)
            conn.send_frame(
                {"id": req_id, "ok": False, "error": {"code": code, "message": message}}
            )
        except OSError:
            pass

    def dispatch(
        self,
        req_id: str,
        op: str,
        payload: dict[str, Any],
        *,
        on_phase: Callable[[str], None] | None = None,
    ) -> dict[str, Any]:
        """Dispatch a single validated client IPC request."""

        if self._shutdown_event.is_set() and op not in _CONTROL_CLASSES:
            return self._model_error(req_id, "runtime_unavailable", "service shutting down")
        if op == "agent.stop":
            return self._handle_stop(req_id, payload)
        if op == "agent.status":
            return self._handle_status(req_id)
        if op == "agent.desktop_settings":
            return self._desktop_settings(req_id, payload)
        if op == "agent.capabilities":
            if payload:
                return self._model_error(
                    req_id, "invalid_request", "capabilities takes no arguments"
                )
            return {"id": req_id, "ok": True, "result": self._router.capabilities()}
        if op == "agent.perception":
            return self._handle_perception(req_id, payload)
        if op == "agent.proactive":
            try:
                result = self._proactive.request(payload)
            except (OSError, ValueError) as exc:
                reason = (
                    str(exc) if isinstance(exc, ValueError) else "local proactive file unavailable"
                )
                return self._model_error(req_id, "proactive_unavailable", reason)
            return {"id": req_id, "ok": True, "result": result}
        if op == "agent.visible":
            return self._perception_reply(req_id, visible=True)
        if op == "agent.runtime_status":
            return {
                "id": req_id,
                "ok": True,
                "result": {
                    **self._supervisor.status_snapshot(),
                    "model_admission": self._model_admission.snapshot(),
                },
            }
        if op == "agent.submit":
            return self._handle_submit(req_id, payload)
        if op == "agent.background":
            return self._handle_background(req_id, payload)
        if op == "agent.modify":
            return self._handle_modify(req_id, payload)
        if op in {"agent.pause_task", "agent.resume_task"}:
            task_id = payload.get("task_id")
            if not isinstance(task_id, str) or not task_id.strip() or set(payload) != {"task_id"}:
                return self._model_error(
                    req_id, "invalid_request", "task_id must be a non-empty str"
                )
            try:
                result = self._supervisor.set_task_paused(task_id, paused=op == "agent.pause_task")
            except ValueError as exc:
                return self._model_error(req_id, "task_unavailable", str(exc))
            return {"id": req_id, "ok": True, "result": result}
        if op == "agent.plan":
            task_id = payload.get("task_id")
            if set(payload) - {"task_id"} or (
                task_id is not None and (not isinstance(task_id, str) or not task_id)
            ):
                return self._model_error(req_id, "invalid_request", "invalid task ID")
            try:
                plan = self._supervisor.inspect_plan(task_id)
            except ValueError as exc:
                return self._model_error(req_id, "task_unavailable", str(exc))
            if plan is None:
                return self._model_error(req_id, "task_not_found", "unknown planned task")
            return {"id": req_id, "ok": True, "result": plan}
        if op == "agent.cancel":
            return self._handle_cancel(req_id, payload)
        if op == "agent.task_status":
            return self._handle_task_status(req_id, payload)
        if op == "agent.tasks":
            return self._handle_tasks(req_id, payload)
        if op == "agent.resume":
            return self._handle_resume(req_id)
        if op == "agent.continue":
            return self._handle_continue(req_id, payload, on_phase=on_phase)
        if op == "agent.do":
            return self._handle_do(req_id, payload, on_phase=on_phase)
        if op == "agent.propose":
            return self._handle_propose(req_id, payload)
        return {
            "id": req_id,
            "ok": False,
            "error": {"code": "unsupported_op", "message": f"unsupported agent op {op!r}"},
        }

    def _handle_stop(
        self, req_id: str, payload: dict[str, Any], *, abort_peer: SocketDaemonPeer | None = None
    ) -> dict[str, Any]:
        raw_source = payload.get("source", "cli")
        source = (
            raw_source.strip()[:128]
            if isinstance(raw_source, str) and raw_source.strip()
            else "cli"
        )
        with self._control_lock:
            self._supervisor.close_admission()
            self._control_epoch += 1
            epoch = self._control_epoch
            self._pending_stops += 1
            self._stop_acknowledged = False
            self._stopped_flag.set()
            self._perception.suspend()
            self._model_admission.pause()
        acknowledged_stop = False
        try:
            try:
                if abort_peer is not None:
                    abort_peer.abort_transport()
                self._supervisor.emergency_stop(source=source)
                with self._control_lock:
                    self._stopped_flag.set()
                    session = self._session
                    if session is not None:
                        session.preempt()
                self._cancel_active_models()
            finally:
                # A failed audit write must never suppress the daemon interrupt.
                started = time.monotonic()
                daemon_stop = signal_daemon_stop(
                    control_socket=self._control_socket,
                    stop_socket=self._stop_socket,
                    source=source,
                )
            stop_ipc_ms = round((time.monotonic() - started) * 1000, 3)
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
            acknowledged = any(daemon_stop.values())
            configured = self._control_socket is not None or self._stop_socket is not None
            ok = acknowledged or not configured
            acknowledged_stop = ok
            return {
                "id": req_id,
                "ok": True,
                "result": {
                    "stopped": ok,
                    "agent_paused": True,
                    "state": state,
                    "daemon_acknowledged": acknowledged,
                    "stop_ipc_ms": stop_ipc_ms,
                    **daemon_stop,
                },
            }

        finally:
            with self._control_lock:
                self._pending_stops -= 1
                if epoch == self._control_epoch or not acknowledged_stop:
                    self._stop_acknowledged = acknowledged_stop

    def _handle_status(self, req_id: str) -> dict[str, Any]:
        with self._control_lock:
            session = self._session
            session_id = self._session_id
            stopped = self._stopped_flag.is_set()
            running = self._listener is not None and not self._shutdown_event.is_set()
            connections = sum(worker.is_alive() for worker in self._workers)
            daemon = self._daemon
        default_state = "paused" if stopped else "idle"
        state = session.state if session is not None else default_state
        blocked = self._audit.is_blocked
        return {
            "id": req_id,
            "ok": True,
            "result": {
                "state": "paused" if blocked and state != "stopped" else state,
                "running": running,
                "healthy": running
                and (not self._started or self._supervisor.is_running)
                and not blocked
                and not stopped
                and state not in {"paused", "stopped"},
                "active_connections": connections,
                "sealed_frames_received": (
                    daemon.sealed_frames_received if isinstance(daemon, SocketDaemonPeer) else 0
                ),
                "journal_dir": str(self._audit.journal_dir),
                "state_dir": str(self._audit.path.parent),
                "in_doubt": blocked,
                "stopped": stopped,
                "session_id": session_id,
                "model_calls": session.model_calls if session is not None else 0,
                "continuation": (
                    session.continuation_status()
                    if session is not None and daemon is not None and not blocked
                    else None
                ),
                "runtime": self._supervisor.status_snapshot(),
                "model_admission": self._model_admission.snapshot(),
                "service_shutdown": self._last_service_shutdown,
                "daemon_health": self._daemon_health,
            },
        }

    def _handle_modify(self, req_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        task_id = payload.get("task_id")
        revision = payload.get("expected_revision")
        operation = payload.get("operation")
        if (
            (task_id is not None and (not isinstance(task_id, str) or not task_id))
            or (revision is not None and (type(revision) is not int or revision < 1))
            or not isinstance(operation, str)
            or set(payload) - {"task_id", "expected_revision", "operation", "value"}
        ):
            return self._model_error(req_id, "invalid_request", "invalid plan modification")
        try:
            result = self._supervisor.modify_plan(
                task_id,
                operation,
                payload.get("value"),
                expected_revision=revision,
            )
        except ValueError as exc:
            return self._model_error(req_id, "invalid_modification", str(exc))
        except RuntimeError as exc:
            return self._model_error(req_id, "runtime_unavailable", str(exc))
        return {"id": req_id, "ok": True, "result": result}

    def _handle_cancel(self, req_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        task_id = payload.get("task_id")
        if not isinstance(task_id, str) or not task_id.strip():
            return self._model_error(req_id, "invalid_request", "task_id must be a non-empty str")
        raw_reason = payload.get("reason", "user_cancel")
        reason = (
            raw_reason.strip()[:128]
            if isinstance(raw_reason, str) and raw_reason.strip()
            else "user_cancel"
        )
        ack = self._supervisor.cancel_task(task_id.strip(), reason=reason)
        if ack is None:
            return self._model_error(req_id, "task_not_found", f"unknown task_id {task_id!r}")
        return {
            "id": req_id,
            "ok": True,
            "result": {
                "task_id": ack.task_id,
                "state": ack.state.value,
                "ack_ms": ack.ack_ms,
                "newly_requested": ack.newly_requested,
                "already_terminal": ack.already_terminal,
                "in_flight_at_cancel": ack.in_flight_at_cancel,
                "action_fence_confirmed": ack.action_fence_confirmed,
            },
        }

    def _handle_task_status(self, req_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        task_id = payload.get("task_id")
        if not isinstance(task_id, str) or not task_id.strip():
            return self._model_error(req_id, "invalid_request", "task_id must be a non-empty str")
        record = self._supervisor.registry.get(task_id.strip(), include_result=True)
        if record is None:
            return self._model_error(req_id, "task_not_found", f"unknown task_id {task_id!r}")
        return {"id": req_id, "ok": True, "result": record}

    def _handle_tasks(self, req_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        limit = payload.get("limit", 50)
        if type(limit) is not int or not 1 <= limit <= 256:
            return self._model_error(req_id, "invalid_request", "limit must be between 1 and 256")
        before = payload.get("before_generation")
        if before is not None and (type(before) is not int or before < 1):
            return self._model_error(req_id, "invalid_request", "invalid before_generation")
        tasks = self._supervisor.registry.list_tasks(limit=limit, before_generation=before)
        page = []
        remaining = CONTROL_MAX_FRAME_BYTES - 4096
        for task in tasks:
            remaining -= len(json.dumps(task, ensure_ascii=True)) + 2
            if remaining < 0:
                break
            page.append(task)
        return {
            "id": req_id,
            "ok": True,
            "result": {
                "tasks": page,
                "next_before_generation": page[-1]["generation"] if page else None,
                "counts": self._supervisor.registry.counts(),
            },
        }

    def _audit_gate(self, req_id: str) -> dict[str, Any] | None:
        # Called under _do_lock, never while a proposal awaits its reply.
        try:
            if not self._audit.replay().blocked:
                return None
        except AuditError, OSError:
            return {
                "id": req_id,
                "ok": False,
                "error": {"code": "audit_error", "message": "cannot verify the audit journal"},
            }
        return {
            "id": req_id,
            "ok": False,
            "error": {
                "code": "in_doubt",
                "message": "unknown outcome requires explicit audit review",
            },
        }

    def _handle_resume(self, req_id: str) -> dict[str, Any]:
        with self._control_lock:
            epoch = self._control_epoch
            if self._pending_stops:
                return self._model_error(
                    req_id, "runtime_unavailable", "stop acknowledgement unresolved"
                )
            if not self._stop_acknowledged:
                return self._model_error(
                    req_id,
                    "runtime_unavailable",
                    "Emergency stop was not acknowledged. Check that skynetd is running, "
                    "then press Emergency stop again before resuming.",
                )
        if not self._do_lock.acquire(blocking=False):
            return self._model_error(
                req_id, "runtime_unavailable", "desktop worker has not quiesced"
            )
        try:
            self._wait_idle_heartbeat()
            if error := self._audit_gate(req_id):
                return error
            with self._control_lock:
                if (
                    epoch != self._control_epoch
                    or self._pending_stops
                    or not self._stop_acknowledged
                    or self._shutdown_event.is_set()
                ):
                    return self._model_error(
                        req_id, "runtime_unavailable", "stop acknowledgement unresolved"
                    )
                if self._session is not None and self._session.state == "stopped":
                    return {
                        "id": req_id,
                        "ok": False,
                        "error": {
                            "code": "session_stopped",
                            "message": "Desktop session ended. Start a new SkyNet session.",
                        },
                    }
                # end-session revokes the socket. A fresh start still needs daemon authorization.
                if isinstance(self._daemon, SocketDaemonPeer) and self._daemon.is_disconnected():
                    self._daemon.close()
                    self._daemon = None
                    self._session = None
                    self._session_id = None
                if self._started:
                    try:
                        self._supervisor.resume_after_stop()
                    except RuntimeError as exc:
                        return self._model_error(req_id, "runtime_unavailable", str(exc))
                self._stopped_flag.clear()
                self._model_admission.resume()
                session = self._session
                if session is not None:
                    session.resume()
                    state = session.state
                else:
                    state = "idle"
            return {"id": req_id, "ok": True, "result": {"resumed": True, "state": state}}
        finally:
            self._do_lock.release()

    @staticmethod
    def _runtime_kwargs(
        method: Callable[..., Any], ctx: TaskExecutionContext | None
    ) -> dict[str, Any]:
        if ctx is None:
            return {}
        try:
            params = inspect.signature(method).parameters
        except TypeError, ValueError:
            return {}
        has_var_kw = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())
        candidates: dict[str, Any] = {
            "cancel_event": ctx.cancel_event,
            "execution_guard": ctx.is_execution_allowed,
            "register_model_cancel": ctx.register_model_cancel,
        }
        return {k: v for k, v in candidates.items() if has_var_kw or k in params}

    def _run_continue_task(
        self,
        req_id: str,
        task_id: str,
        *,
        on_phase: Callable[[str], None] | None,
        ctx: TaskExecutionContext | None,
    ) -> TaskOutcome:
        if ctx is not None and not ctx.is_execution_allowed():
            return TaskOutcome(
                value=self._model_error(req_id, "task_cancelled", "cancelled before continuation"),
                ok=False,
                error_code="task_cancelled",
                cancelled=True,
            )
        with self._do_lock:
            self._wait_idle_heartbeat()
            if error := self._audit_gate(req_id):
                with self._control_lock:
                    if self._session is not None:
                        self._session.preempt()
                return TaskOutcome(value=error, ok=False, error_code="in_doubt")
            with self._control_lock:
                session, daemon = self._session, self._daemon
                if (
                    self._shutdown_event.is_set()
                    or self._pending_stops
                    or not self._stop_acknowledged
                    or session is None
                    or daemon is None
                ):
                    err = self._model_error(req_id, "no_continuation", "no live task session")
                    return TaskOutcome(value=err, ok=False, error_code="no_continuation")
                if isinstance(daemon, SocketDaemonPeer) and daemon.is_disconnected():
                    session.preempt()
                    err = self._model_error(req_id, "no_continuation", "daemon session ended")
                    return TaskOutcome(value=err, ok=False, error_code="no_continuation")
                # The explicit token is consumed under the same lock as stop.
                if not session.claim_continuation(task_id):
                    err = self._model_error(
                        req_id,
                        "no_continuation",
                        "task is unavailable, expired, or already consumed",
                    )
                    return TaskOutcome(value=err, ok=False, error_code="no_continuation")
                self._stopped_flag.clear()
            try:
                phase_cb = ctx.report_phase if ctx is not None else on_phase
                self._model_phase.callback = phase_cb
                scope = (
                    daemon.execution_scope(ctx.generation, ctx.is_execution_allowed)
                    if isinstance(daemon, SocketDaemonPeer) and ctx is not None
                    else nullcontext()
                )
                with scope:
                    result = session.run_claimed_continuation(
                        on_phase=phase_cb,
                        **self._runtime_kwargs(session.run_claimed_continuation, ctx),
                    )
            except Exception as exc:
                session.preempt()
                self._stopped_flag.set()
                self._close_daemon_locked(end_session=False)
                err = self._model_error(req_id, "execution_failed", type(exc).__name__)
                return TaskOutcome(value=err, ok=False, error_code="execution_failed")
            finally:
                self._model_phase.callback = None
            if result.state in {"paused", "stopped"}:
                self._stopped_flag.set()
            cancelled = bool(result.details.get("cancelled")) or result.error == "task_cancelled"
            return TaskOutcome(
                value={"id": req_id, "ok": True, "result": asdict(result)},
                ok=result.ok,
                error_code=result.error if not result.ok else None,
                cancelled=cancelled and not result.ok,
                executed_actions=result.executed_actions,
                model_calls=result.model_calls,
                route_kind=result.route_kind,
            )

    def _wait_for_task(
        self, handle: SubmittedTask, on_phase: Callable[[str], None] | None
    ) -> TaskOutcome | None:
        if not isinstance(on_phase, _PhaseStream):
            return handle.wait(timeout=self._request_timeout)
        deadline = time.monotonic() + self._request_timeout
        while not handle.done:
            on_phase.drain()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            handle.wait(timeout=min(0.02, remaining))
        return handle.outcome()

    def _handle_continue(
        self,
        req_id: str,
        payload: dict[str, Any],
        *,
        on_phase: Callable[[str], None] | None = None,
    ) -> dict[str, Any]:
        task_id = payload.get("task_id")
        if not isinstance(task_id, str) or len(task_id) != 32:
            return self._model_error(req_id, "invalid_request", "explicit task ID required")
        if self._supervisor.is_running:
            try:
                handle = self._supervisor.submit(
                    lambda ctx: self._run_continue_task(
                        req_id, task_id, on_phase=on_phase, ctx=ctx
                    ),
                    source="ipc_continue",
                    correlation_id=req_id,
                    on_phase=on_phase,
                )
            except TaskQueueFullError as exc:
                return self._model_error(req_id, "service_busy", str(exc))
            except RuntimeError as exc:
                return self._model_error(req_id, "runtime_unavailable", str(exc))
            outcome = self._wait_for_task(handle, on_phase)
            if outcome is None:
                self._supervisor.cancel_task(handle.task_id, reason="request_timeout")
                return self._model_error(req_id, "request_timeout", "agent request timed out")
            if isinstance(outcome.value, dict):
                return outcome.value
            return self._model_error(
                req_id, outcome.error_code or "execution_failed", outcome.error_code or "failed"
            )
        if self._started:
            return self._model_error(req_id, "runtime_unavailable", "supervisor unavailable")
        outcome = self._run_continue_task(req_id, task_id, on_phase=on_phase, ctx=None)
        if isinstance(outcome.value, dict):
            return outcome.value
        return self._model_error(
            req_id, outcome.error_code or "execution_failed", outcome.error_code or "failed"
        )

    def _cancel_active_models(self) -> None:
        with self._model_lock:
            entries = list(self._active_model_cancels)
        for loop, cancel in entries:
            try:
                loop.call_soon_threadsafe(cancel.set)
            except RuntimeError:
                pass

    @staticmethod
    def _model_error(req_id: str, code: str, message: str) -> dict[str, Any]:
        return {"id": req_id, "ok": False, "error": {"code": code, "message": message}}

    def _handle_propose(self, req_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        if not self._started and not self._supervisor.is_running:
            return self._run_model_propose(req_id, payload)

        def run(ctx: TaskExecutionContext) -> TaskOutcome:
            ctx.report_phase("proposing")
            self._model_phase.callback = ctx.report_phase
            try:
                reply = self._run_model_propose(req_id, payload, ctx=ctx)
            finally:
                self._model_phase.callback = None
            ok = bool(reply["ok"])
            return TaskOutcome(
                reply, ok, None if ok else reply["error"]["code"], model_calls=int(ok)
            )

        if self._stopped_flag.is_set():
            return self._model_error(req_id, "injection_suspended", "session is stopped")
        try:
            handle = self._supervisor.submit_model(run, correlation_id=req_id)
        except TaskQueueFullError as exc:
            return self._model_error(req_id, "service_busy", str(exc))
        except RuntimeError as exc:
            return self._model_error(req_id, "runtime_unavailable", str(exc))
        outcome = handle.wait(self._request_timeout)
        if outcome is None:
            self._supervisor.cancel_task(handle.task_id, reason="request_timeout")
            return self._model_error(req_id, "request_timeout", "agent request timed out")
        if isinstance(outcome.value, dict):
            return outcome.value
        code = "injection_suspended" if self._stopped_flag.is_set() else "model_cancelled"
        return self._model_error(req_id, code, "model proposal did not complete")

    def _run_model_propose(
        self, req_id: str, payload: dict[str, Any], *, ctx: TaskExecutionContext | None = None
    ) -> dict[str, Any]:
        with self._control_lock:
            epoch = self._control_epoch
        if self._stopped_flag.is_set():
            return self._model_error(
                req_id,
                "injection_suspended",
                "session is stopped; model proposals are disabled",
            )
        if self._shutdown_event.is_set():
            return self._model_error(
                req_id,
                "model_cancelled",
                "agent service is shutting down",
            )
        raw_instruction = payload.get("instruction")
        if not isinstance(raw_instruction, str) or not raw_instruction.strip():
            return self._model_error(
                req_id,
                "invalid_request",
                "instruction must be a non-empty string",
            )
        instruction = raw_instruction.strip()
        if len(instruction) > MAX_INSTRUCTION_CHARS:
            return self._model_error(
                req_id,
                "invalid_request",
                f"instruction exceeds {MAX_INSTRUCTION_CHARS} characters",
            )
        raw_observation = payload.get("observation")
        if not isinstance(raw_observation, dict):
            return self._model_error(req_id, "invalid_request", "observation must be an object")
        raw_image = raw_observation.get("image_base64")
        if not isinstance(raw_image, str) or not raw_image.strip():
            return self._model_error(
                req_id,
                "invalid_request",
                "observation.image_base64 must be a base64 string",
            )
        max_base64_chars = 4 * ((MAX_IMAGE_BYTES + 2) // 3)
        if len(raw_image) > max_base64_chars:
            return self._model_error(
                req_id,
                "model_request_error",
                f"observation.image exceeds {MAX_IMAGE_BYTES} bytes",
            )
        try:
            image_bytes = base64.b64decode(raw_image, validate=True)
        except (binascii.Error, ValueError) as exc:
            return self._model_error(
                req_id,
                "invalid_request",
                f"invalid observation.image_base64: {exc}",
            )
        mime_type = raw_observation.get("mime_type", "image/png")
        typed_target = raw_observation.get("typed_target")
        context = raw_observation.get("context")
        if typed_target is not None and not isinstance(typed_target, dict):
            return self._model_error(req_id, "invalid_request", "typed_target must be an object")
        if context is not None and not isinstance(context, dict):
            return self._model_error(req_id, "invalid_request", "context must be an object")
        observation: dict[str, Any] = {"image": image_bytes, "mime_type": mime_type}
        if typed_target is not None:
            observation["typed_target"] = typed_target
        if context is not None:
            observation["context"] = context
        raw_history = payload.get("history", [])
        if raw_history is None:
            raw_history = []
        if not isinstance(raw_history, list) or any(
            not isinstance(item, dict) for item in raw_history
        ):
            return self._model_error(
                req_id,
                "invalid_request",
                "history must be a list of objects",
            )
        history: list[dict[str, Any]] = list(raw_history)
        raw_schema = payload.get("schema")
        if raw_schema is not None and not isinstance(raw_schema, dict):
            return self._model_error(req_id, "invalid_request", "schema must be an object")
        try:
            schema = load_action_schema()
        except (OSError, ValueError, ModelError) as exc:
            return self._model_error(req_id, "model_unavailable", str(exc))
        try:
            client = self._make_vlm_client(foreground=False)
        except (ModelError, ValueError, RuntimeError, OSError) as exc:
            return self._model_error(req_id, "model_unavailable", str(exc))

        async def run_propose() -> ActionProposal:
            loop = asyncio.get_running_loop()
            cancel = asyncio.Event()
            entry = (loop, cancel)
            with self._control_lock:
                if self._stopped_flag.is_set() or epoch != self._control_epoch:
                    raise ModelCancelledError(
                        "session is stopped; model proposals are disabled",
                        code="injection_suspended",
                    )
                if self._shutdown_event.is_set():
                    raise ModelCancelledError(
                        "agent service is shutting down",
                        code="model_cancelled",
                    )
                with self._model_lock:
                    self._active_model_cancels.add(entry)
            unregister = ctx.register_model_cancel(loop, cancel) if ctx is not None else None
            try:
                proposal = await client.propose(
                    observation=observation,
                    instruction=instruction,
                    history=history,
                    schema=schema,
                    cancel=cancel,
                )
                with self._control_lock:
                    if (
                        self._stopped_flag.is_set()
                        or epoch != self._control_epoch
                        or cancel.is_set()
                    ):
                        raise ModelCancelledError(
                            "session is stopped; model proposals are disabled",
                            code="injection_suspended",
                        )
                    if self._shutdown_event.is_set():
                        raise ModelCancelledError(
                            "agent service is shutting down",
                            code="model_cancelled",
                        )
                return proposal
            finally:
                if unregister is not None:
                    unregister()
                with self._model_lock:
                    self._active_model_cancels.discard(entry)

        try:
            proposal = asyncio.run(run_propose())
        except ModelCancelledError as exc:
            code = "injection_suspended" if self._stopped_flag.is_set() else exc.code
            return self._model_error(req_id, code, str(exc))
        except ModelError as exc:
            return self._model_error(req_id, exc.code, str(exc))
        except Exception as exc:
            return self._model_error(req_id, "model_error", str(exc))
        return {
            "id": req_id,
            "ok": True,
            "result": {
                "proposal": proposal.model_dump(by_alias=True, exclude_none=True),
                "model": client.model_name,
                "schema_version": proposal.v,
            },
        }

    def _parse_do_payload(
        self, req_id: str, payload: dict[str, Any]
    ) -> tuple[str, int, int, tuple[Expect, ...] | None, bool] | dict[str, Any]:
        raw_instruction = payload.get("instruction")
        if not isinstance(raw_instruction, str) or not raw_instruction.strip():
            return self._model_error(
                req_id, "invalid_request", "instruction must be a non-empty string"
            )
        instruction = raw_instruction.strip()
        if len(instruction) > MAX_INSTRUCTION_CHARS:
            return self._model_error(
                req_id,
                "invalid_request",
                f"instruction exceeds {MAX_INSTRUCTION_CHARS} characters",
            )
        max_steps = payload.get("max_steps", 12)
        max_seconds = payload.get("max_seconds", DEFAULT_MAX_SECONDS)
        if type(max_steps) is not int or not 1 <= max_steps <= 12:
            return self._model_error(
                req_id, "invalid_request", "max_steps must be an integer between 1 and 12"
            )
        if type(max_seconds) is not int or not 1 <= max_seconds <= 300:
            return self._model_error(
                req_id, "invalid_request", "max_seconds must be an integer between 1 and 300"
            )
        expects: tuple[Expect, ...] | None = None
        if "expect" in payload or "expects" in payload:
            raw_expects = payload.get("expect", payload.get("expects"))
            try:
                expects = expects_from_payload(raw_expects)
            except Exception as exc:
                return self._model_error(req_id, "invalid_request", f"invalid expect: {exc}")
        wait_for_confirmation = payload.get("wait_for_confirmation") is not False
        return instruction, max_steps, max_seconds, expects, wait_for_confirmation

    def _run_do_task(
        self,
        req_id: str,
        instruction: str,
        *,
        max_steps: int,
        max_seconds: int,
        expects: tuple[Expect, ...] | None,
        wait_for_confirmation: bool,
        on_phase: Callable[[str], None] | None,
        ctx: TaskExecutionContext | None,
        checkpoints: tuple[Expect, ...] = (),
    ) -> TaskOutcome:
        if ctx is not None and not ctx.is_execution_allowed():
            return TaskOutcome(
                value=self._model_error(req_id, "task_cancelled", "cancelled before start"),
                ok=False,
                error_code="task_cancelled",
                cancelled=True,
            )
        with self._do_lock:
            self._wait_idle_heartbeat()
            if self._stopped_flag.is_set():
                with self._control_lock:
                    state = self._session.state if self._session is not None else "paused"
                response = {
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
                return TaskOutcome(value=response, ok=False, error_code="session_paused")
            if ctx is not None and not ctx.is_execution_allowed():
                response = {
                    "id": req_id,
                    "ok": True,
                    "result": asdict(
                        SessionResult(
                            ok=False,
                            state=self._session.state if self._session is not None else "idle",
                            error="task_cancelled",
                            details={"cancelled": True},
                        )
                    ),
                }
                return TaskOutcome(
                    value=response, ok=False, error_code="task_cancelled", cancelled=True
                )
            if error := self._audit_gate(req_id):
                return TaskOutcome(value=error, ok=False, error_code="in_doubt")
            try:
                session = self._ensure_session_locked()
            except Exception as exc:
                self._close_daemon_locked(end_session=False)
                code = self._classify_daemon_error(exc)
                err = self._model_error(req_id, code, str(exc))
                return TaskOutcome(value=err, ok=False, error_code=code)

            before_calls = getattr(session, "model_calls", 0)
            try:
                phase_cb = ctx.report_phase if ctx is not None else on_phase
                self._model_phase.callback = phase_cb
                with self._control_lock:
                    daemon = self._daemon
                scope = (
                    daemon.execution_scope(ctx.generation, ctx.is_execution_allowed)
                    if isinstance(daemon, SocketDaemonPeer) and ctx is not None
                    else nullcontext()
                )
                with scope:
                    runtime_kwargs = self._runtime_kwargs(session.run_instruction, ctx)
                    if checkpoints:
                        runtime_kwargs["checkpoints"] = checkpoints
                    result = session.run_instruction(
                        instruction,
                        expects=expects,
                        max_steps=max_steps,
                        max_seconds=max_seconds,
                        wait_for_confirmation=wait_for_confirmation,
                        on_phase=phase_cb,
                        **runtime_kwargs,
                    )
            except Exception as exc:
                self._close_daemon_locked(end_session=False)
                err = self._model_error(req_id, "execution_failed", str(exc))
                return TaskOutcome(value=err, ok=False, error_code="execution_failed")
            finally:
                self._model_phase.callback = None

            if result.error and (
                "injection_suspended" in result.error
                or "stopped" in result.error
                or result.state in {"paused", "stopped"}
            ):
                if result.state in {"paused", "stopped"}:
                    self._stopped_flag.set()

            cancelled = bool(result.details.get("cancelled")) or result.error == "task_cancelled"
            return TaskOutcome(
                value={"id": req_id, "ok": True, "result": asdict(result)},
                ok=result.ok,
                error_code=result.error if not result.ok else None,
                cancelled=cancelled and not result.ok,
                executed_actions=result.executed_actions,
                model_calls=max(0, result.model_calls - before_calls),
                route_kind=result.route_kind,
            )

    def _handle_background(self, req_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        if self._stopped_flag.is_set():
            return self._model_error(req_id, "runtime_unavailable", "session is stopped")
        notify = payload.get("notify", False)
        profile = self._proactive.profile
        if type(notify) is not bool:
            return self._model_error(req_id, "invalid_request", "notify must be a boolean")
        if notify and profile.tasks is None:
            return self._model_error(req_id, "proactive_unavailable", "task monitoring is disabled")
        try:
            handle = self._supervisor.submit_background(
                {key: value for key, value in payload.items() if key != "notify"},
                correlation_id=req_id,
            )
        except ValueError as exc:
            return self._model_error(req_id, "invalid_request", str(exc))
        except TaskQueueFullError as exc:
            return self._model_error(req_id, "service_busy", str(exc))
        except RuntimeError as exc:
            return self._model_error(req_id, "runtime_unavailable", str(exc))
        if notify:
            handle.on_success(lambda task_id: self._proactive.task_completed(profile, task_id))
        return {
            "id": req_id,
            "ok": True,
            "result": {
                "task_id": handle.task_id,
                "correlation_id": handle.correlation_id,
                "generation": handle.generation,
                "state": TaskState.QUEUED.value,
                "execution_class": ExecutionClass.BACKGROUND_READ_ONLY.value,
            },
        }

    def _submit_do_plan(
        self,
        req_id: str,
        payload: dict[str, Any],
        instruction: str,
        max_steps: int,
        max_seconds: int,
        expects: tuple[Expect, ...] | None,
        wait_for_confirmation: bool,
        on_phase: Callable[[str], None] | None,
    ) -> SubmittedTask:
        steps = payload.get("steps")
        if "steps" not in payload and not payload.get("constraints"):
            steps = self._router.decompose(instruction)
        plan = TaskPlan.create(
            instruction,
            "desktop",
            repr(expects)[:2000] if expects else "session verification",
            steps=steps,
            constraints=payload.get("constraints"),
            completion_expects=expects or (),
            step_key=self._router.plan_step_key,
        )
        plan.limits = {
            "max_steps": max_steps,
            "max_seconds": max_seconds,
            "wait_for_confirmation": wait_for_confirmation,
        }
        deadline: float | None = None

        def run(ctx: TaskExecutionContext, current: TaskPlan, step: PlanStep) -> TaskOutcome:
            nonlocal deadline
            remaining_seconds = max_seconds
            if deadline is None:
                deadline = time.monotonic() + max_seconds
            else:
                remaining_seconds = int(deadline - time.monotonic() + current.paused_seconds)
            remaining_steps = max_steps - max(current.executed_actions, current.model_calls)
            if remaining_steps < 1 or remaining_seconds < 1:
                return TaskOutcome(None, False, "plan_budget_exhausted")
            step_instruction = current.instruction(step)
            # A checkpoint step is self-contained. Keep the objective and revision context
            # when there are constraints or earlier actions with unresolved effects.
            if (
                not current.constraints
                and not any(e["step_id"] == step.id for e in current.effects)
                and all(e["status"] == "verified" for e in current.effects)
                and (match_intent(step.instruction, list(self._router.intents)) or step.expects)
            ):
                step_instruction = step.instruction
            outcome = self._run_do_task(
                req_id,
                step_instruction,
                max_steps=remaining_steps,
                max_seconds=remaining_seconds,
                expects=(current.completion_expects or None)
                if len(current.remaining) == 1
                else None,
                checkpoints=step.expects,
                wait_for_confirmation=wait_for_confirmation,
                on_phase=on_phase,
                ctx=ctx,
            )
            if ctx.token.reason == "plan_superseded":
                # Reconcile only after the independent daemon fence has settled.
                ctx.wait_for_fence()
                with self._do_lock:
                    if error := self._audit_gate(req_id):
                        return replace(
                            outcome, value=error, ok=False, error_code="in_doubt", cancelled=True
                        )
                outcome = replace(outcome, effects_reconciled=True)
            return outcome

        return self._supervisor.submit_plan(plan, run, correlation_id=req_id, on_phase=on_phase)

    def _handle_submit(self, req_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        parsed = self._parse_do_payload(req_id, payload)
        if isinstance(parsed, dict):
            return parsed
        instruction, max_steps, max_seconds, expects, wait_for_confirmation = parsed
        if self._stopped_flag.is_set():
            return self._model_error(req_id, "session_paused", "session is paused or stopped")
        if not self._supervisor.is_running:
            return self._model_error(
                req_id, "runtime_unavailable", "async supervisor is not running"
            )
        try:
            handle = self._submit_do_plan(
                req_id,
                payload,
                instruction,
                max_steps,
                max_seconds,
                expects,
                wait_for_confirmation,
                on_phase=None,
            )
        except ValueError as exc:
            return self._model_error(req_id, "invalid_request", str(exc))
        except TaskQueueFullError as exc:
            return self._model_error(req_id, "service_busy", str(exc))
        except RuntimeError as exc:
            return self._model_error(req_id, "runtime_unavailable", str(exc))
        return {
            "id": req_id,
            "ok": True,
            "result": {
                "task_id": handle.task_id,
                "correlation_id": handle.correlation_id,
                "generation": handle.generation,
                "state": TaskState.QUEUED.value,
            },
        }

    def _handle_do(
        self,
        req_id: str,
        payload: dict[str, Any],
        *,
        on_phase: Callable[[str], None] | None = None,
    ) -> dict[str, Any]:
        parsed = self._parse_do_payload(req_id, payload)
        if isinstance(parsed, dict):
            return parsed
        instruction, max_steps, max_seconds, expects, wait_for_confirmation = parsed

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

        if self._supervisor.is_running:
            try:
                handle = self._submit_do_plan(
                    req_id,
                    payload,
                    instruction,
                    max_steps,
                    max_seconds,
                    expects,
                    wait_for_confirmation,
                    on_phase,
                )
            except ValueError as exc:
                return self._model_error(req_id, "invalid_request", str(exc))
            except TaskQueueFullError as exc:
                return self._model_error(req_id, "service_busy", str(exc))
            except RuntimeError as exc:
                return self._model_error(req_id, "runtime_unavailable", str(exc))
            outcome = self._wait_for_task(handle, on_phase)
            if outcome is None:
                self._supervisor.cancel_task(handle.task_id, reason="request_timeout")
                return self._model_error(req_id, "request_timeout", "agent request timed out")
            if outcome.value is None and outcome.error_code in {
                "plan_budget_exhausted",
                "plan_repeated_step",
            }:
                outcome = replace(
                    outcome,
                    value={
                        "id": req_id,
                        "ok": True,
                        "result": asdict(SessionResult(False, "idle", error=outcome.error_code)),
                    },
                )
            if isinstance(outcome.value, dict):
                result = outcome.value.get("result")
                try:
                    plan = self._supervisor.inspect_plan(handle.task_id)
                except ValueError:
                    # A completed task can be evicted before optional plan enrichment.
                    plan = None
                if isinstance(result, dict) and plan is not None:
                    done, left = plan["completed_steps"], plan["remaining_steps"]
                    if "steps" in payload or len(done) + len(left) > 1:
                        return {
                            **outcome.value,
                            "result": {
                                **result,
                                "executed_actions": outcome.executed_actions,
                                "model_calls": outcome.model_calls,
                                "details": {
                                    **result.get("details", {}),
                                    "plan": {
                                        "task_id": handle.task_id,
                                        "verified_steps": len(done),
                                        "remaining_steps": len(left),
                                    },
                                },
                            },
                        }
                return outcome.value
            return self._model_error(
                req_id,
                outcome.error_code or "task_cancelled",
                outcome.error_code or "task cancelled before completion",
            )

        if self._started:
            return self._model_error(req_id, "runtime_unavailable", "supervisor unavailable")
        # Inline fallback for direct dispatch() callers that never invoked start().
        record, token = self._supervisor.registry.create(correlation_id=req_id, source="inline")
        self._supervisor.registry.mark_running(record.task_id)
        lease = self._supervisor.ownership.try_acquire(
            record.task_id, record.generation, token=token
        )
        if lease is None:
            self._supervisor.registry.finish(
                record.task_id, ok=False, error_code="ownership_unavailable"
            )
            return self._model_error(req_id, "service_busy", "desktop ownership is currently held")

        def report_inline_phase(phase: str) -> None:
            self._supervisor.registry.update_phase(record.task_id, phase)
            if on_phase is not None:
                on_phase(phase)

        ctx = TaskExecutionContext(
            task_id=record.task_id,
            correlation_id=req_id,
            generation=record.generation,
            token=token,
            is_execution_allowed=lambda: (
                not token.is_cancelled
                and self._supervisor.ownership.is_held_by(record.task_id, record.generation)
            ),
            register_model_cancel=token.register_async_event,
            report_phase=report_inline_phase,
        )
        try:
            outcome = self._run_do_task(
                req_id,
                instruction,
                max_steps=max_steps,
                max_seconds=max_seconds,
                expects=expects,
                wait_for_confirmation=wait_for_confirmation,
                on_phase=on_phase,
                ctx=ctx,
            )
        finally:
            self._supervisor.ownership.release(lease)
        self._supervisor.registry.finish(
            record.task_id,
            ok=outcome.ok,
            error_code=outcome.error_code,
            executed_actions=outcome.executed_actions,
            model_calls=outcome.model_calls,
            route_kind=outcome.route_kind,
            cancelled=outcome.cancelled,
        )
        if isinstance(outcome.value, dict):
            return outcome.value
        return self._model_error(
            req_id, outcome.error_code or "execution_failed", outcome.error_code or "failed"
        )
