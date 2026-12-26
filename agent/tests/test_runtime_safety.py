import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from skynet_agent import cli, doctor, service
from skynet_agent.protocol import ProtocolError


@pytest.mark.parametrize(
    "chunks,expected",
    [
        ([b'{"command":"stop",', b'"ok":true}\n'], True),
        ([b'{"command":"status","ok":true}\n'], False),
        ([b'{"command":"stop","ok":false}\n'], False),
        ([b'{"command":"stop","ok":1}\n'], False),
        ([b'{"ok":true}\n'], False),
        ([b""], False),
        ([b"bad\n"], False),
        ([b"x" * 4096], False),
    ],
)
def test_stop_needs_complete_positive_reply(monkeypatch, chunks, expected):
    class Peer:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def connect(self, path):
            pass

        def settimeout(self, t):
            pass

        def sendall(self, payload):
            assert payload == b"stop\n"

        def recv(self, size):
            return chunks.pop(0)

    monkeypatch.setattr(service.socket, "socket", lambda *_: Peer())
    monkeypatch.setattr(service, "verify_same_uid", lambda _: None)
    assert service._send_stop(Path("test"), b"stop\n", 1) is expected

    def reject(_):
        raise ProtocolError("unauthorized_peer", "rejected", fatal=True)

    monkeypatch.setattr(service, "verify_same_uid", reject)
    assert not service._send_stop(Path("test"), b"stop\n", 1)


def test_both_stop_channels_start_before_either_ack(monkeypatch):
    barrier = threading.Barrier(2, timeout=2)

    def send(path, payload, timeout):
        barrier.wait()
        return path == Path("independent")

    monkeypatch.setattr(service, "_send_stop", send)
    assert service.signal_daemon_stop(
        control_socket=Path("main"), stop_socket=Path("independent")
    ) == {"control_notified": False, "stop_notified": True}


def test_cli_does_not_claim_stop_on_agent_only_pause(monkeypatch, capsys):
    monkeypatch.setattr(
        cli, "send_agent_request", lambda *a, **k: {"ok": True, "result": {"stopped": False}}
    )
    assert cli.main(["stop", "--agent-socket", "test"]) == 1
    assert "unconfirmed" in capsys.readouterr().err


@pytest.mark.parametrize("case", ["ok", "wrong", "restarted", "hash", "duplicate"])
def test_doctor_pinned_peer(monkeypatch, case):
    manifest = SimpleNamespace(
        weights_file="weights",
        mmproj_file="projector",
        weights_sha256="a" * 64,
        mmproj_sha256="b" * 64,
    )
    monkeypatch.setattr(doctor, "resolve_models_lock", lambda: Path("test"))
    monkeypatch.setattr(doctor, "default_model_id", lambda _: "model")
    monkeypatch.setattr(doctor, "load_model_manifest", lambda *_: manifest)
    monkeypatch.setattr(doctor, "default_socket_path", lambda: Path("sock"))
    monkeypatch.setattr(doctor, "default_models_dir", lambda: Path("/private"))
    args = b"/bin/llama-server\0-m\0/private/weights\0--mmproj\0/private/projector\0"
    if case == "wrong":
        args = args.replace(b"weights", b"other")
    if case == "duplicate":
        args += b"-m\0/private/other\0"
    peers = iter([(1, args), (2 if case == "restarted" else 1, args)])
    monkeypatch.setattr(doctor, "_model_peer_snapshot", lambda _: next(peers))

    def verify(*_):
        if case == "hash":
            raise ValueError("/private/weights")

    monkeypatch.setattr(doctor, "verify_model_files", verify)
    result = doctor._check_model_identity()
    assert result["status"] == ("pass" if case == "ok" else "fail")
    assert "/private" not in str(result)
    if case == "ok":
        assert result["in_memory_verified"] is False


def test_audit_error_cannot_suppress_daemon_stop(monkeypatch, tmp_path):
    calls = []

    def broken(*args, **kwargs):
        raise OSError("disk full")

    def signal(**kwargs):
        calls.append(kwargs)
        return {"control_notified": True, "stop_notified": False}

    monkeypatch.setattr(service, "signal_daemon_stop", signal)
    agent = service.AgentService(
        agent_socket=tmp_path / "agent",
        daemon_socket=tmp_path / "daemon",
        control_socket=tmp_path / "control",
        audit=SimpleNamespace(append_event=broken),
    )
    with pytest.raises(OSError, match="disk full"):
        agent.dispatch("test", "agent.stop", {})
    assert agent._stopped_flag.is_set()
    assert len(calls) == 1
