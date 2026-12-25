//! Fail-closed session guard for lock, suspend, VT, session, and target changes.
//!
//! State transitions that indicate the user left or changed the session latch
//! `paused_reason` so unlock/VT return/rebind alone never silently resumes
//! action execution; resume requires explicit `resume_after_user_ack()`.

/// Reason `SessionGuard::assert_actionable()` refused an action.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum GuardBlock {
    Locked,
    Suspended,
    VtMismatch {
        expected: u32,
        actual: Option<u32>,
    },
    SessionMismatch {
        expected: String,
        actual: Option<String>,
    },
    TargetMismatch {
        expected: String,
        actual: Option<String>,
    },
    Paused(String),
}

/// Tracks trusted session-continuity facts and gates every side effect.
#[derive(Debug, Clone)]
pub struct SessionGuard {
    expected_vt: Option<u32>,
    active_vt: Option<u32>,
    session_active: bool,
    expected_session_id: Option<String>,
    active_session_id: Option<String>,
    expected_target: Option<String>,
    active_target: Option<String>,
    locked: bool,
    compositor_locked: bool,
    compositor_lost: bool,
    preparing_sleep: bool,
    suspended: bool,
    paused_reason: Option<String>,
}

impl SessionGuard {
    pub fn new(
        expected_vt: Option<u32>,
        expected_session_id: Option<String>,
        expected_target: Option<String>,
    ) -> Self {
        Self {
            expected_vt,
            active_vt: expected_vt,
            session_active: true,
            expected_session_id: expected_session_id.clone(),
            active_session_id: expected_session_id,
            expected_target: expected_target.clone(),
            active_target: expected_target,
            locked: false,
            compositor_locked: false,
            compositor_lost: false,
            preparing_sleep: false,
            suspended: false,
            paused_reason: None,
        }
    }

    /// Changing the agent lease must never reset the desktop pause latch.
    pub(crate) fn bind_session(&mut self, session: Option<String>, target: Option<String>) {
        self.expected_session_id.clone_from(&session);
        self.active_session_id = session;
        self.expected_target = target;
    }

    pub(crate) fn expect_vt(&mut self, vt: Option<u32>) {
        self.expected_vt = vt;
        self.set_active_vt(vt);
    }

    fn check_target(&self) -> Result<(), GuardBlock> {
        if let Some(expected) = &self.expected_target
            && self.active_target.as_ref() != Some(expected)
        {
            return Err(GuardBlock::TargetMismatch {
                expected: expected.clone(),
                actual: self.active_target.clone(),
            });
        }
        Ok(())
    }

    pub fn set_locked(&mut self, locked: bool) {
        self.locked = locked;
        if locked {
            self.paused_reason = Some("session_locked".to_owned());
        }
    }

    // Neither source may acknowledge the other source's lock.
    pub(crate) fn compositor_lock(&mut self, locked: bool) {
        self.compositor_locked = locked;
        if locked {
            self.paused_reason = Some("compositor_locked".into());
        }
    }

    pub(crate) fn compositor_connected(&mut self, connected: bool) {
        self.compositor_lost = !connected;
        if !connected {
            self.paused_reason = Some("compositor_disconnected".into());
        }
    }

    pub(crate) fn prepare_sleep(&mut self, starting: bool) {
        self.preparing_sleep = starting;
        if starting {
            self.notify_suspend();
        }
    }

    pub fn notify_suspend(&mut self) {
        self.suspended = true;
        self.paused_reason = Some("system_suspended".to_owned());
    }

    // Session.Active and VTNr arrive separately. Neither can prove the other.
    pub(crate) fn set_session_active(&mut self, active: bool) {
        self.session_active = active;
        if !active {
            self.paused_reason = Some("session_inactive".into());
        }
    }

    fn check_vt(&self) -> Result<(), GuardBlock> {
        let actual = self.active_vt.filter(|_| self.session_active);
        if let Some(expected) = self.expected_vt
            && actual != Some(expected)
        {
            return Err(GuardBlock::VtMismatch { expected, actual });
        }
        if !self.session_active {
            return Err(GuardBlock::Paused("session_inactive".into()));
        }
        Ok(())
    }

    pub fn set_active_vt(&mut self, vt: Option<u32>) {
        self.active_vt = vt;
        if self.expected_vt.is_some() && self.expected_vt != self.active_vt {
            self.paused_reason = Some("vt_changed".to_owned());
        }
    }

    pub fn set_session_id(&mut self, session_id: Option<String>) {
        self.active_session_id = session_id;
        if self.expected_session_id.is_some() && self.expected_session_id != self.active_session_id
        {
            self.paused_reason = Some("session_changed".to_owned());
        }
    }

    pub fn set_target_identity(&mut self, target: Option<String>) {
        self.active_target = target;
    }

    /// Explicit user acknowledgement clears sticky pause/suspend only when the
    /// session is unlocked and VT/session identities match again.
    pub fn resume_after_user_ack(&mut self) -> Result<(), GuardBlock> {
        if self.locked || self.compositor_locked || self.compositor_lost {
            return Err(GuardBlock::Locked);
        }
        if self.preparing_sleep {
            return Err(GuardBlock::Suspended);
        }
        self.check_vt()?;
        if let Some(expected) = &self.expected_session_id
            && self.active_session_id.as_ref() != Some(expected)
        {
            return Err(GuardBlock::SessionMismatch {
                expected: expected.clone(),
                actual: self.active_session_id.clone(),
            });
        }
        // Capture is stopped while paused. Resume may restart observation,
        // but dispatch still requires a fresh matching target.
        if self.active_target.is_some() {
            self.check_target()?;
        }
        self.suspended = false;
        self.paused_reason = None;
        Ok(())
    }

    /// Check all continuity invariants before allowing a side effect.
    pub fn assert_actionable(&self) -> Result<(), GuardBlock> {
        self.assert_session()?;
        self.check_target()
    }

    pub(crate) fn assert_session(&self) -> Result<(), GuardBlock> {
        if self.locked || self.compositor_locked || self.compositor_lost {
            return Err(GuardBlock::Locked);
        }
        if self.suspended {
            return Err(GuardBlock::Suspended);
        }
        if self.preparing_sleep {
            return Err(GuardBlock::Suspended);
        }
        self.check_vt()?;
        if let Some(expected) = &self.expected_session_id
            && self.active_session_id.as_ref() != Some(expected)
        {
            return Err(GuardBlock::SessionMismatch {
                expected: expected.clone(),
                actual: self.active_session_id.clone(),
            });
        }
        if let Some(reason) = &self.paused_reason {
            return Err(GuardBlock::Paused(reason.clone()));
        }
        Ok(())
    }
}
