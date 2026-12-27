"""Closed set of user-authorized read-only background operations."""

from __future__ import annotations

import os
import re
import socket
import threading
import time
from dataclasses import dataclass
from typing import Any

_ARGUMENT = {
    "system_resources": None,
    "service_health": "port",
    "project_inspect": "directory",
    "log_analyze": "text",
    "document_summarize": "text",
}
MAX_BACKGROUND_TEXT_CHARS = 16_384


@dataclass(frozen=True, slots=True)
class BackgroundRequest:
    operation: str
    argument: str | int | None
    high_priority: bool

    @classmethod
    def parse(cls, payload: dict[str, Any]) -> BackgroundRequest:
        op = payload.get("operation")
        if not isinstance(op, str) or op not in _ARGUMENT:
            raise ValueError("unknown background operation")
        argument = _ARGUMENT[op]
        allowed = {"operation", "priority"}
        if argument is not None:
            allowed.add(argument)
        if payload.keys() - allowed:
            raise ValueError("unexpected background request field")
        priority = payload.get("priority", "normal")
        if priority not in ("normal", "high"):
            raise ValueError("priority must be normal or high")
        value = payload.get(argument) if argument is not None else None
        if op == "service_health" and (type(value) is not int or not 1024 <= value <= 65535):
            raise ValueError("port must be a development port between 1024 and 65535")
        if op == "project_inspect" and (
            not isinstance(value, str)
            or not value.startswith("/")
            or len(value) > 1024
            or "\x00" in value
            or any(not part or part.startswith(".") for part in value.split("/")[1:])
        ):
            raise ValueError("directory must be an explicit absolute non-hidden project path")
        if argument == "text" and (
            not isinstance(value, str)
            or not value.strip()
            or len(value) > MAX_BACKGROUND_TEXT_CHARS
        ):
            raise ValueError(
                f"text must contain between 1 and {MAX_BACKGROUND_TEXT_CHARS} characters"
            )
        return cls(op, value, priority == "high")


def _inspect_directory(directory: str, cancel: threading.Event) -> dict[str, Any]:
    # Anchor every component at its opened parent and never traverse symlinks.
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open("/", flags)
    try:
        for part in directory.split("/")[1:]:
            if cancel.is_set():
                return {}
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        names: list[str] = []
        scanned = 0
        with os.scandir(fd) as entries:
            for entry in entries:
                if cancel.is_set():
                    return {}
                if scanned == 64:
                    break
                scanned += 1
                if not entry.name.startswith(".") and not entry.is_symlink() and len(names) < 12:
                    names.append(_printable(entry.name, 48))
        return {"entries": sorted(names), "sampled_entries": scanned}
    finally:
        os.close(fd)


def _service_health(port: int, cancel: threading.Event) -> dict[str, Any]:
    deadline = time.monotonic() + 2.0
    status = None
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.2) as peer:
            if not cancel.is_set():
                request = (
                    f"HEAD /health HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nConnection: close\r\n\r\n"
                )
                peer.sendall(request.encode("ascii"))
            line = bytearray()
            while not cancel.is_set() and len(line) < 256:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                peer.settimeout(min(0.05, remaining))
                try:
                    data = peer.recv(256 - len(line))
                except TimeoutError:
                    continue
                if not data:
                    break
                line.extend(data)
                if b"\r\n" in line:
                    match = re.match(rb"HTTP/1\.[01] ([1-5][0-9]{2})(?: |\r\n)", line)
                    if match is not None:
                        status = int(match[1])
                    break
    except OSError:
        pass
    return {"healthy": status is not None and 200 <= status < 300, "http_status": status}


def _printable(text: str, limit: int) -> str:
    return "".join(char if char.isprintable() else " " for char in text[:limit])


def run_background(request: BackgroundRequest, cancel: threading.Event) -> dict[str, Any]:
    op, value = request.operation, request.argument
    if cancel.is_set():
        return {}
    if op == "system_resources":
        return {
            "logical_cpus": os.cpu_count(),
            "load_average": os.getloadavg(),
            "physical_memory_bytes": os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE"),
        }
    if op == "service_health":
        assert isinstance(value, int)
        return _service_health(value, cancel)
    assert isinstance(value, str)
    if op == "project_inspect":
        return _inspect_directory(value, cancel)
    lines = [line.strip() for line in value.splitlines() if line.strip()]
    if op == "log_analyze":
        errors = r"\b(?:ERROR|FATAL|CRITICAL)\b"
        warnings = r"\bWARN(?:ING)?\b"
        return {
            "nonempty_lines": len(lines),
            "error_lines": sum(bool(re.search(errors, line, re.I)) for line in lines),
            "warning_lines": sum(bool(re.search(warnings, line, re.I)) for line in lines),
        }
    headings = [line for line in lines if line.startswith("#")]
    return {
        "nonempty_lines": len(lines),
        "extracts": [_printable(line, 96) for line in (headings or lines)[:3]],
    }
