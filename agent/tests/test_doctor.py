from pathlib import Path

import pytest

from skynet_agent import doctor


def test_fragment_rejects_links_dropins_and_pending_reload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    unit = "skynetd.service"
    fragment = tmp_path / "systemd/user" / unit
    fragment.parent.mkdir(parents=True)
    fragment.write_text("[Service]\nPrivateNetwork=yes\n")
    fields = {
        "LoadState": "loaded",
        "FragmentPath": str(fragment),
        "NeedDaemonReload": "no",
        "DropInPaths": "",
    }
    assert doctor._installed_fragment(unit, fields)
    assert not doctor._installed_fragment(unit, fields | {"NeedDaemonReload": "yes"})
    assert not doctor._installed_fragment(unit, fields | {"DropInPaths": "override.conf"})
    source = fragment.rename(tmp_path / "checkout.service")
    fragment.symlink_to(source)
    assert not doctor._installed_fragment(unit, fields)


def test_installation_reports_unavailable_manager_and_redacts_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    monkeypatch.delenv("STATE_DIRECTORY", raising=False)
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    monkeypatch.setenv("PATH", str(tmp_path))
    report = doctor._check_installation(strict=True)
    assert report["status"] == "fail" and not report["units"]
    assert report["journal_dir"] == str(tmp_path / "skynet/daemon-journal")
    assert report["state_dir"] == str(tmp_path / "skynet")
    redacted = doctor._redact_value(report, doctor._build_redaction_replacements())
    assert str(tmp_path) not in str(redacted)
    assert redacted["journal_dir"] == "<state>/skynet/daemon-journal"


@pytest.mark.parametrize(
    ("status", "issues"),
    [
        ({}, []),
        (
            {"healthy": False, "stopped": True, "state": "paused"},
            ["emergency stop active; review the stop state before resuming"],
        ),
        (
            {"healthy": False, "in_doubt": True, "state": "paused"},
            ["agent has an unresolved action; review recovery status"],
        ),
        ({"healthy": False, "state": "paused"}, ["agent runtime is paused"]),
        (
            {"state_dir": "/unexpected"},
            ["agent state or journal path disagrees with the CLI"],
        ),
    ],
)
def test_installed_agent_reports_health_and_path_issues_separately(
    tmp_path: Path, status: dict[str, object], issues: list[str]
) -> None:
    state = tmp_path / "skynet"
    journal = state / "daemon-journal"
    result = {
        "running": True,
        "healthy": True,
        "state_dir": str(state),
        "journal_dir": str(journal),
    }
    assert (
        doctor._installed_agent_issues(
            {"ok": True, "result": result | status}, state=state, journal=journal
        )
        == issues
    )


def test_doctor_reports_hardening_attestation_status(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(doctor, "_find_binary", lambda *args, **kwargs: Path("/usr/bin/skynetd"))
    monkeypatch.setattr(
        doctor,
        "_run_short",
        lambda *args, **kwargs: (
            0,
            '{"ok":true,"dumpable":0,"rlimit_core_soft":0,"rlimit_core_hard":0,'
            '"memlock_soft":65536,"memlock_hard":65536,"sensitive_mlock_ok":true}',
            "",
        ),
    )
    assert doctor._check_hardening()["status"] == "pass"

    monkeypatch.setattr(
        doctor,
        "_run_short",
        lambda *args, **kwargs: (
            0,
            '{"ok":true,"dumpable":1,"rlimit_core_soft":0,"rlimit_core_hard":0,'
            '"memlock_soft":65536,"memlock_hard":65536,"sensitive_mlock_ok":true}',
            "",
        ),
    )
    assert doctor._check_hardening()["status"] == "fail"


def test_installation_allows_absent_optional_cloud_broker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = tmp_path / "config"
    unit_dir = config / "systemd/user"
    unit_dir.mkdir(parents=True)
    for unit in (
        "skynetd.service",
        "skynet-agent-local.service",
        "llama-server.service",
    ):
        (unit_dir / unit).write_text("[Service]\nPrivateNetwork=yes\n")

    monkeypatch.setenv("XDG_CONFIG_HOME", str(config))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.delenv("STATE_DIRECTORY", raising=False)
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)

    orig_is_file = Path.is_file
    orig_access = doctor.os.access

    def fake_is_file(self: Path) -> bool:
        if self.parent == Path("/usr/bin") and self.name in {
            "skynetd",
            "skynet",
            "skynet-probe",
            "skynet-overlay",
            "skynet-model-check",
        }:
            return True
        if self.parent == Path.home() / ".local/bin" and self.name == "llama-server":
            return True
        if self == Path("/usr/bin/skynet-cloud-broker"):
            return False
        return orig_is_file(self)

    def fake_access(path: object, mode: int) -> bool:
        p = Path(str(path))
        if p.parent == Path("/usr/bin") and p.name in {
            "skynetd",
            "skynet",
            "skynet-probe",
            "skynet-overlay",
            "skynet-model-check",
        }:
            return True
        if p.parent == Path.home() / ".local/bin" and p.name == "llama-server":
            return True
        return orig_access(path, mode)

    def fake_snapshot(unit: str) -> dict[str, str]:
        if unit == "skynet-cloud-broker.service":
            return {"LoadState": "not-found", "ActiveState": "inactive"}
        return {
            "LoadState": "loaded",
            "ActiveState": "active",
            "SubState": "running",
            "MainPID": "42",
            "FragmentPath": str(unit_dir / unit),
            "DropInPaths": "",
            "NeedDaemonReload": "no",
            "InvocationID": "abc",
            "PrivateNetwork": "yes",
            "NoNewPrivileges": "yes",
            "ProtectSystem": "strict",
            "ProtectHome": "read-only",
        }

    monkeypatch.setattr(Path, "is_file", fake_is_file)
    monkeypatch.setattr(doctor.os, "access", fake_access)
    monkeypatch.setattr(doctor, "_unit_snapshot", fake_snapshot)

    report = doctor._check_installation(strict=False)
    assert report["status"] == "pass", report["issues"]
    assert report["issues"] == []
    assert report["missing_binaries"] == []


@pytest.mark.parametrize(
    ("loaded", "issue"),
    [(False, "missing, stale or overridden fragment"), (True, "sandbox exposure")],
)
def test_installation_checks_installed_broker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, loaded: bool, issue: str
) -> None:
    config = tmp_path / "config"
    unit_dir = config / "systemd/user"
    unit_dir.mkdir(parents=True)
    for unit in (
        "skynetd.service",
        "skynet-agent-local.service",
        "llama-server.service",
    ):
        (unit_dir / unit).write_text("[Service]\nPrivateNetwork=yes\n")

    monkeypatch.setenv("XDG_CONFIG_HOME", str(config))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.delenv("STATE_DIRECTORY", raising=False)
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)

    orig_is_file = Path.is_file
    orig_access = doctor.os.access

    def fake_is_file(self: Path) -> bool:
        if self.parent == Path("/usr/bin") and self.name in {
            "skynetd",
            "skynet",
            "skynet-probe",
            "skynet-overlay",
            "skynet-model-check",
            "skynet-cloud-broker",
        }:
            return True
        if self.parent == Path.home() / ".local/bin" and self.name == "llama-server":
            return True
        return orig_is_file(self)

    def fake_access(path: object, mode: int) -> bool:
        p = Path(str(path))
        if p.parent == Path("/usr/bin") and p.name in {
            "skynetd",
            "skynet",
            "skynet-probe",
            "skynet-overlay",
            "skynet-model-check",
            "skynet-cloud-broker",
        }:
            return True
        if p.parent == Path.home() / ".local/bin" and p.name == "llama-server":
            return True
        return orig_access(path, mode)

    broker = "skynet-cloud-broker.service"
    if loaded:
        (unit_dir / broker).write_text("[Service]\nNoNewPrivileges=no\n")

    def fake_snapshot(unit: str) -> dict[str, str]:
        if unit == broker and not loaded:
            return {"LoadState": "not-found", "ActiveState": "inactive"}
        fields = {
            "LoadState": "loaded",
            "ActiveState": "active",
            "SubState": "running",
            "MainPID": "42",
            "FragmentPath": str(unit_dir / unit),
            "DropInPaths": "",
            "NeedDaemonReload": "no",
            "InvocationID": "abc",
            "PrivateNetwork": "yes",
            "NoNewPrivileges": "yes",
            "ProtectSystem": "strict",
            "ProtectHome": "read-only",
        }
        if unit == broker:
            fields.update(
                ActiveState="inactive",
                UnitFileState="static",
                NetworkNamespacePath="/run/netns/skynet-cloud",
                NoNewPrivileges="no",
            )
        return fields

    monkeypatch.setattr(Path, "is_file", fake_is_file)
    monkeypatch.setattr(doctor.os, "access", fake_access)
    monkeypatch.setattr(doctor, "_unit_snapshot", fake_snapshot)

    report = doctor._check_installation(strict=False)
    assert report["status"] == "warn"
    assert f"{broker} {issue}" in report["issues"]


def test_voice_diagnostics_are_optional_and_do_not_open_audio(monkeypatch, tmp_path):
    monkeypatch.setenv("SKYNET_VOICE_MODELS_DIR", str(tmp_path))
    monkeypatch.setattr(doctor.shutil, "which", lambda name: "/bin/pw-record")
    check = doctor.check_voice()
    assert check["required"] is False
    assert check["availability"] == "setup_required"
    assert "./scripts/fetch-voice-model --yes" in check["detail"]


def test_doctor_reports_malformed_local_model_address(monkeypatch):
    monkeypatch.setenv("SKYNET_MODEL_ENDPOINT", "http://[")
    check = doctor._check_model()
    assert check["status"] == "fail"
    assert "invalid local model endpoint" in check["detail"]


def test_doctor_flags_unverified_hyprland_version_and_local_socket(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import socket as sock_mod

    runtime = tmp_path / "run"
    sock_dir = runtime / "skynet"
    sock_dir.mkdir(parents=True, mode=0o700)
    (runtime / "wayland-1").write_text("")
    llama_sock = sock_dir / "llama.sock"
    server = sock_mod.socket(sock_mod.AF_UNIX, sock_mod.SOCK_STREAM)
    server.bind(str(llama_sock))
    llama_sock.chmod(0o600)
    try:
        monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-1")
        monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime))
        monkeypatch.setenv("HYPRLAND_INSTANCE_SIGNATURE", "sig")
        monkeypatch.delenv("SKYNET_MODEL_ENDPOINT", raising=False)
        monkeypatch.delenv("SKYNET_MODEL_PATH", raising=False)
        monkeypatch.delenv("SKYNET_LLAMA_SOCKET", raising=False)
        monkeypatch.setattr(doctor.shutil, "which", lambda name: f"/usr/bin/{name}")
        monkeypatch.setattr(
            doctor, "_run_short", lambda args, **kw: (0, '{"version":"0.58.0"}', "")
        )
        wl = doctor._check_wayland_hyprland()
        assert wl["status"] == "pass"
        assert wl["hyprland_verified"] is False
        assert "0.58.0" in wl["detail"]
        model = doctor._check_model()
        assert model["mode"] == "structured_only"
        assert model["availability"] == "local_socket_present"
        assert model["socket_present"] is True
    finally:
        server.close()


def test_doctor_gpu_and_runtime_dependencies(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(doctor.shutil, "which", lambda name: None)
    gpu_missing = doctor._check_gpu()
    assert gpu_missing["status"] == "warn"
    assert gpu_missing["required"] is False
    deps_missing = doctor._check_runtime_dependencies()
    assert deps_missing["status"] == "warn"
    assert deps_missing.get("required", True) is True
    assert set(deps_missing["missing_required"]) == {"grim", "hyprctl", "systemctl"}

    monkeypatch.setattr(doctor.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(
        doctor, "_run_short", lambda args, **kw: (0, "NVIDIA RTX 3050, 620.85.02, 6144, 5800\n", "")
    )
    gpu_ok = doctor._check_gpu()
    assert gpu_ok["status"] == "pass" and gpu_ok["driver_version"] == "620.85.02"
    monkeypatch.setattr(
        doctor, "_run_short", lambda args, **kw: (0, "Old GPU, 535.10, 4096, 3800\n", "")
    )
    gpu_low = doctor._check_gpu()
    assert gpu_low["status"] == "warn" and "4096 MiB" in gpu_low["detail"]
    monkeypatch.setattr(doctor, "_run_short", lambda args, **kw: (9, "", "driver mismatch"))
    gpu_err = doctor._check_gpu()
    assert gpu_err["status"] == "warn" and "driver mismatch" in gpu_err["detail"]
    assert doctor._check_runtime_dependencies()["status"] == "pass"
