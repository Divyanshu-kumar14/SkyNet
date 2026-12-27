"""Bounded local adapters for the opt-in proactive runtime."""

import json
import os
import re
import socket
import stat
import subprocess
import tempfile
import time
from pathlib import Path

from skynet_agent.protocol import ProtocolError
from skynet_agent.transport import verify_same_uid

_READ_FLAGS = os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK


def _local_bus_environment() -> dict[str, str] | None:
    root = os.environ.get("XDG_RUNTIME_DIR", "")
    if not re.fullmatch(r"/[A-Za-z0-9/_.-]+", root):
        return None
    return {**os.environ, "DBUS_SESSION_BUS_ADDRESS": f"unix:path={root.rstrip('/')}/bus"}


def open_owned_file(path: Path) -> int:
    """Open a regular user-owned file without following directory or file symlinks."""
    if not path.is_absolute() or len(path.parts) < 2 or ".." in path.parts:
        raise ValueError("expected an absolute file path")
    directory = os.open("/", _READ_FLAGS | os.O_DIRECTORY)
    try:
        for name in path.parts[1:-1]:
            child = os.open(name, _READ_FLAGS | os.O_DIRECTORY, dir_fd=directory)
            os.close(directory)
            directory = child
        fd = os.open(path.name, os.O_PATH | os.O_CLOEXEC | os.O_NOFOLLOW, dir_fd=directory)
    finally:
        os.close(directory)
    try:
        info = os.fstat(fd)
        if stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & 0o022:
            return os.open(f"/proc/self/fd/{fd}", os.O_RDONLY | os.O_CLOEXEC | os.O_NONBLOCK)
        raise ValueError("file must be regular, user-owned and protected from other writers")
    finally:
        os.close(fd)


def read_local_json(path: Path, limit: int) -> object:
    with os.fdopen(open_owned_file(path), "rb") as file:
        data = file.read(limit + 1)
    if len(data) > limit:
        raise ValueError("local proactive file is too large")
    return json.loads(data)


def write_local_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as file:
        temporary = Path(file.name)
        try:
            file.write(json.dumps(value).encode())
            file.flush()
            os.fsync(file.fileno())
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


def inspect_log(path: Path) -> dict[str, int]:
    with os.fdopen(open_owned_file(path), "rb") as file:
        size = os.fstat(file.fileno()).st_size
        file.seek(max(0, size - 4096))
        data = file.read(4096)
    return {
        "bytes_scanned": len(data),
        "error_lines": sum(
            bool(re.match(rb"\s*(?:ERROR|FATAL|CRITICAL)\b", line, re.IGNORECASE))
            for line in data.splitlines()
        ),
    }


def failed_units(units: tuple[str, ...]) -> dict[str, bool]:
    environment = _local_bus_environment()
    if environment is None:
        return {}
    try:
        result = subprocess.run(
            ["/usr/bin/systemctl", "--user", "show", "--property=Id,ActiveState", "--", *units],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=1,
            check=False,
            env=environment,
        )
    except OSError, subprocess.TimeoutExpired:
        return {}
    states = {}
    for record in result.stdout.decode("ascii", errors="replace").strip().split("\n\n"):
        fields = dict(line.split("=", 1) for line in record.splitlines() if "=" in line)
        unit, state = fields.get("Id"), fields.get("ActiveState")
        if unit in units and unit is not None and state in {"active", "inactive", "failed"}:
            states[unit] = state == "failed"
    return states


def available_memory() -> float | None:
    try:
        with open("/proc/meminfo", "rb") as source:
            fields = dict(
                line.split(b":", 1) for line in source.read(4096).splitlines() if b":" in line
            )
        total = int(fields[b"MemTotal"].split()[0])
        available = int(fields[b"MemAvailable"].split()[0])
        return available / total if 0 <= available <= total and total > 0 else None
    except OSError, KeyError, ValueError, IndexError:
        return None


def focused_app() -> str | None:
    """Return an empty class for an unfocused Hyprland desktop, or None if unknown."""
    root = os.environ.get("XDG_RUNTIME_DIR")
    instance = os.environ.get("HYPRLAND_INSTANCE_SIGNATURE", "")
    if (
        not root
        or not Path(root).is_absolute()
        or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", instance)
    ):
        return None
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as peer:
            peer.settimeout(0.15)
            peer.connect(str(Path(root) / "hypr" / instance / ".socket.sock"))
            verify_same_uid(peer)
            peer.sendall(b"j/activewindow")
            peer.shutdown(socket.SHUT_WR)
            buffer = bytearray()
            deadline = time.monotonic() + 0.15
            while len(buffer) < 8192:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                peer.settimeout(remaining)
                chunk = peer.recv(8192 - len(buffer))
                if not chunk:
                    break
                buffer.extend(chunk)
            else:
                return None
            data = json.loads(buffer)
        if data == {}:
            return ""
        if isinstance(data, dict):
            app = data.get("class")
            if isinstance(app, str) and app:
                return app.casefold()
    except OSError, ValueError, ProtocolError, RecursionError:
        pass
    return None


def notify_desktop(message: str) -> bool:
    environment = _local_bus_environment()
    if environment is None:
        return False
    try:
        return (
            subprocess.run(
                [
                    "/usr/bin/notify-send",
                    "--app-name=SkyNet",
                    "--urgency=normal",
                    "--transient",
                    "SkyNet",
                    message,
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=0.5,
                check=False,
                env=environment,
            ).returncode
            == 0
        )
    except OSError, subprocess.TimeoutExpired:
        return False
