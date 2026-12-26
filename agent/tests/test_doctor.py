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
