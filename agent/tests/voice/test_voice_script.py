"""Task 14 voice self-test script contract tests."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "scripts" / "test-voice"


def test_voice_self_test_script_reports_checks_and_limits() -> None:
    assert SCRIPT.is_file()
    assert os.access(SCRIPT, os.X_OK)
    result = subprocess.run(
        [str(SCRIPT), "--self-test"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["self-test"] is True
    assert payload["failed"] == 0
    assert payload["passed"] == len(payload["checks"])
    assert payload["passed"] >= 9
    for check in payload["checks"]:
        assert check["ok"] is True, check
    names = {check["name"] for check in payload["checks"]}
    assert {
        "voice_lock_pinned_mit_cpu_int8",
        "fetch_voice_model_dry_run_no_network",
        "no_consent_means_no_microphone",
        "ptt_to_action_latency_harness",
        "cancel_during_inference_prevents_action",
        "malformed_or_policy_denied_transcript_not_executed",
        "optional_listening_wake_and_mic_off",
        "listening_barge_in_and_resume_gating",
        "tts_disabled_uplink_muted_and_no_self_trigger",
        "background_podcast_30_min_zero_commands",
        "local_mode_no_audio_files_or_network",
    } <= names
    measurements = payload["measurements"]
    assert measurements["capture_stop_ms"] < 100.0
    assert measurements["ptt_to_action_ms"] < 800.0
    assert measurements["podcast_simulated_s"] >= 1800.0
    assert measurements["podcast_commands_executed"] == 0
    limitations = " ".join(payload["limitations"]).lower()
    assert "live" in limitations
    assert "tts" in limitations
    assert "injected" in limitations or "harness" in limitations
