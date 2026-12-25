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
