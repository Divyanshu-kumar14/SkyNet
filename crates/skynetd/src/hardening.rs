//! Process-level sensitive-mode hardening and attestation.
//!
//! Setting `LimitCORE=0` alone does not prevent core collection when
//! `kernel.core_pattern` is a pipe handler (such as `systemd-coredump`).
//! Setting `PR_SET_DUMPABLE(0)` alongside `RLIMIT_CORE=(0, 0)` blocks dump
//! generation in-process, and `try_lock_sensitive_buffer` lets sensitive
//! callers decline capture when `RLIMIT_MEMLOCK` cannot hold locked pages.

use std::io;
use std::ptr;

use serde::Serialize;

/// Frame-sized buffer (~1080p RGBA) used when attesting whether `RLIMIT_MEMLOCK`
/// can hold sensitive frames without falling back to unlocked pages.
pub const SENSITIVE_MLOCK_PROBE_BYTES: usize = 8 * 1024 * 1024;

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
pub struct SensitiveAttestation {
    pub dumpable: i32,
    pub rlimit_core_soft: u64,
    pub rlimit_core_hard: u64,
    pub memlock_soft: u64,
    pub memlock_hard: u64,
    pub sensitive_mlock_ok: bool,
}

fn read_rlimit(resource: libc::__rlimit_resource_t) -> io::Result<(u64, u64)> {
    let mut limit = libc::rlimit {
        rlim_cur: 0,
        rlim_max: 0,
    };
    let rc = unsafe { libc::getrlimit(resource, &mut limit) };
    if rc != 0 {
        return Err(io::Error::last_os_error());
    }
    Ok((limit.rlim_cur, limit.rlim_max))
}

/// Attempt to map and lock `bytes` of private anonymous memory without writing
/// any payload bytes. Returns `Ok(false)` on `ENOMEM` (or `EPERM`) so callers
/// decline sensitive capture rather than copying frames into unlocked pages.
pub fn try_lock_sensitive_buffer(bytes: usize) -> io::Result<bool> {
    if bytes == 0 {
        return Ok(true);
    }
    let ptr = unsafe {
        libc::mmap(
            ptr::null_mut(),
            bytes,
            libc::PROT_READ | libc::PROT_WRITE,
            libc::MAP_PRIVATE | libc::MAP_ANONYMOUS,
            -1,
            0,
        )
    };
    if ptr == libc::MAP_FAILED {
        return Err(io::Error::last_os_error());
    }
    let locked = unsafe { libc::mlock(ptr, bytes) };
    let lock_err = (locked != 0).then(io::Error::last_os_error);
    if locked == 0 {
        unsafe {
            let _ = libc::munlock(ptr, bytes);
        }
    }
    unsafe {
        let _ = libc::munmap(ptr, bytes);
    }
    match lock_err {
        None => Ok(true),
        Some(err) if matches!(err.raw_os_error(), Some(libc::ENOMEM | libc::EPERM)) => Ok(false),
        Some(err) => Err(err),
    }
}

/// Disable core dumps in-process (`PR_SET_DUMPABLE(0)` and `RLIMIT_CORE=(0, 0)`)
/// and return the verified kernel state.
pub fn apply_sensitive_hardening() -> io::Result<SensitiveAttestation> {
    let zero = libc::rlimit {
        rlim_cur: 0,
        rlim_max: 0,
    };
    if unsafe { libc::setrlimit(libc::RLIMIT_CORE, &zero) } != 0 {
        return Err(io::Error::last_os_error());
    }
    if unsafe { libc::prctl(libc::PR_SET_DUMPABLE, 0, 0, 0, 0) } != 0 {
        return Err(io::Error::last_os_error());
    }
    let dumpable = unsafe { libc::prctl(libc::PR_GET_DUMPABLE, 0, 0, 0, 0) };
    if dumpable < 0 {
        return Err(io::Error::last_os_error());
    }
    if dumpable != 0 {
        return Err(io::Error::other(format!(
            "PR_GET_DUMPABLE remained {dumpable} after hardening"
        )));
    }
    let (rlimit_core_soft, rlimit_core_hard) = read_rlimit(libc::RLIMIT_CORE)?;
    if rlimit_core_soft != 0 || rlimit_core_hard != 0 {
        return Err(io::Error::other(
            "RLIMIT_CORE remained nonzero after hardening",
        ));
    }
    let (memlock_soft, memlock_hard) = read_rlimit(libc::RLIMIT_MEMLOCK)?;
    let sensitive_mlock_ok = try_lock_sensitive_buffer(SENSITIVE_MLOCK_PROBE_BYTES)?;
    Ok(SensitiveAttestation {
        dumpable,
        rlimit_core_soft,
        rlimit_core_hard,
        memlock_soft,
        memlock_hard,
        sensitive_mlock_ok,
    })
}
