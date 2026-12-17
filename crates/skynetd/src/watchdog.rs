//! Daemon watchdog heartbeat tracking.
//!
//! The watchdog is armed by agent activity on a live session. When the
//! configured timeout elapses without a heartbeat, the service releases owned
//! input and pauses capture/injection until explicit user action resumes it.

use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use crate::input::CancellationToken;

/// Default agent-heartbeat timeout from SAFETY.md.
pub const DEFAULT_WATCHDOG_TIMEOUT: Duration = Duration::from_secs(2);
/// Poll interval for the watchdog monitor thread.
pub const WATCHDOG_POLL_INTERVAL: Duration = Duration::from_millis(25);

/// Shared heartbeat clock. Uses a monotonic instant, never wall-clock time.
#[derive(Debug, Clone)]
pub struct Watchdog {
    timeout: Duration,
    last_heartbeat: Arc<Mutex<Instant>>,
}

impl Watchdog {
    pub fn new(timeout: Duration) -> Self {
        Self {
            timeout: timeout.max(Duration::from_millis(1)),
            last_heartbeat: Arc::new(Mutex::new(Instant::now())),
        }
    }

    pub fn timeout(&self) -> Duration {
        self.timeout
    }

    /// Record an agent heartbeat from a valid request on the daemon socket.
    pub fn heartbeat(&self) {
        let mut last = self
            .last_heartbeat
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        *last = Instant::now();
    }

    pub fn elapsed(&self) -> Duration {
        let last = self
            .last_heartbeat
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        last.elapsed()
    }

    pub fn expired(&self) -> bool {
        self.elapsed() >= self.timeout
    }
}

/// Wait for cancellation or a watchdog timeout.
///
/// Returns `true` once when the configured timeout has elapsed since the last
/// heartbeat, then resets the timer so callers do not spin. Returns `false`
/// when cancelled.
pub fn wait_for_timeout(watchdog: &Watchdog, cancel: &CancellationToken) -> bool {
    loop {
        if cancel.is_cancelled() {
            return false;
        }
        if watchdog.expired() {
            watchdog.heartbeat();
            return true;
        }
        let remaining = watchdog.timeout().saturating_sub(watchdog.elapsed());
        let poll = remaining.min(WATCHDOG_POLL_INTERVAL);
        if cancel.wait_timeout(poll) {
            return false;
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn heartbeat_extends_monotonic_deadline_and_expires() {
        let watchdog = Watchdog::new(Duration::from_millis(80));
        assert!(!watchdog.expired());
        std::thread::sleep(Duration::from_millis(30));
        watchdog.heartbeat();
        std::thread::sleep(Duration::from_millis(55));
        assert!(
            !watchdog.expired(),
            "heartbeat must reset the monotonic deadline"
        );
        std::thread::sleep(Duration::from_millis(40));
        assert!(watchdog.expired());
    }

    #[test]
    fn monitor_wait_wakes_on_cancellation() {
        let watchdog = Watchdog::new(Duration::from_secs(30));
        let cancel = CancellationToken::new();
        let worker = cancel.clone();
        let started = Instant::now();
        let handle = std::thread::spawn(move || wait_for_timeout(&watchdog, &cancel));
        std::thread::sleep(Duration::from_millis(40));
        worker.cancel();
        assert!(!handle.join().expect("monitor join"));
        assert!(started.elapsed() < Duration::from_millis(500));
    }
}
