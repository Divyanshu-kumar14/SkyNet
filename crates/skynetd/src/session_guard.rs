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
    expected_session_id: Option<String>,
    active_session_id: Option<String>,
    expected_target: Option<String>,
    active_target: Option<String>,
    locked: bool,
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
            expected_session_id: expected_session_id.clone(),
            active_session_id: expected_session_id,
            expected_target: expected_target.clone(),
            active_target: expected_target,
            locked: false,
            suspended: false,
            paused_reason: None,
        }
    }

    pub fn set_locked(&mut self, locked: bool) {
        self.locked = locked;
        if locked {
            self.paused_reason = Some("session_locked".to_owned());
        }
    }

    pub fn notify_suspend(&mut self) {
        self.suspended = true;
        self.paused_reason = Some("system_suspended".to_owned());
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
        if self.locked {
            return Err(GuardBlock::Locked);
        }
        if let Some(expected) = self.expected_vt
            && self.active_vt != Some(expected)
        {
            return Err(GuardBlock::VtMismatch {
                expected,
                actual: self.active_vt,
            });
        }
        if let Some(expected) = &self.expected_session_id
            && self.active_session_id.as_ref() != Some(expected)
        {
            return Err(GuardBlock::SessionMismatch {
                expected: expected.clone(),
                actual: self.active_session_id.clone(),
            });
        }
        self.suspended = false;
        self.paused_reason = None;
        Ok(())
    }

    /// Check all continuity invariants before allowing a side effect.
    pub fn assert_actionable(&self) -> Result<(), GuardBlock> {
        if self.locked {
            return Err(GuardBlock::Locked);
        }
        if self.suspended {
            return Err(GuardBlock::Suspended);
        }
        if let Some(expected) = self.expected_vt
            && self.active_vt != Some(expected)
        {
            return Err(GuardBlock::VtMismatch {
                expected,
                actual: self.active_vt,
            });
        }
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
}
