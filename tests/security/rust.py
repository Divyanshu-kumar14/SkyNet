"""Run the same Rust assertions in a checkout or the read-only fixture."""

import os
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _run_cargo_tests(target: str, expected: tuple[str, ...]) -> None:
    if os.environ.get("SKYNET_SESSION_MARKER"):
        binary = os.environ[f"SKYNET_TEST_{target.upper()}"]
        cmd = [binary, "--exact", *expected]
    else:
        cmd = [
            "cargo",
            "test",
            "-p",
            "skynetd",
            "--test",
            target,
            "--locked",
            "--",
            "--exact",
            *expected,
        ]
    proc = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, check=False)
    output = proc.stdout + "\n" + proc.stderr
    assert proc.returncode == 0, f"cargo test {target} failed:\n{output}"
    for name in expected:
        assert f"test {name} ... ok" in proc.stdout, (
            f"expected passing test {name!r} in cargo test {target} output:\n{output}"
        )
