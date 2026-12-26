"""Regression tests for packaging metadata, unit hygiene, and first-run model setup."""

from __future__ import annotations

import os
import subprocess
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_pyproject_declares_mit_license_and_packaging_notices_exist() -> None:
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert pyproject["project"]["license"] == "MIT"
    assert pyproject["project"]["license-files"] == ["LICENSE"]
    notices = (ROOT / "packaging/THIRD-PARTY-NOTICES.md").read_text(encoding="utf-8")
    for needle in ("av.libs/", "LGPL-3.0", "libx265", "MPL-2.0"):
        assert needle in notices


def test_pkgbuild_and_units_avoid_stale_paths_and_keep_broker_inactive() -> None:
    pkgbuild = (ROOT / "packaging/PKGBUILD").read_text(encoding="utf-8")
    assert "PYTHONDONTWRITEBYTECODE=1" in pkgbuild
    assert "PYTHONNOUSERSITE=1" in pkgbuild
    assert "uv build --wheel --no-sources" in pkgbuild
    assert "THIRD-PARTY-NOTICES.md" in pkgbuild
    assert "licenses/skynet-cloud-broker/LICENSE" in pkgbuild
    install_hooks = (ROOT / "packaging/skynet.install").read_text(encoding="utf-8")
    assert "post_upgrade()" in install_hooks
    assert "post_remove()" in install_hooks
    broker_unit = (ROOT / "config/skynet-cloud-broker.service").read_text(encoding="utf-8")
    assert "PYTHONPATH=/usr/lib/skynet" not in broker_unit
    llama_unit = (ROOT / "config/llama-server.service").read_text(encoding="utf-8")
    assert "Task 19" not in llama_unit


def test_setup_models_preflight_fails_without_runtime_or_dropin(tmp_path: Path) -> None:
    script = ROOT / "scripts/setup-models"
    assert os.access(script, os.X_OK)
    text = script.read_text(encoding="utf-8")
    assert "10-skynet-models.conf" in text and "rm -f" not in text
    assert "curl " not in text

    home = tmp_path / "home"
    runtime = tmp_path / "run"
    home.mkdir(mode=0o700)
    runtime.mkdir(mode=0o700)
    env = {
        "PATH": "/usr/bin:/bin",
        "HOME": str(home),
        "XDG_RUNTIME_DIR": str(runtime),
    }
    dry = subprocess.run([str(script), "--dry-run"], env=env, capture_output=True, text=True)
    assert dry.returncode == 0, dry.stderr
    assert "GUI-Owl-1.5-4B-Instruct" in dry.stdout

    missing_rt = subprocess.run([str(script), "--yes"], env=env, capture_output=True, text=True)
    assert missing_rt.returncode != 0
    assert "llama-server" in missing_rt.stderr
    assert not (home / ".config/systemd/user/llama-server.service.d").exists()
