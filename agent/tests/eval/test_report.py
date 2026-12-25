import json
from pathlib import Path

import pytest

from skynet_agent.eval.report import _record_success, generate_report


def test_no_false_pass_from_summary_field():
    assert not _record_success({"manual_rescue": True, "success": True})
    assert not _record_success({"checker_ok": False, "success": True})
    assert not _record_success({"agent_ok": False, "success": True})
    assert not _record_success({"success": "false"})


def test_results_reproduce_and_hide_personal_paths():
    root = Path(__file__).resolve().parents[3]
    report = generate_report(root / "results")
    assert "/home/" not in report
    assert report == (root / "RESULTS.md").read_text()


def test_blocked_slot_cannot_be_counted_as_success(tmp_path):
    path = tmp_path / "run" / "suite.json"
    path.parent.mkdir()
    trial = dict(
        task="t03",
        attempts=0,
        success=False,
        checker_ok=False,
        approvals=0,
        manual_rescue=False,
        errors=["requires_snapshot_vm"],
        environment={},
    )
    data = dict(
        runs=5, planned=100, trials=[trial], session_exits=[0], successes=0, release_gate=True
    )
    path.write_text(json.dumps(data))
    report = generate_report(tmp_path)
    assert "run · BLOCKED" in report and "requires_snapshot_vm" in report
    trial["success"] = True
    path.write_text(json.dumps(data))
    with pytest.raises(ValueError, match="invalid success"):
        generate_report(tmp_path)
