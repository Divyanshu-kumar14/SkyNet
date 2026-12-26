"""Task 20 cloud consent, broker, provider, and fail-closed escalation tests."""

from __future__ import annotations

import asyncio
import json
import stat
from pathlib import Path
from typing import Any

import httpx
import pytest

from skynet_agent.cloud_broker import (
    CloudBroker,
    CloudBrokerConfig,
    CloudProvider,
    ProviderConfig,
    ProviderReply,
)
from skynet_agent.consent import (
    CloudAuditLog,
    CloudConsent,
    CloudDeniedError,
    CloudTimeoutError,
    CloudUnavailableError,
    ConsentStore,
    assert_cloud_content_allowed,
    assert_cloud_target_allowed,
    sha256_hex,
)
from skynet_agent.models.cloud import (
    CloudBrokerClient,
    CloudCompletion,
    CloudRequest,
    make_error_response,
    make_ok_response,
)


class RecordingProvider:
    def __init__(self, *, content: str = "clicked", delay: float = 0.0) -> None:
        self.content = content
        self.delay = delay
        self.requests: list[CloudRequest] = []

    async def complete(
        self, request: CloudRequest, *, cancel: asyncio.Event | None = None
    ) -> ProviderReply:
        self.requests.append(request)
        if self.delay:
            await asyncio.sleep(self.delay)
        return ProviderReply(content=self.content)


def _crop() -> bytes:
    return b"\x89PNG\r\n\x1a\nfixture-crop-pixels"


def _target() -> dict[str, str]:
    return {"kind": "window", "class": "firefox", "title": "Canvas"}


def _consent(
    *,
    expires_at: float = 10_000.0,
    frames: tuple[str, ...] | None = None,
    provider: str = "local-fake",
    model: str = "fake-vl",
    scope: str = "single-crop",
    roi: tuple[int, int, int, int] = (10, 20, 100, 50),
) -> CloudConsent:
    return CloudConsent(
        provider=provider,
        model=model,
        scope=scope,
        frames=frames or (sha256_hex(_crop()),),
        expires_at=expires_at,
        roi=roi,
    )


def _request(**overrides: Any) -> CloudRequest:
    fields: dict[str, Any] = {
        "session_id": "sess-1",
        "provider": "local-fake",
        "model": "fake-vl",
        "scope": "single-crop",
        "purpose": "click button",
        "image_bytes": _crop(),
        "mime_type": "image/png",
        "instruction": "click the blue button",
        "history": [{"role": "user", "text": "find the button"}],
        "roi": (10, 20, 100, 50),
        "roi_reviewed": True,
        "target": _target(),
        "frame_sensitive": False,
    }
    fields.update(overrides)
    return CloudRequest.create(**fields)


def _broker(
    tmp_path: Path,
    provider: RecordingProvider | None = None,
    *,
    mode: str = "hybrid",
    timeout: float = 1.0,
) -> tuple[CloudBroker, ConsentStore, Path, Path]:
    store = ConsentStore(max_calls=10, clock=lambda: 1000.0)
    audit_path = tmp_path / "cloud-audit.jsonl"
    consent_path = tmp_path / "cloud-consent.json"
    broker = CloudBroker(
        config=CloudBrokerConfig(
            mode=mode,  # type: ignore[arg-type]
            max_calls=10,
            request_timeout_s=timeout,
            audit_path=audit_path,
            consent_path=consent_path,
        ),
        store=store,
        provider=provider or RecordingProvider(),
        socket_path=tmp_path / "cloud-broker.sock",
    )
    return broker, store, audit_path, consent_path


def test_cloud_is_off_by_default_and_local_mode_refuses_start() -> None:
    broker = CloudBroker(config=CloudBrokerConfig(mode="local"))
    assert broker.mode == "local"
    with pytest.raises(CloudDeniedError) as exc_info:
        broker._bind()
    assert exc_info.value.code == "cloud_disabled"
    with pytest.raises(ValueError):
        CloudBrokerClient(mode="other")  # type: ignore[arg-type]


def test_no_consent_unconsented_and_revoked_fail_closed(tmp_path: Path) -> None:
    provider = RecordingProvider()
    broker, store, audit_path, _ = _broker(tmp_path, provider)
    response = broker.handle_request(_request().to_wire())
    assert response["ok"] is False
    assert response["error"]["code"] == "consent_missing"
    assert provider.requests == []

    store.grant("sess-1", _consent())
    ok = broker.handle_request(_request().to_wire())
    assert ok["ok"] is True
    assert len(provider.requests) == 1
    assert broker.revoke("sess-1") is True
    revoked = broker.handle_request(_request().to_wire())
    assert revoked["ok"] is False
    assert revoked["error"]["code"] == "consent_revoked"
    assert len(provider.requests) == 1
    records = CloudAuditLog(audit_path).records()
    assert records[-1]["decision"] == "denied"
    assert records[-1]["reason"] == "consent_revoked"


def test_consent_scope_expiry_roi_frame_and_cap_are_exact(tmp_path: Path) -> None:
    store = ConsentStore(max_calls=10, clock=lambda: 500.0, path=tmp_path / "consent.json")
    store.grant("sess-1", _consent(expires_at=1000.0))
    sha = sha256_hex(_crop())
    auth = store.authorize(
        "sess-1",
        provider="local-fake",
        model="fake-vl",
        scope="single-crop",
        purpose="click",
        frame_sha256=sha,
        image_bytes=len(_crop()),
        roi=(10, 20, 100, 50),
        roi_reviewed=True,
    )
    assert auth.call_index == 1
    assert auth.max_calls == 10
    with pytest.raises(CloudDeniedError) as scope_error:
        store.authorize(
            "sess-1",
            provider="local-fake",
            model="fake-vl",
            scope="other-scope",
            purpose="click",
            frame_sha256=sha,
            image_bytes=len(_crop()),
            roi=(10, 20, 100, 50),
            roi_reviewed=True,
        )
    assert scope_error.value.code == "scope_mismatch"
    with pytest.raises(CloudDeniedError) as roi_error:
        store.authorize(
            "sess-1",
            provider="local-fake",
            model="fake-vl",
            scope="single-crop",
            purpose="click",
            frame_sha256=sha,
            image_bytes=len(_crop()),
            roi=(1, 2, 3, 4),
            roi_reviewed=True,
        )
    assert roi_error.value.code == "roi_mismatch"
    with pytest.raises(CloudDeniedError) as frame_error:
        store.authorize(
            "sess-1",
            provider="local-fake",
            model="fake-vl",
            scope="single-crop",
            purpose="click",
            frame_sha256="0" * 64,
            image_bytes=len(_crop()),
            roi=(10, 20, 100, 50),
            roi_reviewed=True,
        )
    assert frame_error.value.code == "frame_not_approved"
    with pytest.raises(CloudDeniedError) as review_error:
        store.authorize(
            "sess-1",
            provider="local-fake",
            model="fake-vl",
            scope="single-crop",
            purpose="click",
            frame_sha256=sha,
            image_bytes=len(_crop()),
            roi=(10, 20, 100, 50),
            roi_reviewed=False,
        )
    assert review_error.value.code == "roi_review_required"
    # Same consent expires on the store clock.
    with pytest.raises(CloudDeniedError) as expired:
        store.authorize(
            "sess-1",
            provider="local-fake",
            model="fake-vl",
            scope="single-crop",
            purpose="click",
            frame_sha256=sha,
            image_bytes=len(_crop()),
            roi=(10, 20, 100, 50),
            roi_reviewed=True,
            now=1001.0,
        )
    assert expired.value.code == "consent_expired"
    # Persisted call count survives reload and caps at 10.
    reloaded = ConsentStore(max_calls=10, path=tmp_path / "consent.json", clock=lambda: 500.0)
    assert reloaded.usage("sess-1") == 1
    for _ in range(9):
        reloaded.authorize(
            "sess-1",
            provider="local-fake",
            model="fake-vl",
            scope="single-crop",
            purpose="click",
            frame_sha256=sha,
            image_bytes=len(_crop()),
            roi=(10, 20, 100, 50),
            roi_reviewed=True,
        )
    with pytest.raises(CloudDeniedError) as capped:
        reloaded.authorize(
            "sess-1",
            provider="local-fake",
            model="fake-vl",
            scope="single-crop",
            purpose="click",
            frame_sha256=sha,
            image_bytes=len(_crop()),
            roi=(10, 20, 100, 50),
            roi_reviewed=True,
        )
    assert capped.value.code == "call_limit_exceeded"
    assert stat.S_IMODE((tmp_path / "consent.json").stat().st_mode) == 0o600


def test_broker_enforces_ten_call_cap_and_revocation(tmp_path: Path) -> None:
    provider = RecordingProvider()
    broker, store, _, _ = _broker(tmp_path, provider)
    store.grant("sess-1", _consent())
    for index in range(10):
        response = broker.handle_request(_request().to_wire())
        assert response["ok"] is True, response
        assert response["result"]["call_index"] == index + 1
    over = broker.handle_request(_request().to_wire())
    assert over["ok"] is False
    assert over["error"]["code"] == "call_limit_exceeded"
    assert len(provider.requests) == 10
    broker.revoke("sess-1")
    after = broker.handle_request(_request().to_wire())
    assert after["error"]["code"] == "consent_revoked"
    assert len(provider.requests) == 10


@pytest.mark.parametrize(
    ("target", "reason"),
    [
        ({"kind": "window", "class": "KeePassXC"}, "password_manager"),
        ({"kind": "window", "title": "Online Banking"}, "banking"),
        ({"kind": "window", "title": "Login page"}, "credential"),
        ({"kind": "unknown"}, "uncertain_target"),
        ({"kind": "window", "secure": True}, "secure_target"),
    ],
)
def test_sensitive_and_uncertain_targets_are_denied(
    tmp_path: Path, target: dict[str, object], reason: str
) -> None:
    provider = RecordingProvider()
    broker, store, _, _ = _broker(tmp_path, provider)
    store.grant("sess-1", _consent())
    with pytest.raises(CloudDeniedError) as exc_info:
        _request(target=target)
    assert exc_info.value.code == reason
    wire = _request().to_wire()
    wire["target"] = target
    response = broker.handle_request(wire)
    assert response["ok"] is False
    assert response["error"]["code"] == reason
    assert provider.requests == []


def test_sensitive_atspi_pixel_and_text_canaries_fail_closed(tmp_path: Path) -> None:
    with pytest.raises(CloudDeniedError) as atspi_error:
        assert_cloud_content_allowed(
            atspi_nodes=[
                {"role": "password text", "name": "fixture", "sensitive": True, "bounds": {}}
            ]
        )
    assert atspi_error.value.code == "sensitive_atspi"
    with pytest.raises(CloudDeniedError) as frame_error:
        assert_cloud_content_allowed(frame_sensitive=True)
    assert frame_error.value.code == "sensitive_frame"
    with pytest.raises(CloudDeniedError):
        assert_cloud_content_allowed(atspi_nodes=[{"role": "label", "name": "sk-canary-secret"}])
    assert assert_cloud_target_allowed(_target()) == "window firefox"

    canary = b"sk-canary-rendered-only-as-pixels-123456"
    instruction = "type sk-secret-token-123456 and sk-canary-secret"
    request = _request(image_bytes=canary + _crop(), instruction=instruction)
    assert "sk-secret-token-123456" not in request.instruction
    assert "sk-canary-secret" not in request.instruction
    provider = RecordingProvider()
    broker, store, audit_path, _ = _broker(tmp_path, provider)
    store.grant(
        "sess-1",
        _consent(frames=(sha256_hex(canary + _crop()),)),
    )
    response = broker.handle_request(request.to_wire())
    assert response["ok"] is True
    assert len(provider.requests) == 1
    assert provider.requests[0].image_bytes == canary + _crop()
    audit_text = audit_path.read_text(encoding="utf-8")
    assert "sk-canary-rendered-only-as-pixels-123456" not in audit_text
    assert "sk-secret-token-123456" not in audit_text
    assert "sk-canary-secret" not in audit_text
    assert "data:image" not in audit_text
    assert "base64" not in audit_text
    assert stat.S_IMODE(audit_path.stat().st_mode) == 0o600
    record = json.loads(audit_text.splitlines()[0])
    assert record["provider"] == "local-fake"
    assert record["model"] == "fake-vl"
    assert record["image_bytes"] == len(canary + _crop())
    assert record["purpose"] == "click button"
    assert record["decision"] == "allowed"
    assert record["max_calls"] == 10
    assert record["call_index"] == 1


def test_cloud_redacts_credential_shaped_history_keys() -> None:
    canary = "sk-test-history-key-123456"
    private_value = "fixture content attached to sensitive key"
    request = _request(history=[{"details": [{canary: private_value, "kind": "closed"}]}])
    received = CloudRequest.from_wire(request.to_wire())
    encoded = json.dumps(received.history)
    assert canary not in encoded
    assert private_value not in encoded
    assert received.history == (
        {"details": [{"<redacted-secret>": "<redacted-secret>", "kind": "closed"}]},
    )


def test_roi_review_and_wire_rejections_fail_closed() -> None:
    with pytest.raises(CloudDeniedError) as not_reviewed:
        _request(roi_reviewed=False)
    assert not_reviewed.value.code == "roi_review_required"
    with pytest.raises(ValueError):
        _request(roi=(0, 0, 0, 10))
    wire = _request().to_wire()
    wire["image_base64"] = "AAAA"
    broker = CloudBroker(config=CloudBrokerConfig(mode="hybrid"), provider=RecordingProvider())
    response = broker.handle_request(wire)
    assert response["ok"] is False
    assert response["error"]["code"] == "frame_mismatch"
    wire2 = _request().to_wire()
    wire2["extra"] = "not allowed"
    assert broker.handle_request(wire2)["ok"] is False


def test_provider_timeout_fails_closed_and_audits_failure(tmp_path: Path) -> None:
    provider = RecordingProvider(delay=0.5)
    broker, store, audit_path, _ = _broker(tmp_path, provider, timeout=0.05)
    store.grant("sess-1", _consent())
    response = broker.handle_request(_request().to_wire())
    assert response["ok"] is False
    assert response["error"]["code"] == "provider_timeout"
    records = CloudAuditLog(audit_path).records()
    assert [record["decision"] for record in records] == ["allowed", "failed"]
    assert records[-1]["reason"] == "provider_timeout"


def test_provider_config_and_http_boundary(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    config = ProviderConfig(
        provider="local-fake",
        model="fake-vl",
        endpoint="https://provider.invalid/v1/chat/completions",
        api_key_env="TEST_SKYNET_CLOUD_KEY",
        timeout_s=0.2,
        max_response_bytes=1024,
    )
    monkeypatch.delenv("TEST_SKYNET_CLOUD_KEY", raising=False)
    with pytest.raises(CloudUnavailableError) as missing:
        CloudProvider(config)
    assert missing.value.code == "provider_credentials_missing"
    with pytest.raises(ValueError):
        ProviderConfig(
            provider="p",
            model="m",
            endpoint="https://user:pass@provider.invalid/v1",
        )
    # Config files reject inline credentials.
    cfg = tmp_path / "provider.json"
    cfg.write_text(
        json.dumps(
            {
                "provider": "p",
                "model": "m",
                "endpoint": "https://provider.invalid/v1",
                "api_key": "secret",
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(CloudUnavailableError):
        ProviderConfig.from_file(cfg)

    seen: list[dict[str, Any]] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content.decode("utf-8")))
        assert request.headers["authorization"] == "Bearer test-key"
        assert request.url.host == "provider.invalid"
        return httpx.Response(
            200,
            json={
                "choices": [
                    {"message": {"content": json.dumps({"action": "click", "x": 0.5, "y": 0.5})}}
                ]
            },
        )

    request = _request()
    provider = CloudProvider(
        config,
        api_key="test-key",
        transport=httpx.MockTransport(handler),
    )
    reply = asyncio.run(provider.complete(request))
    assert reply.content
    assert len(seen) == 1
    assert seen[0]["model"] == "fake-vl"
    user_content = seen[0]["messages"][1]["content"]
    text = user_content[0]["text"]
    assert "click the blue button" in text
    assert "find the button" in text
    assert user_content[1]["image_url"]["url"].startswith("data:image/png;base64,")
    assert "trust_env" not in str(seen[0])

    async def timeout_handler(_request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0.3)
        return httpx.Response(200, json={})

    slow = CloudProvider(
        config,
        api_key="test-key",
        transport=httpx.MockTransport(timeout_handler),
    )
    with pytest.raises(CloudTimeoutError) as timed_out:
        asyncio.run(slow.complete(request))
    assert timed_out.value.code == "provider_timeout"

    async def oversized(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"x" * 2048)

    big = CloudProvider(
        config,
        api_key="test-key",
        transport=httpx.MockTransport(oversized),
    )
    from skynet_agent.consent import CloudError

    with pytest.raises(CloudError) as oversized_error:
        asyncio.run(big.complete(request))
    assert oversized_error.value.code == "provider_response_too_large"


def test_broker_uds_roundtrip_audits_and_cleans_socket(tmp_path: Path) -> None:
    provider = RecordingProvider(content="done")
    broker, store, audit_path, _ = _broker(tmp_path, provider)
    store.grant("sess-1", _consent())
    broker.start()
    try:
        socket_path = broker.socket_path
        assert stat.S_IMODE(socket_path.stat().st_mode) == 0o600
        client = CloudBrokerClient(socket_path, mode="hybrid", timeout=2.0)
        completion = client.complete(
            session_id="sess-1",
            provider="local-fake",
            model="fake-vl",
            scope="single-crop",
            purpose="click button",
            image_bytes=_crop(),
            mime_type="image/png",
            instruction="click the blue button",
            history=[{"role": "user", "text": "find it"}],
            roi=(10, 20, 100, 50),
            roi_reviewed=True,
            target=_target(),
        )
        assert completion.content == "done"
        assert completion.call_index == 1
        assert completion.max_calls == 10
        assert len(provider.requests) == 1
        # Second call without consent update is allowed up to the cap; revoke stops it.
        broker.revoke("sess-1")
        with pytest.raises(CloudDeniedError) as revoked:
            client.complete(
                session_id="sess-1",
                provider="local-fake",
                model="fake-vl",
                scope="single-crop",
                purpose="click button",
                image_bytes=_crop(),
                mime_type="image/png",
                instruction="click",
                history=[],
                roi=(10, 20, 100, 50),
                roi_reviewed=True,
                target=_target(),
            )
        assert revoked.value.code == "consent_revoked"
    finally:
        broker.stop()
    assert not (tmp_path / "cloud-broker.sock").exists()
    assert len(CloudAuditLog(audit_path).records()) >= 2


def test_cloud_client_local_mode_refuses_before_socket(tmp_path: Path) -> None:
    client = CloudBrokerClient(tmp_path / "missing.sock", mode="local")
    with pytest.raises(CloudDeniedError) as exc_info:
        client.complete(
            session_id="s",
            provider="p",
            model="m",
            scope="scope",
            purpose="purpose",
            image_bytes=_crop(),
            mime_type="image/png",
            instruction="do",
            history=[],
            roi=(0, 0, 10, 10),
            roi_reviewed=True,
            target=_target(),
        )
    assert exc_info.value.code == "cloud_disabled"
    assert not (tmp_path / "missing.sock").exists()


def test_consent_and_audit_validation_edges(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        CloudConsent(
            provider="p",
            model="m",
            scope="s",
            frames=(),
            expires_at=10.0,
            roi=(0, 0, 10, 10),
        )
    with pytest.raises(ValueError):
        CloudConsent(
            provider="p",
            model="m",
            scope="s",
            frames=("not-a-sha",),
            expires_at=10.0,
        )
    with pytest.raises(ValueError):
        CloudConsent(
            provider="p",
            model="m",
            scope="s",
            frames=(sha256_hex(_crop()),),
            expires_at=0.0,
        )
    path = tmp_path / "audit.jsonl"
    audit = CloudAuditLog(path)
    record = audit.append(decision="denied", reason="test\u0000reason")
    assert record["reason"] == "testreason"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    with pytest.raises(ValueError):
        audit.append(decision="invalid")
    # helper wire shapes remain well-formed errors/successes
    assert make_error_response("id", CloudDeniedError("x", "y"))["ok"] is False
    completion = CloudCompletion(
        content="done",
        provider="p",
        model="m",
        image_bytes=1,
        frame_sha256="0" * 64,
        call_index=1,
        max_calls=10,
        purpose="purpose",
    )
    ok_response = make_ok_response("id", completion)
    assert ok_response["ok"] is True
    assert ok_response["result"]["content"] == "done"


def test_broker_grant_disappears_with_consent_file(tmp_path: Path) -> None:
    path = tmp_path / "consent.json"
    store = ConsentStore(path=path, clock=lambda: 1000)
    store.grant("sess-1", _consent())
    assert store.has_live_consent("local-fake", "fake-vl")
    path.unlink()
    assert not store.has_live_consent("local-fake", "fake-vl")
    assert store.get("sess-1") is None


def test_local_process_policy_overrides_cloud_opt_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider = RecordingProvider()
    broker, store, _, _ = _broker(tmp_path, provider)
    store.grant("sess-1", _consent())
    monkeypatch.setenv("SKYNET_NETWORK_POLICY", "local_only")
    response = broker.handle_request(_request().to_wire())
    assert response["error"]["code"] == "cloud_disabled"
    assert not provider.requests
    assert store.usage("sess-1") == 0


def test_broker_refuses_any_attached_descriptor(tmp_path: Path) -> None:
    import socket

    from skynet_agent.transport import JsonlConnection

    provider = RecordingProvider()
    broker, store, _, _ = _broker(tmp_path, provider)
    store.grant("sess-1", _consent())
    broker.start()
    try:
        with socket.socket(socket.AF_UNIX) as client, open("/dev/null", "rb") as dummy:
            client.settimeout(2)
            client.connect(str(broker.socket_path))
            conn = JsonlConnection(client)
            conn.send_frame(_request().to_wire(), fds=[dummy.fileno()])
            with conn.recv_frame() as reply:
                assert reply.value["error"]["code"] == "descriptors_forbidden"
        assert not provider.requests
        assert store.usage("sess-1") == 0
    finally:
        broker.stop()


def test_broker_requires_metadata_first_and_rechecks_before_delivery(tmp_path: Path) -> None:
    import socket

    from skynet_agent.transport import JsonlConnection

    provider = RecordingProvider()
    broker, store, _, _ = _broker(tmp_path, provider)
    store.grant("sess-1", _consent())
    request = _request()
    review = request.review()
    assert not {"image_base64", "instruction", "history", "target"} & review.keys()
    broker.start()
    try:
        for code in ("invalid_request", "review_mismatch", "consent_revoked"):
            with socket.socket(socket.AF_UNIX) as client:
                client.settimeout(2)
                client.connect(str(broker.socket_path))
                conn = JsonlConnection(client)
                if code != "invalid_request":
                    conn.send_frame({"op": "cloud.review", "review": review})
                    with conn.recv_frame() as reply:
                        assert reply.value == {"approved": request.frame_sha256}
                    assert store.usage("sess-1") == 0
                if code == "consent_revoked":
                    broker.revoke("sess-1")
                payload = request.to_wire()
                if code == "review_mismatch":
                    payload["roi"] = [11, 20, 100, 50]
                conn.send_frame(payload)
                with conn.recv_frame() as reply:
                    assert reply.value["error"]["code"] == code
                assert not provider.requests
                assert store.usage("sess-1") == 0
    finally:
        broker.stop()


def test_agent_start_requires_only_loopback(monkeypatch: pytest.MonkeyPatch) -> None:
    from skynet_agent.cli import _require_local_network

    def interfaces(*_args: Any, **_kwargs: Any) -> str:
        return "header\nheader\nlo: 0\neth0: 0\n"

    monkeypatch.setattr(Path, "read_text", interfaces)
    with pytest.raises(RuntimeError, match="loopback-only"):
        _require_local_network()
