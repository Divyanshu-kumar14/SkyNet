"""Loopback only. Exercise approved crop delivery to a disposable fake provider."""

import base64
import json
import os
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory

from skynet_agent.cli import _require_local_network
from skynet_agent.consent import CloudConsent, CloudDeniedError, ConsentStore, sha256_hex
from skynet_agent.models.cloud import CloudBrokerClient

if not __debug__ or not os.environ.get("SKYNET_SESSION_MARKER") or os.geteuid() != 1001:
    raise SystemExit("requires the disposable session")
_require_local_network()
if {name for _, name in socket.if_nameindex()} != {"lo"}:
    raise SystemExit("requires isolated loopback")

received: list[bytes] = []


class FakeProvider(BaseHTTPRequestHandler):
    def do_POST(self) -> None:
        received.append(self.rfile.read(int(self.headers["Content-Length"])))
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b'{"choices":[{"message":{"content":"fixture"}}]}')


with TemporaryDirectory() as directory, HTTPServer(("127.0.0.1", 0), FakeProvider) as endpoint:
    worker = threading.Thread(target=endpoint.serve_forever, daemon=True)
    worker.start()
    try:
        root = Path(directory)
        config = root / "fake.json"
        consent = root / "review.json"
        broker_socket = root / "broker.sock"
        config.write_text(
            json.dumps(
                {
                    "provider": "local-fake",
                    "model": "fake-vl",
                    "endpoint": f"http://127.0.0.1:{endpoint.server_port}/fixture",
                    "api_key_env": "FIXTURE_ONLY",
                }
            )
        )
        cmd = [
            sys.executable,
            "-B",
            "-m",
            "skynet_agent.cloud_broker",
            "--mode",
            "hybrid",
            "--socket",
            str(broker_socket),
            "--provider-config",
            str(config),
            "--consent-file",
            str(consent),
            "--audit-log",
            str(root / "audit.jsonl"),
        ]
        env = {**os.environ, "FIXTURE_ONLY": "fixture-only"}
        start = subprocess.run(cmd, env=env, timeout=5, capture_output=True)
        assert start.returncode == 2 and b"no live reviewed session consent" in start.stderr
        assert not broker_socket.exists() and not received
        crop = base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aZuoAAAAASUVORK5CYII="
        )
        roi = (2, 3, 1, 1)
        request = dict(
            session_id="fixture",
            provider="local-fake",
            model="fake-vl",
            scope="single-crop",
            purpose="fixture",
            image_bytes=crop,
            mime_type="image/png",
            instruction="Identify the color",
            history=[],
            roi=roi,
            roi_reviewed=True,
            target={"class": "fixture", "kind": "window", "title": "Canvas"},
        )
        store = ConsentStore(path=consent)
        store.grant(
            "fixture",
            CloudConsent(
                provider="local-fake",
                model="fake-vl",
                scope="single-crop",
                frames=(sha256_hex(crop),),
                roi=roi,
                expires_at=time.time() + 30,
                max_calls=1,
            ),
        )
        process = subprocess.Popen(cmd, env=env)
        try:
            deadline = time.monotonic() + 5
            while not broker_socket.is_socket():
                assert process.poll() is None and time.monotonic() < deadline
                time.sleep(0.01)
            client = CloudBrokerClient(broker_socket, mode="hybrid", timeout=3)
            for code, session in (
                ("consent_missing", "unreviewed"),
                (None, "fixture"),
                ("call_limit_exceeded", "fixture"),
            ):
                try:
                    result = client.complete(**{**request, "session_id": session})
                except CloudDeniedError as exc:
                    assert code and exc.code == code
                else:
                    assert code is None and result.content == "fixture"
                assert len(received) == (0 if session == "unreviewed" else 1)
        finally:
            process.terminate()
            assert process.wait(timeout=5) == 0
        assert not broker_socket.exists()
        assert len(received) == 1
        image = json.loads(received[0])["messages"][1]["content"][1]["image_url"]["url"]
        assert image == "data:image/png;base64," + base64.b64encode(crop).decode()
    finally:
        endpoint.shutdown()
        worker.join()
print("Fake endpoint received exactly one approved crop")
