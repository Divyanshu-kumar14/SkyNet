import os
import socket
import time
from pathlib import Path

from skynet_agent.cloud_broker import CloudBroker, CloudBrokerConfig, CloudProvider, ProviderConfig
from skynet_agent.consent import CloudConsent, ConsentStore, sha256_hex
from skynet_agent.models.cloud import CloudRequest
from skynet_agent.transport import JsonlConnection


def test_review_refuses_wrong_provider_and_frame_pipe_after_approval(tmp_path: Path) -> None:
    crop = b"reviewed fixture crop"
    request = CloudRequest.create(
        session_id="fixture",
        provider="fixture",
        model="local",
        scope="crop",
        purpose="test",
        image_bytes=crop,
        mime_type="image/png",
        instruction="inspect",
        roi=(1, 2, 3, 4),
        roi_reviewed=True,
        target={"class": "fixture", "kind": "window", "title": "Canvas"},
    )
    store = ConsentStore()
    store.grant(
        "fixture",
        CloudConsent(
            provider="fixture",
            model="local",
            scope="crop",
            frames=(sha256_hex(crop),),
            expires_at=time.time() + 60,
            roi=request.roi,
        ),
    )
    broker = CloudBroker(
        config=CloudBrokerConfig(
            mode="hybrid", socket_path=tmp_path / "broker.sock", audit_path=tmp_path / "audit.jsonl"
        ),
        store=store,
        provider=CloudProvider(
            ProviderConfig("fixture", "local", "http://127.0.0.1:1"), api_key="fixture-only"
        ),
    )
    broker.start()
    try:
        for violation in ("provider_mismatch", "roi_mismatch", "descriptors_forbidden"):
            with socket.socket(socket.AF_UNIX) as client:
                client.settimeout(2)
                client.connect(str(broker.socket_path))
                conn = JsonlConnection(client)
                review = request.review()
                if violation == "provider_mismatch":
                    review["provider"] = "other"
                elif violation == "roi_mismatch":
                    review["roi"] = [0, 0, 1920, 1080]
                conn.send_frame({"op": "cloud.review", "review": review})
                if violation == "descriptors_forbidden":
                    with conn.recv_frame() as reply:
                        assert reply.value == {"approved": request.frame_sha256}
                    fd = os.memfd_create("full-frame")
                    try:
                        conn.send_frame(request.to_wire(), fds=[fd])
                    finally:
                        os.close(fd)
                with conn.recv_frame() as reply:
                    assert reply.value["error"]["code"] == violation
                assert store.usage("fixture") == 0
    finally:
        broker.stop()
