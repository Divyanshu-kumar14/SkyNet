use serde_json::Value;
use skynetd::hardening::{apply_sensitive_hardening, try_lock_sensitive_buffer};
use std::os::unix::process::CommandExt;
use std::process::Command;

#[test]
fn apply_sensitive_hardening_sets_non_dumpable_and_zero_core() {
    let attestation = apply_sensitive_hardening().expect("hardening must succeed");
    assert_eq!(attestation.dumpable, 0);
    assert_eq!(attestation.rlimit_core_soft, 0);
    assert_eq!(attestation.rlimit_core_hard, 0);
}

#[test]
fn try_lock_sensitive_buffer_declines_when_memlock_too_small() {
    let pid = unsafe { libc::fork() };
    assert!(pid >= 0, "fork failed");
    if pid == 0 {
        let limit = libc::rlimit {
            rlim_cur: 4096,
            rlim_max: 4096,
        };
        let rc = unsafe { libc::setrlimit(libc::RLIMIT_MEMLOCK, &limit) };
        if rc != 0 {
            unsafe { libc::_exit(2) };
        }
        let result = try_lock_sensitive_buffer(8 * 1024 * 1024);
        unsafe { libc::_exit(if matches!(result, Ok(false)) { 0 } else { 3 }) };
    }
    let mut status = 0;
    let waited = unsafe { libc::waitpid(pid, &mut status, 0) };
    assert_eq!(waited, pid);
    assert!(libc::WIFEXITED(status) && libc::WEXITSTATUS(status) == 0);
}

#[test]
fn apply_sensitive_hardening_probes_frame_sized_memlock() {
    let pid = unsafe { libc::fork() };
    assert!(pid >= 0, "fork failed");
    if pid == 0 {
        let limit = libc::rlimit {
            rlim_cur: 4096,
            rlim_max: 4096,
        };
        if unsafe { libc::setrlimit(libc::RLIMIT_MEMLOCK, &limit) } != 0 {
            unsafe { libc::_exit(2) };
        }
        let attestation = match apply_sensitive_hardening() {
            Ok(attestation) => attestation,
            Err(_) => unsafe { libc::_exit(3) },
        };
        unsafe {
            libc::_exit(if !attestation.sensitive_mlock_ok {
                0
            } else {
                4
            })
        };
    }
    let mut status = 0;
    let waited = unsafe { libc::waitpid(pid, &mut status, 0) };
    assert_eq!(waited, pid);
    assert!(
        libc::WIFEXITED(status) && libc::WEXITSTATUS(status) == 0,
        "child exit status: {status}"
    );
}

#[test]
fn skynetd_attest_hardening_cli_reports_json() {
    let mut command = Command::new(env!("CARGO_BIN_EXE_skynetd"));
    // Restrict only the child, leaving the test runner's limits intact.
    unsafe {
        command.pre_exec(|| {
            let limit = libc::rlimit {
                rlim_cur: 4096,
                rlim_max: 4096,
            };
            if libc::setrlimit(libc::RLIMIT_MEMLOCK, &limit) != 0 {
                return Err(std::io::Error::last_os_error());
            }
            Ok(())
        });
    }
    let output = command
        .args(["attest-hardening", "--json"])
        .output()
        .expect("run skynetd attest-hardening");
    assert!(
        output.status.success(),
        "stderr: {}",
        String::from_utf8_lossy(&output.stderr)
    );
    let payload: Value = serde_json::from_slice(&output.stdout).expect("valid json");
    assert_eq!(payload["ok"], true);
    assert_eq!(payload["memlock_soft"], 4096);
    assert_eq!(payload["sensitive_mlock_ok"], false);
    assert_eq!(payload["dumpable"], 0);
    assert_eq!(payload["rlimit_core_soft"], 0);
    assert_eq!(payload["rlimit_core_hard"], 0);
}
