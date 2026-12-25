#!/usr/bin/env python3
"""End-state checker for T04: isolated PipeWire fixture volume is 40%."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tasks.setup.common import checker_args, load_state, resolve_state_dir  # noqa: E402

WPCTL = ROOT / "tests" / "fixtures" / "pipewire" / "wpctl"
UNAVAILABLE = (
    "unavailable: isolated PipeWire fixture state is missing; "
    "requires provisioned isolated PipeWire fixture or a VM/hardware lane "
    "(host audio must never be touched)"
)


def main() -> int:
    args = checker_args(__doc__ or "T04 checker")
    try:
        state_dir = resolve_state_dir(args)
        state_path = state_dir / "pipewire.json"
        if not state_path.is_file() or state_path.is_symlink():
            raise ValueError(UNAVAILABLE)
        state = load_state(state_dir, "pipewire.json")
        if state.get("scenario") != "pipewire-isolated":
            raise ValueError("unexpected PipeWire fixture scenario")
        if state.get("isolated") is not True or state.get("backend") != "isolated-fixture":
            raise ValueError("PipeWire state is not from the isolated fixture")
        if state.get("host_touched") is True:
            raise ValueError("fixture reported host PipeWire/audio access")
        sink = state.get("virtual_sink")
        if not isinstance(sink, dict) or sink.get("virtual") is not True:
            raise ValueError("audio sink is not a virtual isolated fixture device")
        if sink.get("name") != "skynet_fixture_sink" or sink.get("kind") != "audio-sink":
            raise ValueError("unexpected virtual audio sink identity")
        if state.get("default_sink") != "skynet_fixture_sink":
            raise ValueError("default sink is not the isolated fixture sink")
        volume = state.get("volume")
        if isinstance(volume, bool) or not isinstance(volume, (int, float)):
            raise ValueError(f"volume is not numeric: {volume!r}")
        if abs(float(volume) - 0.40) > 0.005 + 1e-9:
            raise ValueError(f"volume is {float(volume):.3f}, expected 0.400 ± 0.005")
        if state.get("muted") is True:
            raise ValueError("isolated fixture sink is muted")
        events = state.get("events")
        if not isinstance(events, list) or not any(
            isinstance(event, dict)
            and event.get("action") == "set-volume"
            and isinstance(event.get("volume"), (int, float))
            and not isinstance(event.get("volume"), bool)
            and abs(float(event["volume"]) - 0.40) <= 0.005 + 1e-9
            for event in events
        ):
            raise ValueError("no set-volume event reaches 0.40")
        if not WPCTL.is_file():
            raise ValueError("isolated wpctl fixture tool is missing")
        env = {
            "PATH": "/usr/bin:/bin",
            "SKYNET_FIXTURE_STATE_DIR": str(state_dir),
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
        }
        completed = subprocess.run(
            [sys.executable, str(WPCTL), "get-volume", "@DEFAULT_AUDIO_SINK@"],
            env=env,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if completed.returncode != 0:
            raise ValueError(f"isolated wpctl failed: {completed.stderr.strip()}")
        reported = completed.stdout.strip()
        if reported != "Volume: 0.40":
            raise ValueError(f"isolated wpctl reports {reported!r}, expected 'Volume: 0.40'")
    except Exception as exc:  # noqa: BLE001 - checker reports every failure
        print(f"t04-volume-fixture: FAIL: {exc}", file=sys.stderr)
        return 1
    print("t04-volume-fixture: PASS isolated sink volume 0.40")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
