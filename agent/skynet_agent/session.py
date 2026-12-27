"""Agent session state machine, pre-dispatch revalidation, and verification."""

from __future__ import annotations

import fcntl
import json
import os
import re
import select
import socket
import stat
import threading
import time
import uuid
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Literal, Protocol

from skynet_agent.action import ActionProposal, Expectation
from skynet_agent.audit import AgentAudit, AuditError
from skynet_agent.contextual_memory import MemoryStore
from skynet_agent.eval.metrics import (
    SpanRecorder,
    percentile_summary,
    perception_to_action_ms,
    span_latency_summary,
)
from skynet_agent.loop import VisualLoop
from skynet_agent.observe import DaemonObserver
from skynet_agent.protocol import ProtocolError, parse_response
from skynet_agent.recovery import VisualCheckpoint
from skynet_agent.router import Router
from skynet_agent.transport import JsonlConnection, verify_same_uid
from skynet_agent.verify import ActionReceipt, Expect, Verified, Verifier

# Linux UAPI (linux/fcntl.h). Some standalone CPython builds omit these names.
_GET_SEALS = getattr(fcntl, "F_GET_SEALS", 1034)
_REQUIRED_SEALS = 0x01 | 0x02 | 0x04 | 0x08  # SEAL, SHRINK, GROW, WRITE

SessionState = Literal[
    "idle",
    "observing",
    "proposing",
    "confirming",
    "acting",
    "verifying",
    "paused",
    "stopped",
]

_ALLOWED_TRANSITIONS: dict[SessionState, frozenset[SessionState]] = {
    "idle": frozenset({"observing", "paused", "stopped"}),
    "observing": frozenset({"proposing", "paused", "stopped", "idle"}),
    "proposing": frozenset({"observing", "confirming", "acting", "paused", "stopped", "idle"}),
    "confirming": frozenset({"acting", "verifying", "paused", "stopped", "idle"}),
    "acting": frozenset({"verifying", "confirming", "paused", "stopped", "idle"}),
    "verifying": frozenset({"idle", "observing", "proposing", "paused", "stopped"}),
    "paused": frozenset({"idle", "stopped"}),
    "stopped": frozenset(),
}


class DaemonPeer(Protocol):
    """Abstract IPC boundary to `skynetd` for testing and live UDS execution."""

    def get_context(self) -> dict[str, Any]: ...

    def propose(self, action: dict[str, Any]) -> dict[str, Any]: ...


class SocketDaemonPeer:
    """Live Unix-socket `skynetd` client over `$XDG_RUNTIME_DIR/skynet/daemon.sock`."""

    def __init__(
        self,
        socket_path: Path,
        *,
        timeout: float = 10.0,
        task_fencing: bool = False,
        capture_on_demand: bool = False,
        control_socket: Path | None = None,
    ) -> None:
        self._socket_path = socket_path
        self._timeout = timeout
        self._lock = threading.Lock()
        self._sock: socket.socket | None = None
        self._conn: JsonlConnection | None = None
        self._session_id: str | None = None
        self._seq = 0
        self._task_fencing = task_fencing
        self._capture_on_demand = capture_on_demand
        self._control_socket = control_socket
        self._lease: tuple[str, str] | None = None
        self._task = threading.local()
        self.sealed_frames_received = 0

    @property
    def session_id(self) -> str | None:
        return self._session_id

    @property
    def supports_task_fencing(self) -> bool:
        return self._task_fencing

    def is_disconnected(self) -> bool:
        with self._lock:
            if self._sock is None:
                return True
            poller = select.poll()
            poller.register(self._sock, select.POLLHUP)
            return bool(poller.poll(0))

    def connect_and_start(self) -> str:
        with self._lock:
            if self._conn is not None and self._session_id is not None:
                return self._session_id
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.settimeout(self._timeout)
            sock.connect(str(self._socket_path))
            verify_same_uid(sock)
            conn = JsonlConnection(sock)
            self._sock = sock
            self._conn = conn
            options = {}
            if self._task_fencing:
                options["task_fencing"] = True
            if self._capture_on_demand:
                options["capture_on_demand"] = True
            result = self._request_locked("session.start", None, options)
            handle = result["session_handle"]
            self._session_id = str(handle["id"])
            if self._task_fencing:
                if result.get("task_fencing") is not True or not isinstance(
                    result.get("connection_lease"), str
                ):
                    raise RuntimeError("daemon did not establish task fencing")
                self._lease = (self._session_id, result["connection_lease"])
            return self._session_id

    def close(self, *, end_session: bool = False) -> None:
        with self._lock:
            if end_session and self._conn is not None and self._session_id is not None:
                try:
                    if self._sock is not None:
                        self._sock.settimeout(min(1.0, self._timeout))
                    self._request_locked("session.end", self._session_id, {})
                except Exception:
                    pass
            if self._conn is not None:
                self._conn.close_pending()
            if self._sock is not None:
                try:
                    self._sock.close()
                except OSError:
                    pass
            self._conn = None
            self._sock = None
            self._session_id = None
            self._lease = None

    def _request_locked(
        self,
        op: str,
        session_handle: str | None,
        payload: dict[str, Any],
        *,
        prefix: str = "agent",
    ) -> dict[str, Any]:
        if self._conn is None:
            raise RuntimeError("daemon connection is not open")
        self._seq += 1
        req_id = f"{prefix}-{self._seq}"
        self._conn.send_frame(
            {
                "id": req_id,
                "op": op,
                "session_handle": session_handle,
                "payload": payload,
            }
        )
        while True:
            with self._conn.recv_frame() as frame:
                val = frame.value
            if isinstance(val, dict) and "event" in val:
                continue
            resp = parse_response(val)
            if resp.id != req_id:
                raise ProtocolError("transport_error", f"unexpected response id {resp.id!r}")
            if not resp.ok:
                err = resp.error
                code = err.code if err else "internal"
                msg = err.message if err else "daemon error"
                raise RuntimeError(f"{code}: {msg}")
            result = resp.result
            return result if isinstance(result, dict) else {"value": result}

    def get_context(self, *, perception: bool = False) -> dict[str, Any]:
        with self._lock:
            session_id = self._session_id
            if self._conn is None or session_id is None:
                raise RuntimeError("daemon session is not started")
            return self._request_locked(
                "context.get", session_id, {}, prefix="perception" if perception else "agent"
            )

    @contextmanager
    def execution_scope(self, generation: int, guard: Callable[[], bool]) -> Iterator[None]:
        self._task.context = (generation, guard)
        try:
            yield
        finally:
            self._task.context = None

    def abort_transport(self) -> None:
        """Interrupt an owner RPC without taking its lock; daemon observes EOF."""
        sock = self._sock
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def _task_control(
        self, command: str, generation: int | None = None, *, timeout: float = 0.5
    ) -> dict[str, Any]:
        # The immutable lease snapshot is published only after session.start.
        lease = self._lease
        if lease is None or self._control_socket is None:
            raise RuntimeError("independent task control unavailable")
        fields = [command, *lease]
        if generation is not None:
            fields.append(str(generation))
        deadline = time.monotonic() + timeout
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(timeout)
            sock.connect(str(self._control_socket))
            verify_same_uid(sock)
            sock.sendall((" ".join(fields) + "\n").encode())
            data = bytearray()
            while len(data) < 4096:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                sock.settimeout(remaining)
                chunk = sock.recv(4096 - len(data))
                if not chunk:
                    break
                data.extend(chunk)
                if b"\n" in data:
                    response = json.loads(data.partition(b"\n")[0])
                    if (
                        isinstance(response, dict)
                        and response.get("ok") is True
                        and response.get("command") == command
                    ):
                        return response
                    break
        raise RuntimeError("independent task control rejected or incomplete")

    def fence_task(self, generation: int, *, timeout: float = 0.5) -> bool:
        return self._task_control("task-fence", generation, timeout=timeout).get("fenced") is True

    def session_health(self) -> dict[str, Any]:
        status = self._task_control("task-health").get("status")
        if not isinstance(status, dict):
            raise RuntimeError("invalid independent health response")
        return status

    def propose(self, action: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            if self._conn is None or self._session_id is None:
                return {
                    "ok": False,
                    "error": {"code": "session_not_active", "message": "session not started"},
                }
            payload: dict[str, Any] = {"action": action}
            if self._task_fencing:
                context = getattr(self._task, "context", None)
                if context is None or not context[1]():
                    return {
                        "ok": False,
                        "error": {"code": "task_cancelled", "message": "execution fenced"},
                    }
                payload["task_generation"] = context[0]
            self._seq += 1
            req_id = f"agent-{self._seq}"
            self._conn.send_frame(
                {
                    "id": req_id,
                    "op": "action.propose",
                    "session_handle": self._session_id,
                    "payload": payload,
                }
            )
            while True:
                with self._conn.recv_frame() as frame:
                    val = frame.value
                if isinstance(val, dict) and "event" in val:
                    continue
                if not isinstance(val, dict):
                    raise ProtocolError("schema_invalid", "action response must be an object")
                response = parse_response(val)
                if response.id != req_id:
                    raise ProtocolError("transport_error", "unexpected action response id")
                return val

    def heartbeat(self, *, idle: bool = False) -> None:
        """Send a valid daemon request to refresh the agent watchdog clock."""

        with self._lock:
            if self._sock is None or self._session_id is None:
                raise RuntimeError("daemon session is not started")
            # Bound the handoff to the next instruction even if the daemon stalls.
            self._sock.settimeout(min(1.0, self._timeout))
            try:
                status = self._request_locked(
                    "session.status", self._session_id, {}, prefix="idle" if idle else "agent"
                )
            finally:
                self._sock.settimeout(self._timeout)
            if status.get("active") is not True or status["paused"] is not None:
                raise RuntimeError(f"daemon session unavailable: {status.get('paused')}")

    def get_frame(
        self,
        *,
        fresh_after_seq: int | None = None,
        max_width: int | None = None,
        accept: Callable[[dict[str, Any]], bool] | None = None,
    ) -> dict[str, Any]:
        """Fetch one sealed frame, copy its pixels in memory, release the lease."""

        max_frame_bytes = 64 * 1024 * 1024
        with self._lock:
            if self._conn is None or self._session_id is None:
                raise RuntimeError("daemon session is not started")
            self._seq += 1
            prefix = "perception" if accept is not None else "agent"
            req_id = f"{prefix}-{self._seq}"
            payload: dict[str, Any] = {}
            if fresh_after_seq is not None:
                payload["fresh_after_seq"] = fresh_after_seq
            if max_width is not None:
                payload["max_width"] = max_width
            self._conn.send_frame(
                {
                    "id": req_id,
                    "op": "frame.get",
                    "session_handle": self._session_id,
                    "payload": payload,
                }
            )
            fd: int | None = None
            result: dict[str, Any] | None = None
            while True:
                with self._conn.recv_frame() as received:
                    val = received.value
                    if isinstance(val, dict) and "event" in val:
                        continue
                    resp = parse_response(val)
                    if resp.id != req_id:
                        raise ProtocolError(
                            "transport_error", f"unexpected response id {resp.id!r}"
                        )
                    if not resp.ok:
                        err = resp.error
                        code = err.code if err else "internal"
                        msg = err.message if err else "daemon error"
                        raise RuntimeError(f"{code}: {msg}")
                    if not isinstance(resp.result, dict):
                        raise ProtocolError("schema_invalid", "frame.get result must be an object")
                    result = dict(resp.result)
                    raw_index = result.get("fd_index")
                    if raw_index != 0:
                        raise ProtocolError("schema_invalid", "frame.get fd_index must be 0")
                    if len(received.fds) != 1:
                        raise ProtocolError(
                            "unsupported_descriptor",
                            "frame.get must carry exactly one descriptor "
                            f"(got {len(received.fds)})",
                        )
                    fd = received.take_fd(0)
                    break
            if fd is None or result is None:
                raise ProtocolError("internal", "frame.get did not yield a frame")

            seq_for_release: int | None = None
            lease_for_release: str | None = None
            width = height = stride = seq = 0
            pixel_format = ""
            raw_target: dict[str, Any] = {}
            image = b""
            frame_error: BaseException | None = None
            try:
                raw_seq = result.get("seq")
                raw_lease = result.get("lease")
                if (
                    type(raw_seq) is int
                    and raw_seq > 0
                    and isinstance(raw_lease, str)
                    and raw_lease
                ):
                    seq_for_release = raw_seq
                    lease_for_release = raw_lease

                def field_int(name: str) -> int:
                    value = result.get(name)
                    if type(value) is not int or value <= 0:
                        raise ProtocolError("schema_invalid", f"frame.get {name} is invalid")
                    return value

                width = field_int("width")
                height = field_int("height")
                stride = field_int("stride")
                seq = field_int("seq")
                pixel_format_value = result.get("format")
                if pixel_format_value != "BGRA":
                    raise ProtocolError(
                        "schema_invalid", f"unsupported frame format {pixel_format_value!r}"
                    )
                pixel_format = pixel_format_value
                if stride < width * 4:
                    raise ProtocolError("schema_invalid", "frame stride is smaller than width * 4")
                if width * height > 64_000_000:
                    raise ProtocolError("schema_invalid", "frame dimensions exceed bounds")
                byte_len = stride * height
                if byte_len > max_frame_bytes:
                    raise ProtocolError("frame_too_large", "frame exceeds maximum read size")
                raw_target_value = result.get("target")
                if not isinstance(raw_target_value, dict) or lease_for_release is None:
                    raise ProtocolError("schema_invalid", "frame.get metadata is incomplete")
                raw_target = raw_target_value
                if fcntl.fcntl(fd, _GET_SEALS) & _REQUIRED_SEALS != _REQUIRED_SEALS:
                    raise ProtocolError("unsupported_descriptor", "missing mandatory frame seals")
                if accept is not None and not accept(result):
                    byte_len = 0
                if byte_len:
                    image = os.pread(fd, byte_len, 0)
                if 0 < len(image) < byte_len:
                    partial = bytearray(image)
                    while len(partial) < byte_len:
                        chunk = os.pread(fd, byte_len - len(partial), len(partial))
                        if not chunk:
                            break
                        partial.extend(chunk)
                    image = bytes(partial)
                if len(image) != byte_len:
                    raise ProtocolError(
                        "schema_invalid",
                        f"frame descriptor has {len(image)} bytes, expected {byte_len}",
                    )
            except BaseException as exc:
                frame_error = exc
            finally:
                os.close(fd)
            if seq_for_release is not None and lease_for_release is not None:
                try:
                    released = self._request_locked(
                        "frame.release",
                        self._session_id,
                        {"seq": seq_for_release, "lease": lease_for_release},
                        prefix=prefix,
                    )
                    if released.get("released") is not True:
                        raise ProtocolError("transport_error", "frame lease was not released")
                except Exception:
                    if frame_error is None:
                        raise
            if frame_error is not None:
                raise frame_error
            self.sealed_frames_received += 1
            return {
                "image": image,
                "width": width,
                "height": height,
                "stride": stride,
                "format": pixel_format,
                "target": raw_target,
                "seq": seq,
                "lease": lease_for_release,
                "ts": result.get("ts"),
                "capture": result.get("capture"),
            }


@dataclass(frozen=True)
class SessionResult:
    ok: bool
    state: SessionState
    model_calls: int = 0
    executed_actions: int = 0
    route_kind: str | None = None
    error: str | None = None
    latency_ms: float = 0.0
    details: dict[str, Any] = field(default_factory=dict)


def _extract_observation_target(context: dict[str, Any]) -> tuple[dict[str, Any], int] | None:
    obs = context.get("observation")
    if isinstance(obs, dict) and isinstance(obs.get("target"), dict):
        raw_seq = obs.get("seq")
        if raw_seq is None:
            raw_seq = obs["target"].get("observation_seq")
        seq = int(raw_seq) if raw_seq is not None else 0
        target = dict(obs["target"])
        target["observation_seq"] = seq
        return target, seq
    active = context.get("active")
    if isinstance(active, dict) and active.get("address"):
        return {
            "kind": "window",
            "address": str(active["address"]),
            "observation_seq": 0,
        }, 0
    monitors = context.get("monitors")
    if isinstance(monitors, list):
        for monitor in monitors:
            if isinstance(monitor, dict) and monitor.get("name"):
                return {
                    "kind": "monitor",
                    "connector": str(monitor["name"]),
                    "observation_seq": 0,
                }, 0
    return None


def _monitor_action(proposal: ActionProposal) -> bool:
    connector = proposal.target.connector
    if proposal.target.kind != "monitor" or not connector:
        return False
    if proposal.action in {"adapter.launch", "adapter.focus", "adapter.workspace"}:
        return True
    argv = proposal.argv or []
    return (
        proposal.action == "run_program"
        and proposal.executable == "/usr/bin/grim"
        and len(argv) == 3
        and argv[:2] == ["-o", connector]
    )


def _process_identity(pid: int) -> tuple[int, int, int] | None:
    proc = Path(f"/proc/{pid}")
    try:
        exe = (proc / "exe").stat()
        return proc.stat().st_ino, exe.st_dev, exe.st_ino
    except OSError:
        return None


def _window_class_aliases(expected: str, actual: str) -> bool:
    """Match a launch expectation to a reverse-DNS desktop window class.

    Callers must already have corroborated the window through launch PID,
    transient unit cgroup, or executable handoff ownership.
    """
    expected = expected.lower()
    actual = actual.lower()
    if expected == actual:
        return True

    def reverse_dns_tail(name: str) -> str | None:
        if "." not in name:
            return None
        head, tail = name.rsplit(".", 1)
        return tail if head and tail else None

    expected_tail = reverse_dns_tail(expected)
    if expected_tail is not None and "." not in actual and expected_tail == actual:
        return True
    actual_tail = reverse_dns_tail(actual)
    return actual_tail is not None and "." not in expected and actual_tail == expected


def _wrapper_owner(executable: Path, owner: int, identity: tuple[int, int]) -> bool:
    try:
        with executable.open("rb") as script:
            contents = script.read(4097)
        argv0 = Path(os.fsdecode(Path(f"/proc/{owner}/cmdline").read_bytes().split(b"\0", 1)[0]))
        if not argv0.is_absolute():
            return False
        if contents.startswith(b"\x7fELF"):
            # A native launcher trampoline may exec a sibling -bin binary while
            # preserving argv[0] or rewriting argv[0] to the sibling -bin path.
            launcher = executable.resolve(strict=True)
            binary_path = launcher.with_name(launcher.name + "-bin").resolve(strict=True)
            if argv0.resolve(strict=True) not in {launcher, binary_path}:
                return False
            binary = binary_path.stat()
            return (binary.st_dev, binary.st_ino) == identity
        shebang, _, body = contents.partition(b"\n")
        if len(contents) > 4096 or not re.fullmatch(
            rb"#![ \t]*/(?:usr/)?bin/(?:sh|bash|dash)", shebang
        ):
            return False
        # Only a literal shell exec binds the launcher to another executable.
        lines = [
            line
            for line in map(bytes.strip, body.splitlines())
            if line and not line.startswith(b"#")
        ]
        if len(lines) != 1:
            return False
        command = re.fullmatch(rb'exec[ \t]+(/[\w./+-]+)(?:[ \t]+"\$@")?', lines[0])
        if command is None:
            return False
        delegate = Path(os.fsdecode(command[1])).resolve(strict=True)
        resolved_argv0 = argv0.resolve(strict=True)
        exe = delegate.stat()
        if resolved_argv0 == delegate and (exe.st_dev, exe.st_ino) == identity:
            return True
        # Arch's Firefox trampoline execs its -bin sibling with argv unchanged
        # (or the running process may record the -bin sibling path in argv[0]).
        binary_path = delegate.with_name(delegate.name + "-bin").resolve(strict=True)
        if resolved_argv0 not in {delegate, binary_path}:
            return False
        binary = binary_path.stat()
        return (binary.st_dev, binary.st_ino) == identity
    except OSError, ValueError:
        return False


@dataclass(frozen=True)
class _LaunchHandoff:
    command: str
    owners: dict[int, tuple[int, int, int]]
    classes: dict[str, set[int]]
    addresses: frozenset[str]

    @classmethod
    def capture(cls, context: dict[str, Any], command: str) -> _LaunchHandoff:
        clients = [c for c in context.get("clients", []) if isinstance(c, dict)]
        classes: dict[str, set[int]] = {}
        for client in clients:
            pid = client.get("pid")
            if client.get("mapped", True) and type(pid) is int and pid > 0:
                classes.setdefault(str(client.get("class")).lower(), set()).add(pid)
        owners = {
            pid: identity
            for pid in set().union(*classes.values())
            if (identity := _process_identity(pid))
        }
        return cls(command, owners, classes, frozenset(str(c.get("address")) for c in clients))

    def match(
        self, context: dict[str, Any], detail: dict[str, Any], workspace: int, window_class: str
    ) -> dict[str, Any] | None:
        pid, unit = detail.get("pid"), detail.get("unit")
        if type(pid) is not int or not (
            (pid > 0 and unit is None)
            or (pid == 0 and re.fullmatch(r"skynet-launch-\d+-\d+-\d+\.service", str(unit)))
        ):
            return None
        executable = detail.get("executable")
        active = context.get("active")
        if (
            detail.get("command") != self.command
            or detail.get("workspace") != workspace
            or not isinstance(executable, str)
            or not Path(executable).is_absolute()
            or not isinstance(active, dict)
            or active.get("workspace") != workspace
        ):
            return None
        launcher = Path(executable)
        try:
            exe = launcher.stat()
        except OSError:
            return None
        owners = [
            owner
            for owner, identity in self.owners.items()
            if identity[1:] == (exe.st_dev, exe.st_ino)
        ]
        if not owners and stat.S_ISREG(exe.st_mode):
            candidates: set[int] = set()
            for class_name, pids in self.classes.items():
                if _window_class_aliases(window_class, class_name):
                    candidates.update(pids)
            if len(candidates) == 1:
                (owner,) = candidates
                identity = self.owners.get(owner)
                if identity is not None and _wrapper_owner(launcher, owner, identity[1:]):
                    owners.append(owner)
        if len(owners) != 1:
            return None
        (owner,) = owners
        if _process_identity(owner) != self.owners[owner]:
            return None

        new = [
            c
            for c in context.get("clients", [])
            if isinstance(c, dict)
            and c.get("mapped", True)
            and c.get("pid") == owner
            and str(c.get("address")) not in self.addresses
        ]
        if len(new) != 1:
            return None
        client = new[0]
        if (
            _window_class_aliases(window_class, str(client.get("class") or ""))
            and not client.get("hidden")
            and client.get("workspace") == workspace
            and re.fullmatch(r"0x[0-9a-fA-F]+", str(client.get("address")))
            and client.get("address") == active.get("address")
        ):
            return client
        return None


def _launch_client(
    context: dict[str, Any], window_class: str, detail: dict[str, Any]
) -> dict[str, Any] | None:
    """Match only a window owned by this child or its transient systemd service."""
    for client in context.get("clients", []):
        if not isinstance(client, dict) or client.get("hidden"):
            continue
        pid = client.get("pid")
        if type(pid) is not int or pid <= 0:
            continue
        if not re.fullmatch(r"0x[0-9a-fA-F]+", str(client.get("address"))):
            continue
        corroborated = detail.get("pid") == pid
        if not corroborated:
            unit = detail.get("unit")
            if isinstance(unit, str) and unit.startswith("skynet-launch-"):
                try:
                    groups = Path(f"/proc/{pid}/cgroup").read_text().splitlines()
                except OSError:
                    continue
                corroborated = any(
                    line.startswith("0::") and unit in line.split("/") for line in groups
                )
        if not corroborated:
            continue
        if _window_class_aliases(window_class, str(client.get("class") or "")):
            return client
    return None


def _verify_expectation(
    expect: Expectation | None,
    *,
    fresh_context: dict[str, Any],
    daemon_result: dict[str, Any],
    launched: dict[str, Any] | None = None,
) -> tuple[bool, str | None]:
    if expect is None:
        return True, None
    if expect.active_window_class is not None and expect.workspace is not None:
        # A workspace launch may map in the background. Check the client
        # itself, never the workspace of a different focused window.
        if launched and launched.get("workspace") == expect.workspace:
            return True, None
        return False, f"expected {expect.active_window_class} on workspace {expect.workspace}"
    active = fresh_context.get("active")
    active_map = active if isinstance(active, dict) else {}
    if expect.active_window_class is not None:
        actual = str(active_map.get("class") or "")
        if actual.lower() != expect.active_window_class.lower():
            return (
                False,
                f"expected active_window_class={expect.active_window_class!r}, got {actual!r}",
            )
    if expect.title_contains is not None:
        title = str(active_map.get("title") or "")
        if expect.title_contains not in title:
            return False, f"expected title containing {expect.title_contains!r}, got {title!r}"
    if expect.workspace is not None:
        ws = active_map.get("workspace")
        if ws != expect.workspace:
            monitors = fresh_context.get("monitors")
            matched_ws = False
            if isinstance(monitors, list):
                for mon in monitors:
                    if (
                        isinstance(mon, dict)
                        and mon.get("focused")
                        and mon.get("active_workspace") == expect.workspace
                    ):
                        matched_ws = True
                        break
            if not matched_ws:
                return False, f"expected workspace {expect.workspace}, got {ws!r}"
    if expect.fixture_state is not None:
        detail = daemon_result.get("detail")
        actual_state = detail.get("fixture_state") if isinstance(detail, dict) else None
        if actual_state != expect.fixture_state:
            return (
                False,
                f"expected fixture_state={expect.fixture_state!r}, got {actual_state!r}",
            )
    return True, None


@dataclass(frozen=True)
class _SuspendedTask:
    task_id: str
    instruction: str = field(repr=False)
    expects: tuple[Expect, ...] | None = field(repr=False)
    wait_for_confirmation: bool
    checkpoint: VisualCheckpoint = field(repr=False)


class AgentSession:
    """Structured-first agent session state machine."""

    def __init__(
        self,
        *,
        daemon: DaemonPeer,
        router: Router | None = None,
        audit: AgentAudit | None = None,
        session_id: str = "sess_local",
        on_state_change: Callable[[SessionState], None] | None = None,
        verify_poll_interval_s: float = 0.05,
        max_launch_wait_s: float = 8.0,
        model: Any | None = None,
        model_factory: Callable[[], Any] | None = None,
        visual_observer: Any | None = None,
        fixture_state_provider: Callable[[], Any] | None = None,
        contextual_memory: MemoryStore | None = None,
    ) -> None:
        self._daemon = daemon
        self._router = router if router is not None else Router()
        self._audit = audit if audit is not None else AgentAudit()
        self._session_id = session_id
        self._on_state_change = on_state_change
        self._verify_poll_interval_s = max(0.01, verify_poll_interval_s)
        self._max_launch_wait_s = max(0.0, max_launch_wait_s)
        self._model = model
        self._model_factory = model_factory
        self._visual_observer = visual_observer
        self._fixture_state_provider = fixture_state_provider
        self._contextual_memory = contextual_memory
        self._state_lock = threading.RLock()
        self._state: SessionState = "idle"
        self._stop_event = threading.Event()
        self._active_task_stop: threading.Event | None = None
        self._pre_dispatch_probe: Callable[[], dict[str, Any]] | None = None
        self.model_calls = 0
        self._action_seq = 0
        self._suspended_task: _SuspendedTask | None = None
        self._claimed_task: _SuspendedTask | None = None
        self.metrics = SpanRecorder()

    @property
    def state(self) -> SessionState:
        with self._state_lock:
            return self._state

    def _transition(self, target: SessionState) -> None:
        with self._state_lock:
            if target == self._state:
                return
            if target not in _ALLOWED_TRANSITIONS[self._state]:
                raise RuntimeError(f"illegal session state transition {self._state} -> {target}")
            self._state = target
            if self._on_state_change is not None:
                self._on_state_change(target)

    def _transition_unless_stopped(self, target: SessionState) -> bool:
        with self._state_lock:
            if self._stop_event.is_set() or self._state in {"paused", "stopped"}:
                if self._state not in {"paused", "stopped"}:
                    self._transition("paused")
                return False
            self._transition(target)
            return True

    def set_pre_dispatch_context_probe(self, probe: Callable[[], dict[str, Any]]) -> None:
        """Override pre-dispatch context revalidation (used for stale/race tests)."""

        self._pre_dispatch_probe = probe

    def preempt(self) -> None:
        """Set the stop fence synchronously, before any audit or daemon RPC."""
        with self.metrics.span("preempt", scope="agent_pause"), self._state_lock:
            self._stop_event.set()
            if self._active_task_stop is not None:
                self._active_task_stop.set()
            self._suspended_task = None
            self._claimed_task = None
            if self._state not in {"paused", "stopped"}:
                self._transition("paused")

    def request_stop(self, source: str = "cli") -> None:
        """Preempt active work immediately and block subsequent side effects."""
        self.preempt()
        self._audit.append_event("session.stop", session_id=self._session_id, source=source)

    def resume(self) -> None:
        """Unpause for new work, discarding any old task checkpoint."""
        with self._state_lock:
            if self._state == "stopped":
                raise RuntimeError("stopped session cannot be resumed")
            self._suspended_task = None
            self._claimed_task = None
            self._stop_event.clear()
            if self._state == "paused":
                self._transition("idle")

    def mark_stopped(self) -> None:
        with self._state_lock:
            self._stop_event.set()
            if self._active_task_stop is not None:
                self._active_task_stop.set()
            self._suspended_task = None
            self._claimed_task = None
            if self._state != "stopped":
                self._transition("stopped")

    def continuation_status(self) -> dict[str, Any] | None:
        """Expose only an opaque task ID and counts; never the instruction/history."""
        with self._state_lock:
            task = self._suspended_task
            if task is None or self._stop_event.is_set() or self._state != "paused":
                return None
            remaining = task.checkpoint.deadline - time.monotonic()
            if remaining <= 0:
                self._suspended_task = None
                return None
            return {
                "task_id": task.task_id,
                "executed_actions": task.checkpoint.executed_actions,
                "remaining_steps": task.checkpoint.remaining_steps,
                "remaining_seconds": round(remaining, 3),
            }

    def claim_continuation(self, task_id: str) -> bool:
        """Consume the task ID once; service serializes this against stop."""
        with self._state_lock:
            status = self.continuation_status()
            if status is None or status["task_id"] != task_id:
                return False
            self._claimed_task = self._suspended_task
            self._suspended_task = None
            self._transition("idle")
            return True

    def run_claimed_continuation(
        self,
        *,
        on_phase: Callable[[str], None] | None = None,
        cancel_event: threading.Event | None = None,
        execution_guard: Callable[[], bool] | None = None,
        register_model_cancel: Callable[[Any, Any], Callable[[], None]] | None = None,
    ) -> SessionResult:
        with self._state_lock:
            task = self._claimed_task
            self._claimed_task = None
            if task is None or self._stop_event.is_set() or self._state != "idle":
                return SessionResult(ok=False, state=self.state, error="no claimed continuation")
            if cancel_event is not None:
                self._active_task_stop = cancel_event
                if cancel_event.is_set():
                    return SessionResult(
                        ok=False,
                        state=self.state,
                        error="task_cancelled",
                        details={"cancelled": True},
                    )
        self.metrics.clear()
        before_calls = self.model_calls
        started = time.monotonic()
        try:
            with self.metrics.span("interaction", scope="continuation"):
                self._audit.replay()
                self._audit.ensure_actionable()
                if not self._transition_unless_stopped("observing"):
                    result = SessionResult(
                        ok=False, state=self.state, error="stopped before continuation"
                    )
                else:
                    result = self._run_visual(
                        task.instruction,
                        expects=task.expects,
                        max_steps=task.checkpoint.remaining_steps,
                        max_seconds=300,
                        wait_for_confirmation=task.wait_for_confirmation,
                        on_phase=on_phase,
                        elapsed_ms=lambda: round((time.monotonic() - started) * 1000.0, 3),
                        continuation=task.checkpoint,
                        cancel_event=cancel_event,
                        execution_guard=execution_guard,
                        register_model_cancel=register_model_cancel,
                    )
        except (AuditError, OSError, ProtocolError, EOFError) as exc:
            self._transition_unless_stopped("paused")
            result = SessionResult(
                ok=False,
                state=self.state,
                model_calls=self.model_calls,
                executed_actions=task.checkpoint.executed_actions,
                error=f"audit or daemon communication failed: {type(exc).__name__}",
            )
        finally:
            if cancel_event is not None:
                with self._state_lock:
                    if self._active_task_stop is cancel_event:
                        self._active_task_stop = None
        return self._profiled_result(result, before_calls)

    def run_instruction(
        self,
        instruction: str,
        *,
        expects: tuple[Expect, ...] | None = None,
        checkpoints: tuple[Expect, ...] = (),
        max_steps: int = 12,
        max_seconds: int = 300,
        wait_for_confirmation: bool = True,
        on_phase: Callable[[str], None] | None = None,
        cancel_event: threading.Event | None = None,
        execution_guard: Callable[[], bool] | None = None,
        register_model_cancel: Callable[[Any, Any], Callable[[], None]] | None = None,
    ) -> SessionResult:
        self.metrics.clear()
        before_calls = self.model_calls
        if cancel_event is not None:
            with self._state_lock:
                self._active_task_stop = cancel_event
                if self._stop_event.is_set() or self._state in {"paused", "stopped"}:
                    cancel_event.set()
        try:
            with self.metrics.span("interaction"):
                result = self._run_instruction(
                    instruction,
                    expects=expects,
                    checkpoints=checkpoints,
                    max_steps=max_steps,
                    max_seconds=max_seconds,
                    wait_for_confirmation=wait_for_confirmation,
                    on_phase=on_phase,
                    cancel_event=cancel_event,
                    execution_guard=execution_guard,
                    register_model_cancel=register_model_cancel,
                )
        except (AuditError, OSError, ProtocolError, EOFError) as exc:
            self._transition_unless_stopped("paused")
            result = SessionResult(
                ok=False,
                state=self.state,
                model_calls=self.model_calls,
                error=f"audit or daemon communication failed: {type(exc).__name__}",
            )
        finally:
            if cancel_event is not None:
                with self._state_lock:
                    if self._active_task_stop is cancel_event:
                        self._active_task_stop = None
        return self._profiled_result(result, before_calls)

    def _profiled_result(self, result: SessionResult, before_calls: int) -> SessionResult:
        stages = span_latency_summary(self.metrics.spans)
        perception_latency = perception_to_action_ms(self.metrics.spans)
        if perception_latency:
            stages["perception_to_action"] = percentile_summary(perception_latency)
        return replace(
            result,
            details={
                **result.details,
                "stage_latency_ms": stages,
                "model_invocations": max(0, self.model_calls - before_calls),
            },
        )

    def _run_visual(
        self,
        instruction: str,
        *,
        expects: tuple[Expect, ...] | None,
        max_steps: int,
        max_seconds: int,
        wait_for_confirmation: bool,
        on_phase: Callable[[str], None] | None,
        elapsed_ms: Callable[[], float],
        continuation: VisualCheckpoint | None = None,
        cancel_event: threading.Event | None = None,
        execution_guard: Callable[[], bool] | None = None,
        register_model_cancel: Callable[[Any, Any], Callable[[], None]] | None = None,
    ) -> SessionResult:
        model = self._model
        if model is None and self._model_factory is not None:
            try:
                model = self._model_factory()
            except Exception as exc:
                self._transition_unless_stopped("paused")
                return SessionResult(
                    ok=False,
                    state=self.state,
                    model_calls=self.model_calls,
                    route_kind="fallback_vision",
                    error=f"model_unavailable: {exc}",
                    latency_ms=elapsed_ms(),
                )
        if model is None:
            self._transition_unless_stopped("idle")
            return SessionResult(
                ok=False,
                state=self.state,
                model_calls=self.model_calls,
                route_kind="fallback_vision",
                error="no_local_vlm_configured",
                latency_ms=elapsed_ms(),
            )
        observer = (
            self._visual_observer
            if self._visual_observer is not None
            else DaemonObserver(self._daemon)
        )

        effective_stop = cancel_event if cancel_event is not None else self._stop_event

        def on_loop_state(target: str) -> None:
            if on_phase is not None:
                on_phase(target)
            with self._state_lock:
                if target in {"paused", "stopped"}:
                    if (
                        cancel_event is not None
                        and cancel_event.is_set()
                        and not self._stop_event.is_set()
                        and self._state not in {"paused", "stopped"}
                    ):
                        return
                    if self._state not in {"paused", "stopped"}:
                        try:
                            self._transition("paused")
                        except RuntimeError:
                            pass
                    return
                if self._stop_event.is_set() or self._state in {"paused", "stopped"}:
                    return
                if cancel_event is not None and cancel_event.is_set():
                    return
                if target not in _ALLOWED_TRANSITIONS:
                    return
                if target == self._state:
                    return
                if target in _ALLOWED_TRANSITIONS[self._state]:
                    try:
                        self._transition(target)
                    except RuntimeError:
                        pass

        visual_loop = VisualLoop(
            observer=observer,
            model=model,
            daemon=self._daemon,
            audit=self._audit,
            session_id=self._session_id,
            max_retries=1,
            max_steps=max_steps,
            max_seconds=max_seconds,
            fixture_state_provider=self._fixture_state_provider,
            state_callback=on_loop_state,
            stop_event=effective_stop,
            metrics=self.metrics,
            execution_guard=execution_guard,
            register_model_cancel=register_model_cancel,
            contextual_memory=self._contextual_memory,
        )
        loop_result = visual_loop.run_instruction(
            instruction,
            expects=expects,
            wait_for_confirmation=wait_for_confirmation,
            continuation=continuation,
            reset_metrics=False,
        )
        self.model_calls += loop_result.model_calls
        task_cancelled = (
            cancel_event is not None and cancel_event.is_set() and not self._stop_event.is_set()
        )
        if task_cancelled:
            self._transition_unless_stopped("idle")
        elif loop_result.state == "paused":
            self._transition_unless_stopped("paused")
        if self.state not in {"paused", "stopped"}:
            try:
                if self.state != "idle":
                    self._transition("idle")
            except RuntimeError:
                pass
        details = dict(loop_result.details)
        details["telemetry"] = visual_loop.telemetry.model_dump()
        checkpoint = None if task_cancelled else visual_loop.checkpoint
        with self._state_lock:
            if checkpoint is not None and not self._stop_event.is_set() and self._state == "paused":
                self._suspended_task = _SuspendedTask(
                    task_id=uuid.uuid4().hex,
                    instruction=instruction,
                    expects=expects,
                    wait_for_confirmation=wait_for_confirmation,
                    checkpoint=checkpoint,
                )
                details["continuation"] = self.continuation_status()
        details.update(
            {
                "verification": loop_result.verification,
                "retries": loop_result.retries,
                "approvals": loop_result.approvals
                + (continuation.approvals if continuation else 0),
                "confirmation_pending": loop_result.confirmation_pending,
                "needs_user": loop_result.needs_user,
                "ask_user": loop_result.ask_user,
                "manual_rescue": loop_result.manual_rescue,
            }
        )
        if task_cancelled:
            details["cancelled"] = True
        route_kind = "fallback_vision"
        if loop_result.route_kind == "structured":
            route_kind = "structured"
        elif loop_result.route_kind == "atspi" and loop_result.model_calls == 0:
            route_kind = "atspi"
        return SessionResult(
            ok=False if task_cancelled and not loop_result.ok else loop_result.ok,
            state=self.state,
            model_calls=self.model_calls,
            executed_actions=loop_result.executed_actions
            + (continuation.executed_actions if continuation else 0),
            route_kind=route_kind,
            error=(
                "task_cancelled" if task_cancelled and not loop_result.ok else loop_result.error
            ),
            latency_ms=elapsed_ms(),
            details=details,
        )

    def _run_instruction(
        self,
        instruction: str,
        *,
        expects: tuple[Expect, ...] | None,
        checkpoints: tuple[Expect, ...],
        max_steps: int,
        max_seconds: int,
        wait_for_confirmation: bool,
        on_phase: Callable[[str], None] | None,
        cancel_event: threading.Event | None = None,
        execution_guard: Callable[[], bool] | None = None,
        register_model_cancel: Callable[[Any, Any], Callable[[], None]] | None = None,
    ) -> SessionResult:
        if type(max_steps) is not int or not 1 <= max_steps <= 12:
            raise ValueError("max_steps must be between 1 and 12")
        if type(max_seconds) is not int or not 1 <= max_seconds <= 300:
            raise ValueError("max_seconds must be between 1 and 300")
        started = time.monotonic()
        effective_stop = cancel_event if cancel_event is not None else self._stop_event

        def task_cancelled_only() -> bool:
            return (
                cancel_event is not None and cancel_event.is_set() and not self._stop_event.is_set()
            )

        def elapsed_ms() -> float:
            return round((time.monotonic() - started) * 1000.0, 3)

        if task_cancelled_only():
            return SessionResult(
                ok=False,
                state=self.state,
                model_calls=self.model_calls,
                error="task_cancelled",
                latency_ms=elapsed_ms(),
                details={"cancelled": True},
            )

        with self._state_lock:
            if self._stop_event.is_set() or self._state in {"paused", "stopped"}:
                return SessionResult(
                    ok=False,
                    state=self._state,
                    model_calls=self.model_calls,
                    error="session is paused or stopped",
                    latency_ms=elapsed_ms(),
                )
        try:
            self._audit.ensure_actionable()
        except (AuditError, OSError) as exc:
            self._transition("paused")
            return SessionResult(
                ok=False,
                state=self.state,
                model_calls=self.model_calls,
                error=str(exc),
                latency_ms=elapsed_ms(),
            )

        if not self._transition_unless_stopped("observing"):
            return SessionResult(
                ok=False,
                state=self.state,
                model_calls=self.model_calls,
                error="stopped during observe",
                latency_ms=elapsed_ms(),
            )

        if on_phase is not None:
            on_phase("observing")
        with self.metrics.span("capture", scope="structured_context"):
            context = self._daemon.get_context()
        if isinstance(self._daemon, SocketDaemonPeer) and context.get("observation") is None:
            obs_deadline = time.monotonic() + 2.0
            while context.get("observation") is None and time.monotonic() < obs_deadline:
                if effective_stop.wait(0.05):
                    if task_cancelled_only():
                        self._transition_unless_stopped("idle")
                        return SessionResult(
                            ok=False,
                            state=self.state,
                            model_calls=self.model_calls,
                            error="task_cancelled",
                            latency_ms=elapsed_ms(),
                            details={"cancelled": True},
                        )
                    with self._state_lock:
                        if self._state not in {"paused", "stopped"}:
                            self._transition("paused")
                    return SessionResult(
                        ok=False,
                        state=self.state,
                        model_calls=self.model_calls,
                        error="stopped during observe",
                        latency_ms=elapsed_ms(),
                    )
                with self.metrics.span("capture", scope="structured_context"):
                    context = self._daemon.get_context()
            if context.get("observation") is None:
                self._transition_unless_stopped("idle")
                return SessionResult(
                    ok=False,
                    state=self.state,
                    error="observation_failed: no_fresh_frame",
                    latency_ms=elapsed_ms(),
                )
        extracted = _extract_observation_target(context)
        if extracted is None:
            self._transition_unless_stopped("idle")
            return SessionResult(
                ok=False,
                state=self.state,
                model_calls=self.model_calls,
                error="no active observation target available",
                latency_ms=elapsed_ms(),
            )
        target, _ = extracted

        if not self._transition_unless_stopped("proposing"):
            return SessionResult(
                ok=False,
                state=self.state,
                model_calls=self.model_calls,
                error="stopped before routing",
                latency_ms=elapsed_ms(),
            )
        if on_phase is not None:
            on_phase("proposing")
        self._action_seq += 1
        with self.metrics.span("route", frame_id=str(target["observation_seq"])) as span:
            decision = self._router.route(
                instruction,
                target=target,
                context=context,
                action_id_prefix=f"act-{self._action_seq}",
            )
            span.attributes["kind"] = decision.kind
        if decision.kind == "rejected":
            self._audit.append_event(
                "route.rejected",
                session_id=self._session_id,
                intent_id=decision.intent_id,
                reason=decision.reason,
            )
            self._transition_unless_stopped("idle")
            return SessionResult(
                ok=False,
                state=self.state,
                model_calls=self.model_calls,
                route_kind="rejected",
                error=decision.reason,
                latency_ms=elapsed_ms(),
            )
        if decision.kind == "fallback_vision" or decision.proposal is None:
            return self._run_visual(
                instruction,
                expects=(*checkpoints, *(expects or ())) or None,
                max_steps=max_steps,
                max_seconds=max_seconds,
                wait_for_confirmation=wait_for_confirmation,
                on_phase=on_phase,
                elapsed_ms=elapsed_ms,
                cancel_event=cancel_event,
                execution_guard=execution_guard,
                register_model_cancel=register_model_cancel,
            )

        proposal: ActionProposal = decision.proposal

        outcome = self._dispatch_structured(
            proposal,
            target,
            elapsed_ms,
            on_phase=on_phase,
            cancel_event=cancel_event,
            execution_guard=execution_guard,
        )
        if isinstance(outcome, SessionResult):
            return outcome
        result_map, handoff = outcome
        executed = 1
        expect = proposal.expect
        launch = proposal.action == "adapter.launch"
        detail = result_map.get("detail")
        deadline = min(
            started + max_seconds,
            time.monotonic() + min(proposal.timeout_ms / 1000.0, self._max_launch_wait_s),
        )
        placed_address = None
        if on_phase is not None:
            on_phase("verifying")
        while True:
            with self.metrics.span("verify", action_id=proposal.id, scope="structured") as span:
                verify_ctx = self._daemon.get_context()
                client = None
                inferred = False
                if (
                    launch
                    and expect
                    and expect.workspace is not None
                    and expect.active_window_class
                    and isinstance(detail, dict)
                ):
                    client = _launch_client(verify_ctx, expect.active_window_class, detail)
                    if client is None and handoff and placed_address is None:
                        client = handoff.match(
                            verify_ctx, detail, expect.workspace, expect.active_window_class
                        )
                        inferred = client is not None
                    if placed_address and client and client["address"] != placed_address:
                        client = None
                verified, mismatch = _verify_expectation(
                    expect, fresh_context=verify_ctx, daemon_result=result_map, launched=client
                )
                span.attributes["verified"] = verified
            if verified or not launch or time.monotonic() >= deadline:
                break
            if client and expect and placed_address is None and not inferred:
                if executed >= max_steps:
                    break
                # Focus may have changed between launch and mapping. Submit one
                # class-scoped correction through the full audit and policy path.
                placed_address = client["address"]
                move_class = expect.active_window_class
                if move_class is None:
                    break
                actual_class = str(client.get("class") or "")
                if actual_class and actual_class.lower() != move_class.lower():
                    move_class = actual_class
                move = ActionProposal(
                    v=1,
                    id=f"{proposal.id}-place",
                    action="adapter.workspace",
                    target=proposal.target,
                    effect="workspace",
                    timeout_ms=proposal.timeout_ms,
                    parameters={"class": move_class, "workspace": expect.workspace},
                )
                if not self._transition_unless_stopped("proposing"):
                    break
                outcome = self._dispatch_structured(
                    move,
                    target,
                    elapsed_ms,
                    client,
                    on_phase=on_phase,
                    cancel_event=cancel_event,
                    execution_guard=execution_guard,
                )
                if on_phase is not None:
                    on_phase("verifying")
                if isinstance(outcome, SessionResult):
                    return replace(outcome, executed_actions=executed + outcome.executed_actions)
                executed += 1
                continue
            if effective_stop.wait(self._verify_poll_interval_s):
                if task_cancelled_only():
                    self._transition_unless_stopped("idle")
                    return SessionResult(
                        ok=False,
                        state=self.state,
                        model_calls=self.model_calls,
                        executed_actions=executed,
                        route_kind="structured",
                        error="task_cancelled",
                        latency_ms=elapsed_ms(),
                        details={"cancelled": True, "in_flight_at_cancel": True},
                    )
                with self._state_lock:
                    if self._state not in {"paused", "stopped"}:
                        self._transition("paused")
                return SessionResult(
                    ok=False,
                    state=self.state,
                    model_calls=self.model_calls,
                    executed_actions=executed,
                    route_kind="structured",
                    error="stopped during verification",
                    latency_ms=elapsed_ms(),
                )
        if not verified:
            self._transition_unless_stopped("idle")
            return SessionResult(
                ok=False,
                state=self.state,
                model_calls=self.model_calls,
                executed_actions=executed,
                route_kind="structured",
                error=mismatch,
                latency_ms=elapsed_ms(),
                details=result_map,
            )

        verification_expects = (*checkpoints, *(expects or ()))
        if verification_expects:
            fixture_state = self._fixture_state_provider() if self._fixture_state_provider else None
            checkpoint = Verifier().check(
                ActionReceipt(
                    proposal.id,
                    proposal.action,
                    proposal.effect,
                    proposal.target.observation_seq,
                    proposal.target,
                    daemon_result=result_map,
                    expects=verification_expects,
                ),
                verify_ctx,
                fixture_state,
            )
            if not isinstance(checkpoint, Verified):
                self._transition_unless_stopped("idle")
                return SessionResult(
                    ok=False,
                    state=self.state,
                    model_calls=self.model_calls,
                    executed_actions=executed,
                    route_kind="structured",
                    error="ask_user: structured checkpoint was not verified",
                    latency_ms=elapsed_ms(),
                    details={"ask_user": True, "predicates": list(checkpoint.predicates)},
                )

        self._transition_unless_stopped("idle")
        return SessionResult(
            ok=True,
            state=self.state,
            model_calls=self.model_calls,
            executed_actions=executed,
            route_kind="structured",
            latency_ms=elapsed_ms(),
            details=result_map,
        )

    def _dispatch_structured(
        self,
        proposal: ActionProposal,
        target: dict[str, Any],
        elapsed_ms: Callable[[], float],
        mapped_client: dict[str, Any] | None = None,
        *,
        on_phase: Callable[[str], None] | None = None,
        cancel_event: threading.Event | None = None,
        execution_guard: Callable[[], bool] | None = None,
    ) -> tuple[dict[str, Any], _LaunchHandoff | None] | SessionResult:
        observed_seq = proposal.target.observation_seq

        def task_cancelled_only() -> bool:
            return (
                cancel_event is not None and cancel_event.is_set() and not self._stop_event.is_set()
            )

        def guard_blocked() -> bool:
            return execution_guard is not None and not execution_guard()

        # Revalidate stop, session, and target freshness immediately before dispatch.
        if self._stop_event.is_set() or task_cancelled_only() or guard_blocked():
            if task_cancelled_only() and not self._stop_event.is_set():
                self._transition_unless_stopped("idle")
                return SessionResult(
                    ok=False,
                    state=self.state,
                    model_calls=self.model_calls,
                    route_kind="structured",
                    error="task_cancelled",
                    latency_ms=elapsed_ms(),
                    details={"cancelled": True},
                )
            with self._state_lock:
                if self._state not in {"paused", "stopped"}:
                    self._transition("paused")
            return SessionResult(
                ok=False,
                state=self.state,
                model_calls=self.model_calls,
                route_kind="structured",
                error="stopped before dispatch",
                latency_ms=elapsed_ms(),
            )
        probe = self._pre_dispatch_probe or self._daemon.get_context
        fresh_ctx = probe()
        fresh_extracted = _extract_observation_target(fresh_ctx)
        if fresh_extracted is None:
            self._transition_unless_stopped("idle")
            return SessionResult(
                ok=False,
                state=self.state,
                model_calls=self.model_calls,
                route_kind="structured",
                error="stale_target: target disappeared before dispatch",
                latency_ms=elapsed_ms(),
            )
        fresh_target, fresh_seq = fresh_extracted
        # Keep the original proposal (including its approval-bound sequence).
        # These structured operations depend on the output, not its pixels.
        if fresh_seq > observed_seq and _monitor_action(proposal):
            fresh_target["observation_seq"] = observed_seq
        if fresh_target != target or (
            mapped_client
            and not any(
                isinstance(c, dict)
                and all(
                    c.get(k) == mapped_client.get(k)
                    for k in ("address", "pid", "class", "workspace", "hidden")
                )
                for c in fresh_ctx.get("clients", [])
            )
        ):
            self._transition_unless_stopped("idle")
            return SessionResult(
                ok=False,
                state=self.state,
                model_calls=self.model_calls,
                route_kind="structured",
                error="stale_target: observation changed before dispatch",
                latency_ms=elapsed_ms(),
            )

        handoff = None
        command = (proposal.parameters or {}).get("command")
        if proposal.action == "adapter.launch" and isinstance(command, str):
            handoff = _LaunchHandoff.capture(fresh_ctx, command)
        if not self._transition_unless_stopped("acting"):
            return SessionResult(
                ok=False,
                state=self.state,
                model_calls=self.model_calls,
                route_kind="structured",
                error="stopped before dispatch",
                latency_ms=elapsed_ms(),
            )
        wire_action = proposal.model_dump(by_alias=True, exclude_none=True, mode="json")
        try:
            self._audit.before_propose(
                session_id=self._session_id,
                action_id=proposal.id,
                action=wire_action,
                target=target,
            )
        except (AuditError, OSError) as exc:
            self._transition_unless_stopped("paused")
            return SessionResult(
                ok=False,
                state=self.state,
                error=f"audit_error: {exc}",
                model_calls=self.model_calls,
                latency_ms=elapsed_ms(),
            )
        if on_phase is not None:
            on_phase("acting")
        # A stop, task cancel, or ownership revocation may have arrived during audit write.
        if (
            self._stop_event.is_set()
            or self.state in {"paused", "stopped"}
            or task_cancelled_only()
            or guard_blocked()
        ):
            self._audit.after_result(
                session_id=self._session_id,
                action_id=proposal.id,
                ok=False,
                error_code="injection_suspended",
            )
            if task_cancelled_only() and not self._stop_event.is_set():
                self._transition_unless_stopped("idle")
                return SessionResult(
                    ok=False,
                    state=self.state,
                    model_calls=self.model_calls,
                    route_kind="structured",
                    error="task_cancelled",
                    latency_ms=elapsed_ms(),
                    details={"cancelled": True},
                )
            return SessionResult(
                ok=False,
                state=self.state,
                model_calls=self.model_calls,
                route_kind="structured",
                error="stopped before dispatch",
                latency_ms=elapsed_ms(),
            )
        with self.metrics.span(
            "structured", action_id=proposal.id, frame_id=str(proposal.target.observation_seq)
        ) as span:
            try:
                response = self._daemon.propose(wire_action)
            except OSError, ProtocolError, EOFError:
                self._audit.replay()
                raise
            request_id = response.get("id") if isinstance(response, Mapping) else None
            span.request_id = request_id if isinstance(request_id, str) else None
            span.attributes["ok"] = isinstance(response, Mapping) and response.get("ok") is True
        with self._state_lock:
            cancelled_only = task_cancelled_only()
            stopped_now = (
                self._stop_event.is_set() or self._state in {"paused", "stopped"} or cancelled_only
            )
            if stopped_now and not cancelled_only and self._state not in {"paused", "stopped"}:
                self._transition("paused")
            elif cancelled_only and self._state not in {"paused", "stopped"}:
                self._transition("idle")
            state_after = self._state
        if stopped_now:
            self._audit.after_result(
                session_id=self._session_id,
                action_id=proposal.id,
                ok=False,
                error_code="injection_suspended",
            )
            return SessionResult(
                ok=False,
                state=state_after,
                model_calls=self.model_calls,
                route_kind="structured",
                error="task_cancelled" if cancelled_only else "stopped during execution",
                latency_ms=elapsed_ms(),
                details={"cancelled": True, "in_flight_at_cancel": True} if cancelled_only else {},
            )

        if not response.get("ok"):
            err = response.get("error")
            code = str(err.get("code", "internal")) if isinstance(err, dict) else "internal"
            msg = (
                str(err.get("message", "daemon rejected action"))
                if isinstance(err, dict)
                else "err"
            )
            self._audit.after_result(
                session_id=self._session_id,
                action_id=proposal.id,
                ok=False,
                error_code=code,
            )
            if code == "injection_suspended":
                with self._state_lock:
                    if self._state not in {"paused", "stopped"}:
                        self._transition("paused")
            else:
                self._transition_unless_stopped("idle")
            return SessionResult(
                ok=False,
                state=self.state,
                model_calls=self.model_calls,
                route_kind="structured",
                error=f"{code}: {msg}",
                latency_ms=elapsed_ms(),
            )

        result = response.get("result")
        result_map = result if isinstance(result, dict) else {}
        if result_map.get("pending") is True or result_map.get("decision") == "confirm":
            if self._transition_unless_stopped("confirming"):
                if on_phase is not None:
                    on_phase("confirming")
                self._audit.append_event(
                    "confirmation.requested",
                    session_id=self._session_id,
                    action_id=proposal.id,
                    confirmation_id=result_map.get("confirmation_session_id"),
                )
                self._transition_unless_stopped("idle")
            return SessionResult(
                ok=False,
                state=self.state,
                model_calls=self.model_calls,
                route_kind="structured",
                error="confirmation_pending",
                latency_ms=elapsed_ms(),
                details=result_map,
            )

        if result_map.get("executed") is not True:
            self._audit.replay()
            self._transition_unless_stopped("paused")
            return SessionResult(
                ok=False,
                state=self.state,
                error="unknown execution outcome",
                model_calls=self.model_calls,
                latency_ms=elapsed_ms(),
            )
        self._audit.after_result(
            session_id=self._session_id,
            action_id=proposal.id,
            ok=True,
            decision=str(result_map.get("decision", "allow")),
        )

        if not self._transition_unless_stopped("verifying"):
            return SessionResult(
                ok=False,
                state=self.state,
                model_calls=self.model_calls,
                route_kind="structured",
                error="stopped before verification",
                latency_ms=elapsed_ms(),
            )

        return result_map, handoff


def default_runtime_dir() -> Path:
    raw = os.environ.get("XDG_RUNTIME_DIR")
    if not raw:
        raise RuntimeError("XDG_RUNTIME_DIR is required")
    return Path(raw) / "skynet"
