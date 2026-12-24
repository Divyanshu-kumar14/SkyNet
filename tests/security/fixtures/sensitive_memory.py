"""Check sensitive-mode prerequisites with dummy data in a disposable process."""

import ctypes
import mmap
import os
import resource
from pathlib import Path

if not __debug__ or os.geteuid() != 1001 or not os.environ.get("SKYNET_SESSION_MARKER"):
    raise SystemExit("requires disposable UID")

# RLIMIT_CORE alone does not stop a piped core handler.
libc = ctypes.CDLL(None, use_errno=True)
PR_SET_DUMPABLE, PR_GET_DUMPABLE = 4, 3
resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
assert libc.prctl(PR_SET_DUMPABLE, 0, 0, 0, 0) == 0
assert libc.prctl(PR_GET_DUMPABLE, 0, 0, 0, 0) == 0
assert resource.getrlimit(resource.RLIMIT_CORE) == (0, 0)
print("Fixture process core dumps disabled")

BUDGET = 8 * 1024 * 1024
with mmap.mmap(-1, BUDGET, flags=mmap.MAP_PRIVATE | mmap.MAP_ANONYMOUS) as pages:
    address = ctypes.c_void_p(ctypes.addressof(ctypes.c_char.from_buffer(pages)))
    if libc.mlock(address, BUDGET) == 0:
        try:
            pages[:8] = b"fixture!"
            assert libc.memset(address, 0, 8) is not None
            assert pages[:8] == bytes(8)
        finally:
            assert libc.munlock(address, BUDGET) == 0
        print("Fixture process locked and released 8 MiB")
    else:
        print("UNVERIFIED locked-memory budget unavailable, sensitive capture disabled")


# A swapfile, zram with possible writeback, and indirect mappings require
# operator verification of the actual storage stack on the disposable VM.
def encrypted_partition(entry: str) -> bool:
    fields = entry.split()
    if len(fields) < 2 or fields[1] != "partition":
        return False
    try:
        device = Path(fields[0])
        if not device.is_block_device():
            return False
        number = device.stat().st_rdev
        sysfs = Path(f"/sys/dev/block/{os.major(number)}:{os.minor(number)}")
        return (sysfs / "dm/uuid").read_text().startswith("CRYPT-")
    except OSError:
        return False


entries = Path("/proc/swaps").read_text().splitlines()[1:]
if not entries:
    print("No active swap reported by /proc/swaps")
elif all(encrypted_partition(entry) for entry in entries):
    print("All active swap partitions report dm-crypt mappings")
else:
    print("UNVERIFIED active swap requires VM encryption check, sensitive capture disabled")
