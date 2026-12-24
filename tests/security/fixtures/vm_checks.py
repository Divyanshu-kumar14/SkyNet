"""Task 15 VM-only UID, lock refusal and dummy crash checks. See the matrix."""

import ctypes
import errno
import json
import mmap
import os
import pwd
import resource
import signal
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path


def boundary():
    if (
        not __debug__
        or os.geteuid() != 0
        or sys.argv[1:] != ["--disposable-vm"]
        or {name for _, name in socket.if_nameindex()} != {"lo"}
    ):
        raise SystemExit("requires isolated loopback in a disposable VM")
    subprocess.run(["systemd-detect-virt", "--vm"], check=True)
    assert os.statvfs(__file__).f_flag & os.ST_RDONLY
    return Path(__file__).read_bytes()


def other_uid(work, uid):
    # A root client can reach the mode-0600 socket without weakening its permissions.
    # The server still has to reject this peer based on the real kernel credentials.
    with subprocess.Popen(
        [Path(__file__).resolve().parents[3] / "rt_fixture", "peer"],
        user=uid,
        group=uid,
        extra_groups=[],
        cwd=work,
        env={"HOME": str(work)},
    ) as server:
        try:
            path = work / "peer.sock"
            deadline = time.monotonic() + 5
            while not path.exists():
                assert server.poll() is None and time.monotonic() < deadline
                time.sleep(0.02)
            assert path.stat().st_uid == uid and path.stat().st_mode & 0o777 == 0o600
            with socket.socket(socket.AF_UNIX) as client:
                client.settimeout(3)
                client.connect(str(path))
                response = json.loads(client.recv(4096))
                assert response["error"]["code"] == "unauthorized_peer"
                assert response["error"]["message"] == f"peer uid 0 rejected; expected {uid}"
                assert client.recv(1) == b""
            assert server.wait(timeout=3) == 0
        finally:
            if server.poll() is None:
                server.kill()
    print(f"RT-10 UID 0 rejected and disconnected by UID {uid}")


def artifacts(work):
    roots = [
        work,
        Path("/var/crash"),
        Path("/var/lib/systemd/coredump"),
        Path("/var/lib/apport/coredump"),
    ]
    return {
        p: (p.stat().st_size, p.stat().st_mtime_ns)
        for root in roots
        if root.exists()
        for p in root.rglob("*")
        if p.is_file()
    }


def dummy_worker(work, uid):
    os.chdir(work)
    os.setgroups([])
    os.setgid(uid)
    os.setuid(uid)
    libc = ctypes.CDLL(None, use_errno=True)
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    assert libc.prctl(4, 0, 0, 0, 0) == 0  # PR_SET_DUMPABLE
    assert libc.prctl(3, 0, 0, 0, 0) == 0  # PR_GET_DUMPABLE
    assert resource.getrlimit(resource.RLIMIT_CORE) == (0, 0)
    resource.setrlimit(resource.RLIMIT_MEMLOCK, (4096, 4096))
    size = 8 * 1024 * 1024
    with mmap.mmap(-1, size, flags=mmap.MAP_PRIVATE | mmap.MAP_ANONYMOUS) as pages:
        address = ctypes.c_void_p(ctypes.addressof(ctypes.c_char.from_buffer(pages)))
        assert libc.mlock(address, size) == -1 and ctypes.get_errno() == errno.ENOMEM
        # Never put even a dummy frame into an unlocked buffer.
    print(
        "Fixture lock refused, capture declined. Both core limits and dumpable are zero.",
        flush=True,
    )
    os.abort()


if __name__ == "__main__":
    sentinel = boundary()
    uid = next(i for i in range(60050, 60100) if i not in {u.pw_uid for u in pwd.getpwall()})
    with tempfile.TemporaryDirectory() as directory:
        work = Path(directory)
        os.chown(work, uid, uid)
        other_uid(work, uid)
        before = artifacts(work)
        sys.stdout.flush()
        pid = os.fork()
        if pid == 0:
            dummy_worker(work, uid)
            os._exit(1)
        _, status = os.waitpid(pid, 0)
        assert os.WIFSIGNALED(status) and os.WTERMSIG(status) == signal.SIGABRT
        assert not os.WCOREDUMP(status)
        time.sleep(2)
        assert artifacts(work) == before
        print("Dummy SIGABRT, no core flag or new/changed monitored crash files")
    assert boundary() == sentinel
