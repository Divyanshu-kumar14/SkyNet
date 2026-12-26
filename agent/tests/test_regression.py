import json
from copy import deepcopy
from pathlib import Path

import pytest

from skynet_agent.eval.regression import compare, main, summarize

ROOT = Path(__file__).resolve().parents[2] / "results"
FILES = [str(ROOT / name) for name in ("phase2-task11-runs.json", "click-loop-jedi-200.json")]


def evidence():
    return [json.loads(Path(p).read_text()) for p in FILES]


def test_historical_evidence(capsys):
    assert main(FILES) == 0
    raw = capsys.readouterr().out
    assert "recipient" not in raw and "agent_error" not in raw
    report = json.loads(raw)
    assert report["status"] == "summary"
    data = report["current"]
    assert (data["successes"], data["total_model_calls"], data["peak_vram_mib"]) == (19, 46, 4707)
    assert data["stages"]["click_loop_ms"]["p95"] == 1741.37
    assert main([*FILES, "--baseline", *FILES]) == 0
    assert json.loads(capsys.readouterr().out)["regressions"] == []


def test_regressions_are_independent():
    base = summarize(*evidence())
    current = deepcopy(base)
    current["wins"]["t06-compose"] -= 1
    current["wins"]["t07-draft"] += 1
    current["stages"]["model_latency_ms"]["p95"] *= 1.11
    current["task_ms"]["p50"] *= 1.09
    current["failed_attempts"] += 1
    assert compare(base, current) == ["t06-compose", "failed_attempts", "model_latency_ms.p95"]


@pytest.mark.parametrize("case", ["missing", "duplicate", "nan", "rescue", "run", "gpu", "calls"])
def test_reject_bad_evidence(case):
    tasks, clicks = evidence()
    rows = tasks["tasks"]["t06-compose"]["records"]
    if case == "missing":
        clicks["samples"].pop()
    elif case == "duplicate":
        clicks["samples"][0] = clicks["samples"][1]
    elif case == "nan":
        clicks["samples"][0]["model_latency_ms"] = float("nan")
    elif case == "rescue":
        rows[0]["manual_rescue"] = True
    elif case == "run":
        rows[0]["run"] = 2
    elif case == "gpu":
        clicks["environment"]["gpu"] = "other"
    else:
        rows[0]["model_calls"] = True
    with pytest.raises(ValueError):
        summarize(tasks, clicks)


def test_exit_codes(tmp_path, capsys):
    tasks, _ = evidence()
    tasks["environment"]["peak_sampled_vram_mib"] += 1
    path = tmp_path / "candidate.json"
    path.write_text(json.dumps(tasks))
    args = [str(path), FILES[1], "--baseline", *FILES]
    assert main(args) == 1
    assert json.loads(capsys.readouterr().out)["regressions"] == ["peak_vram_mib"]
    tasks["confirmation_provenance"] = "changed"
    path.write_text(json.dumps(tasks))
    with pytest.raises(SystemExit) as error:
        main(args)
    assert error.value.code == 2
