import json
from pathlib import Path

import pytest

from skynet_agent.cli import main


def test_status_has_no_local_fallback(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    missing = tmp_path / "absent.sock"
    assert main(["status", "--json", "--agent-socket", str(missing)]) == 1
    reply = json.loads(capsys.readouterr().out)
    assert reply["ok"] is False and reply["error"]["code"] == "ipc_error"
    assert not missing.exists()


def test_serve_refuses_routed_namespace_before_binding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("skynet_agent.cli.network_namespace_isolated", lambda: False)
    path = tmp_path / "agent.sock"
    assert main(["serve", "--agent-socket", str(path)]) == 2
    assert not path.exists()
