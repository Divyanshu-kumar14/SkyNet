"""Unix-socket JSONL transport with SCM_RIGHTS descriptor ownership.

Same-UID peer checks separate processes of one user; they are **not**
protection against a compromised local process running as that user.
"""

from __future__ import annotations

import array
import json
import os
import socket
import struct
from dataclasses import dataclass, field
from typing import Any, Self

from .protocol import (
    MAX_FDS_PER_FRAME,
    MAX_FRAME_BYTES,
    MAX_JSON_DEPTH,
    ProtocolError,
    encode_frame,
)

SO_PEERCRED = getattr(socket, "SO_PEERCRED", 17)
MSG_CMSG_CLOEXEC = getattr(socket, "MSG_CMSG_CLOEXEC", 0x40000000)
MSG_CTRUNC = getattr(socket, "MSG_CTRUNC", 0x8)
SCM_RIGHTS = socket.SCM_RIGHTS


@dataclass(frozen=True)
class PeerCredentials:
    pid: int
    uid: int
    gid: int


def peer_credentials(sock: socket.socket) -> PeerCredentials:
    """Read kernel-reported `SO_PEERCRED` for a connected Unix socket."""

    raw = sock.getsockopt(socket.SOL_SOCKET, SO_PEERCRED, struct.calcsize("3i"))
    pid, uid, gid = struct.unpack("3i", raw)
    return PeerCredentials(pid=pid, uid=uid, gid=gid)


def verify_same_uid(sock: socket.socket, expected_uid: int | None = None) -> PeerCredentials:
    """Require the connected peer to run as the expected (default: our) uid."""

    expected = os.getuid() if expected_uid is None else expected_uid
    credentials = peer_credentials(sock)
    if credentials.uid != expected:
        raise ProtocolError(
            "unauthorized_peer",
            f"peer uid {credentials.uid} rejected; expected {expected}",
            fatal=True,
        )
    return credentials


@dataclass
class ReceivedFrame:
    """One decoded frame and the descriptors received with it.

    The receiver owns `fds` and must close them, typically via `close()` or the
    context manager. Frames rejected while decoding never leak descriptors
    because the transport closes them on error.
    """

    value: Any
    fds: list[int] = field(default_factory=list)

    def close(self) -> None:
        close_fds(self.fds)
        self.fds.clear()

    def take_fd(self, index: int = 0) -> int:
        if index >= len(self.fds):
            raise IndexError("frame carries no descriptor at that index")
        return self.fds.pop(index)

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


def close_fds(fds: list[int]) -> None:
    """Close every descriptor in `fds`, ignoring already-closed errors."""

    for fd in fds:
        try:
            os.close(fd)
        except OSError:
            pass
    fds.clear()


def _recv_ancillary_size() -> int:
    return socket.CMSG_SPACE(MAX_FDS_PER_FRAME * array.array("i").itemsize)


def _parse_ancillary(
    ancdata: list[tuple[int, int, bytes]],
    flags: int,
) -> list[int]:
    fds: list[int] = []
    error: ProtocolError | None = None
    for level, kind, data in ancdata:
        if level != socket.SOL_SOCKET or kind != SCM_RIGHTS:
            error = ProtocolError(
                "unsupported_descriptor",
                f"unexpected ancillary message level={level} type={kind}",
                fatal=True,
            )
            continue
        if len(data) % array.array("i").itemsize != 0:
            error = ProtocolError(
                "unsupported_descriptor",
                "malformed SCM_RIGHTS descriptor payload",
                fatal=True,
            )
            continue
        received = array.array("i")
        received.frombytes(data)
        fds.extend(int(fd) for fd in received)
        if len(fds) > MAX_FDS_PER_FRAME:
            error = ProtocolError(
                "unsupported_descriptor",
                f"more than {MAX_FDS_PER_FRAME} descriptors received",
                fatal=True,
            )
    if flags & MSG_CTRUNC:
        close_fds(fds)
        raise ProtocolError(
            "unsupported_descriptor",
            "ancillary descriptor data was truncated",
            fatal=True,
        )
    if error is not None:
        close_fds(fds)
        raise error
    return fds


class JsonlConnection:
    """Buffered newline-delimited JSON frames over a connected Unix socket."""

    def __init__(
        self,
        sock: socket.socket,
        *,
        max_frame_bytes: int = MAX_FRAME_BYTES,
    ) -> None:
        if type(max_frame_bytes) is not int or max_frame_bytes <= 0:
            raise ValueError("max_frame_bytes must be a positive integer")
        self.sock = sock
        self._max_frame_bytes = max_frame_bytes
        self._buffer = bytearray()
        self._pending_fds: list[int] = []

    def close_pending(self) -> None:
        close_fds(self._pending_fds)

    def send_frame(
        self,
        value: Any,
        fds: list[int] | tuple[int, ...] = (),
    ) -> None:
        """Send one bounded JSONL frame, optionally attaching `SCM_RIGHTS` fds.

        The sender retains ownership of `fds`: they are not closed here, even
        if sending fails.
        """

        if len(fds) > MAX_FDS_PER_FRAME:
            raise ProtocolError(
                "unsupported_descriptor",
                f"more than {MAX_FDS_PER_FRAME} descriptors cannot be attached",
            )
        encoded = encode_frame(value, max_frame_bytes=self._max_frame_bytes).encode("utf-8") + b"\n"
        if len(encoded) - 1 > self._max_frame_bytes:
            raise ProtocolError("frame_too_large", "frame exceeds the maximum size")
        if not fds:
            self.sock.sendall(encoded)
            return
        descriptors = array.array("i", fds)
        sent = self.sock.sendmsg([encoded], [(socket.SOL_SOCKET, SCM_RIGHTS, descriptors)])
        offset = sent
        while offset < len(encoded):
            try:
                offset += self.sock.send(encoded[offset:])
            except InterruptedError:
                continue

    def recv_frame(self) -> ReceivedFrame:
        """Receive and decode one JSONL frame.

        On any framing, JSON, depth, or ancillary error, all descriptors
        received for that frame are closed before raising.
        """

        while True:
            newline = self._buffer.find(b"\n")
            if newline >= 0:
                raw = bytes(self._buffer[:newline])
                del self._buffer[: newline + 1]
                if len(raw) > self._max_frame_bytes:
                    self.close_pending()
                    raise ProtocolError(
                        "frame_too_large",
                        f"frame is {len(raw)} bytes (max {self._max_frame_bytes})",
                        fatal=True,
                    )
                fds = self._pending_fds
                self._pending_fds = []
                try:
                    text = raw.decode("utf-8")
                    value = json.loads(
                        text,
                        parse_constant=_reject_constant,
                    )
                    if _json_depth(value) > MAX_JSON_DEPTH:
                        raise ProtocolError(
                            "depth_exceeded",
                            f"JSON depth exceeds {MAX_JSON_DEPTH}",
                            fatal=True,
                        )
                except ProtocolError:
                    close_fds(fds)
                    raise
                except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
                    close_fds(fds)
                    raise ProtocolError("invalid_json", str(exc), fatal=True) from exc
                return ReceivedFrame(value=value, fds=fds)

            if len(self._buffer) > self._max_frame_bytes:
                self.close_pending()
                raise ProtocolError(
                    "frame_too_large",
                    "frame exceeds the maximum size before newline",
                    fatal=True,
                )
            maximum_read = self._max_frame_bytes + 1 - len(self._buffer)
            try:
                data, ancdata, flags, _address = self.sock.recvmsg(
                    maximum_read,
                    _recv_ancillary_size(),
                    MSG_CMSG_CLOEXEC,
                )
            except InterruptedError:
                continue
            except OSError as exc:
                self.close_pending()
                raise ProtocolError(
                    "transport_error",
                    str(exc),
                    fatal=True,
                ) from exc
            if not data:
                if ancdata:
                    # Close descriptors delivered without any frame bytes.
                    try:
                        received = _parse_ancillary(ancdata, flags)
                    except ProtocolError:
                        self.close_pending()
                        raise
                    close_fds(received)
                self.close_pending()
                raise EOFError("peer closed the connection")
            try:
                received = _parse_ancillary(ancdata, flags)
            except ProtocolError:
                self.close_pending()
                raise
            if len(self._pending_fds) + len(received) > MAX_FDS_PER_FRAME:
                close_fds(received)
                self.close_pending()
                raise ProtocolError(
                    "unsupported_descriptor",
                    f"more than {MAX_FDS_PER_FRAME} descriptors received",
                    fatal=True,
                )
            for fd in received:
                try:
                    os.set_inheritable(fd, False)
                except OSError:
                    pass
            self._pending_fds.extend(received)
            self._buffer.extend(data)


def _reject_constant(value: str) -> Any:
    raise ValueError(f"non-finite JSON constant {value}")


def _json_depth(value: Any) -> int:
    maximum = 0
    stack: list[tuple[Any, int]] = [(value, 1)]
    while stack:
        current, depth = stack.pop()
        maximum = max(maximum, depth)
        if isinstance(current, dict):
            for item in current.values():
                stack.append((item, depth + 1))
        elif isinstance(current, list):
            for item in current:
                stack.append((item, depth + 1))
    return maximum


__all__ = [
    "JsonlConnection",
    "MSG_CMSG_CLOEXEC",
    "MSG_CTRUNC",
    "PeerCredentials",
    "ProtocolError",
    "ReceivedFrame",
    "close_fds",
    "peer_credentials",
    "verify_same_uid",
]
