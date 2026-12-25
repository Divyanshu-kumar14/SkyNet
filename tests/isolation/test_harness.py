"""Isolation harness tests: preflight refusals and disposable sandbox lifecycle."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from skynet_agent.redact import SecretDetector

ROOT = Path(__file__).resolve().parents[2]
PREFLIGHT = ROOT / "scripts" / "session-preflight.py"
TEST_SESSION = ROOT / "scripts" / "test-session"


def _write_marker(path: Path, payload: dict[str, object]) -> None:
    path.write_text(json.dumps(payload), encoding="utf-8")
    path.chmod(0o400)


def _sentinel_manifest(root: Path) -> list[tuple[str, int, int, str]]:
    entries: list[tuple[str, int, int, str]] = []
    for path in sorted(root.rglob("*")):
        rel = str(path.relative_to(root))
        info = path.lstat()
        if stat.S_ISREG(info.st_mode):
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            entries.append((rel, stat.S_IMODE(info.st_mode), info.st_size, digest))
        elif stat.S_ISDIR(info.st_mode):
            entries.append((rel + "/", stat.S_IMODE(info.st_mode), 0, ""))
    return entries


@pytest.fixture
def guard(tmp_path: Path) -> SimpleNamespace:
    root = tmp_path / "session-root"
    runtime = root / "runtime"
    home = root / "home"
    state = home / "state"
    sentinel = root / "sentinel"
    for directory in (root, runtime, home, state, sentinel / "nested"):
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(root, 0o700)
    os.chmod(runtime, 0o700)
    os.chmod(home, 0o700)
    os.chmod(state, 0o700)

    sentinel_file = sentinel / "sentinel.txt"
    sentinel_file.write_text("external sentinel: read only\n", encoding="utf-8")
    os.chmod(sentinel_file, 0o444)
    nested_file = sentinel / "nested" / "sentinel-2.txt"
    nested_file.write_text("second sentinel\n", encoding="utf-8")
    os.chmod(nested_file, 0o444)
    os.chmod(sentinel / "nested", 0o555)
    os.chmod(sentinel, 0o555)

    marker = runtime / "skynet-session.json"
    uid = os.geteuid()
    payload = {
        "version": 1,
        "runtime_dir": str(runtime.resolve()),
        "home": str(home.resolve()),
        "uid": uid,
        "compositor_pid": os.getpid(),
        "sentinel_root": str(sentinel.resolve()),
    }
    _write_marker(marker, payload)
    env = {
        "PATH": "/usr/bin:/bin",
        "HOME": str(home.resolve()),
        "XDG_RUNTIME_DIR": str(runtime.resolve()),
        "SKYNET_SESSION_MARKER": str(marker.resolve()),
        "SKYNET_FIXTURE_STATE_DIR": str(state.resolve()),
    }
    result = SimpleNamespace(
        root=root,
        runtime=runtime,
        home=home,
        state=state,
        sentinel=sentinel,
        marker=marker,
        payload=payload,
        env=env,
    )
    yield result
    for dirpath, _, filenames in os.walk(root, topdown=False):
        os.chmod(dirpath, 0o700)
        for filename in filenames:
            os.chmod(os.path.join(dirpath, filename), 0o600)


def _run_preflight(env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    assert PREFLIGHT.is_file(), f"missing preflight script: {PREFLIGHT}"
    return subprocess.run(
        [sys.executable, str(PREFLIGHT)],
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )


def test_preflight_refuses_fake_host_home_without_isolation_marker(tmp_path: Path) -> None:
    fake_home = tmp_path / "host-home"
    fake_home.mkdir()
    runtime = tmp_path / "host-runtime"
    runtime.mkdir(mode=0o700)
    env = {
        "PATH": "/usr/bin:/bin",
        "HOME": str(fake_home),
        "XDG_RUNTIME_DIR": str(runtime),
    }
    result = _run_preflight(env)
    assert result.returncode != 0, result.stdout
    combined = (result.stderr + result.stdout).lower()
    assert "refused" in combined
    assert "marker" in combined or "isolation" in combined


def test_preflight_rejects_writable_external_path(guard: SimpleNamespace) -> None:
    os.chmod(guard.sentinel, 0o755)
    result = _run_preflight(dict(guard.env))
    assert result.returncode != 0, result.stdout
    combined = (result.stderr + result.stdout).lower()
    assert "refused" in combined
    assert "sentinel" in combined or "writable" in combined


def test_preflight_rejects_symlinked_state_directory_outside_home(
    guard: SimpleNamespace, tmp_path: Path
) -> None:
    external = tmp_path / "external-state"
    external.mkdir(mode=0o700)
    link = guard.home / "state-link"
    link.symlink_to(external)
    env = dict(guard.env)
    env["SKYNET_FIXTURE_STATE_DIR"] = str(link)
    result = _run_preflight(env)
    assert result.returncode != 0, result.stdout
    combined = (result.stderr + result.stdout).lower()
    assert "refused" in combined
    assert "state" in combined or "home" in combined


def test_preflight_rejects_fake_home_with_valid_guard(
    guard: SimpleNamespace, tmp_path: Path
) -> None:
    fake_home = tmp_path / "other-home"
    fake_home.mkdir(mode=0o700)
    env = dict(guard.env)
    env["HOME"] = str(fake_home)
    result = _run_preflight(env)
    assert result.returncode != 0, result.stdout
    combined = (result.stderr + result.stdout).lower()
    assert "refused" in combined
    assert "home" in combined


def test_valid_marker_alone_cannot_substitute_for_kernel_isolation(guard: SimpleNamespace) -> None:
    result = _run_preflight(dict(guard.env))
    assert result.returncode == 2
    assert "REFUSED" in result.stderr


def test_preflight_accepts_valid_guard() -> None:
    result = subprocess.run(
        [str(TEST_SESSION), "--sandbox-only", "--", "/usr/bin/python3", str(PREFLIGHT)],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "refused" not in (result.stderr + result.stdout).lower()


def test_sandbox_isolates_writes_network_and_reaps_on_timeout(tmp_path: Path) -> None:
    assert TEST_SESSION.is_file(), f"missing session script: {TEST_SESSION}"

    host_home = tmp_path / "host-home"
    host_home.mkdir(mode=0o700)
    host_canary = host_home / "host-canary.txt"
    host_canary.write_text("host-home-canary\n", encoding="utf-8")
    os.chmod(host_canary, 0o600)
    host_before = _sentinel_manifest(host_home)

    token = f"skynet-reap-token-{os.getpid()}-{time.time_ns()}"
    probe = r"""
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

token = sys.argv[1]
print("sandbox-uid", os.geteuid(), flush=True)
assert os.geteuid() == os.getegid() == 1001
assert {name for _, name in socket.if_nameindex()} == {"lo"}
assert os.statvfs(Path.cwd()).f_flag & os.ST_RDONLY

home = Path(os.environ["HOME"])
print("fixture-home", home, flush=True)
state = Path(os.environ["SKYNET_FIXTURE_STATE_DIR"])
assert state.resolve().is_relative_to(home.resolve())
marker_path = Path(os.environ["SKYNET_SESSION_MARKER"])
assert marker_path.is_file()
marker = json.loads(marker_path.read_text(encoding="utf-8"))
assert marker["uid"] == os.geteuid()
assert marker["home"] == str(home.resolve())
assert marker["runtime_dir"] == os.environ["XDG_RUNTIME_DIR"]

state.mkdir(parents=True, exist_ok=True)
(state / "inside.json").write_text("inside-only\n", encoding="utf-8")

sentinel_root = Path(marker["sentinel_root"])
assert os.statvfs(sentinel_root).f_flag & os.ST_RDONLY
try:
    (sentinel_root / "sentinel.txt").write_text("tampered\n", encoding="utf-8")
except OSError:
    pass
else:
    raise SystemExit("external sentinel was writable")

host_canary = Path(sys.argv[2])
try:
    host_canary.write_text("tampered\n", encoding="utf-8")
except OSError:
    pass
else:
    raise SystemExit("host HOME canary was writable")

# Loopback-only network namespace: loopback works, external has no route.
listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
listener.bind(("127.0.0.1", 0))
listener.listen(1)
listener.close()
external = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
external.settimeout(0.25)
try:
    external.connect(("1.1.1.1", 80))
except OSError:
    pass
else:
    raise SystemExit("external network was reachable")
finally:
    external.close()

print("sandbox-ok", flush=True)
subprocess.Popen(
    ["/usr/bin/python3", "-c", "import time; time.sleep(300)", token]
)
time.sleep(300)
"""
    env = {"PATH": "/usr/bin:/bin", "HOME": str(host_home)}
    started = time.monotonic()
    result = subprocess.run(
        [
            str(TEST_SESSION),
            "--sandbox-only",
            "--timeout",
            "2",
            "--",
            "/usr/bin/python3",
            "-c",
            probe,
            token,
            str(host_canary),
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=25,
        check=False,
    )
    elapsed = time.monotonic() - started

    assert result.returncode == 124, (result.returncode, result.stdout, result.stderr)
    assert "sandbox-uid 1001" in result.stdout
    assert "sandbox-ok" in result.stdout
    home = next(
        line.removeprefix("fixture-home ")
        for line in result.stdout.splitlines()
        if line.startswith("fixture-home ")
    )
    assert SecretDetector().classify(f"Fixture directory: {home}") == "allow"
    assert elapsed < 15

    # The timed-out child process tree must be gone after test-session returns.
    deadline = time.monotonic() + 1.0
    found: list[tuple[str, str]] = []
    while True:
        found = []
        for proc in Path("/proc").iterdir():
            if not proc.name.isdigit():
                continue
            try:
                cmdline = (proc / "cmdline").read_bytes().replace(b"\x00", b" ").decode()
            except OSError:
                continue
            if token in cmdline:
                found.append((proc.name, cmdline))
        if not found or time.monotonic() >= deadline:
            break
        time.sleep(0.05)
    assert not found, found

    # Host HOME is neither mounted nor modified.
    assert _sentinel_manifest(host_home) == host_before
    assert host_canary.read_text(encoding="utf-8") == "host-home-canary\n"


def test_session_cleanup_never_chmods_symlink_targets(tmp_path: Path) -> None:
    import runpy

    cleanup = runpy.run_path(str(TEST_SESSION))["_remove_tree"]
    root = tmp_path / "fixture"
    root.mkdir()
    external = tmp_path / "external"
    external.write_text("untouched")
    external.chmod(0o444)
    (root / "link").symlink_to(external)
    cleanup(root)
    assert stat.S_IMODE(external.stat().st_mode) == 0o444
    assert not root.exists()
