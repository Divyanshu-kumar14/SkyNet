#!/usr/bin/env python3
"""Test-only independent input actor for confirmation-surface tests.

This helper is spawned by `skynetd` *as* the trusted confirmation surface in
tests, receiving only the preconnected confirmation descriptor. Decisions are
supplied out-of-band by the test harness through a plain decision file in a
separate path -- not through the daemon socket, SkyNet virtual input, or any
production-accessible channel. It therefore models **independent-client
injection**, not physical-input provenance.

It is test-only code under `tests/isolation/` and is never installed or
invoked by the production daemon. A production build has no decision-file
backdoor: the real overlay surface renders the card and resolves only through
its own interactive widgets.
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import sys
import time
from pathlib import Path
from typing import Any


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument("--surface-fd", type=int, default=3)
    parser.add_argument("--decision-file", required=True)
    parser.add_argument(
        "--fault",
        choices=[
            "none",
            "fake-pid",
            "bad-session",
            "exit-after-ready",
            "invalid-json",
            "wrong-decision-session",
            "wrong-sender",
        ],
        default="none",
    )
    parser.add_argument("--pid-delta", type=int, default=1)
    parser.add_argument("--wait-seconds", type=float, default=30.0)
    return parser.parse_args()


def read_line(sock: socket.socket, buffer: bytearray) -> bytes | None:
    while True:
        newline = buffer.find(b"\n")
        if newline >= 0:
            line = bytes(buffer[:newline])
            del buffer[: newline + 1]
            return line
        chunk = sock.recv(8192)
        if not chunk:
            return None
        buffer.extend(chunk)


def send_json(sock: socket.socket, payload: dict[str, Any]) -> None:
    encoded = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    sock.sendall(encoded + b"\n")


def wait_for_decision(path: Path, timeout: float) -> str | None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            text = path.read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            text = ""
        if text:
            return text
        time.sleep(0.02)
    return None


def main() -> int:
    args = parse_args()
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM, fileno=args.surface_fd)
    buffer = bytearray()
    try:
        line = read_line(sock, buffer)
        if line is None:
            return 1
        try:
            open_message = json.loads(line)
        except json.JSONDecodeError:
            return 1
        if open_message.get("type") != "confirmation.open":
            return 1
        confirmation_id = open_message["confirmation_session_id"]
        card = open_message["card"]
        if not isinstance(confirmation_id, str) or not isinstance(card, dict):
            return 1

        if args.fault == "invalid-json":
            sock.sendall(b"{not-json\n")
            return 0

        if args.fault == "exit-after-ready":
            return 0

        if args.fault == "wrong-sender":
            # Fork a different process to send Ready over the inherited fd so
            # the daemon sees a mismatched SCM_CREDENTIALS PID.
            forked = os.fork()
            if forked > 0:
                os._exit(0)

        ready_session = confirmation_id
        if args.fault == "bad-session":
            ready_session = "conf_" + "0" * 32
        pid = os.getpid()
        if args.fault == "fake-pid":
            pid += args.pid_delta
        send_json(
            sock,
            {
                "type": "confirmation.ready",
                "confirmation_session_id": ready_session,
                "pid": pid,
            },
        )

        decision = wait_for_decision(Path(args.decision_file), args.wait_seconds)
        if decision is None or decision == "exit":
            return 0
        decision_session = confirmation_id
        if args.fault == "wrong-decision-session":
            decision_session = "conf_" + "0" * 32
        choice = "approve" if decision.split()[0].lower() == "approve" else "deny"
        send_json(
            sock,
            {
                "type": "confirmation.decision",
                "confirmation_session_id": decision_session,
                "decision": choice,
            },
        )
        # Never accept commands over the daemon descriptor; the test harness
        # alone controls the decision file.
        return 0
    finally:
        sock.close()


if __name__ == "__main__":
    sys.exit(main())
