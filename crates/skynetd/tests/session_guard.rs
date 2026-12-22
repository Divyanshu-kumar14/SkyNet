use skynetd::session_guard::{GuardBlock, SessionGuard};

#[test]
fn lock_latches_pause_until_explicit_user_resume() {
    let mut guard = SessionGuard::new(
        Some(1),
        Some("sess_1".to_owned()),
        Some("0xwin1".to_owned()),
    );
    assert!(guard.assert_actionable().is_ok());

    guard.set_locked(true);
    assert_eq!(guard.assert_actionable(), Err(GuardBlock::Locked));
    assert_eq!(guard.resume_after_user_ack(), Err(GuardBlock::Locked));

    // Unlocking alone must never blindly resume action execution.
    guard.set_locked(false);
    assert!(matches!(
        guard.assert_actionable(),
        Err(GuardBlock::Paused(_))
    ));

    guard.resume_after_user_ack().expect("resume after unlock");
    assert!(guard.assert_actionable().is_ok());
}

#[test]
fn suspend_vt_session_and_target_changes_fail_closed() {
    let mut guard = SessionGuard::new(
        Some(2),
        Some("sess_a".to_owned()),
        Some("0xwin1".to_owned()),
    );

    guard.set_active_vt(Some(3));
    assert_eq!(
        guard.assert_actionable(),
        Err(GuardBlock::VtMismatch {
            expected: 2,
            actual: Some(3),
        })
    );
    guard.set_active_vt(Some(2));
    assert!(matches!(
        guard.assert_actionable(),
        Err(GuardBlock::Paused(_))
    ));
    guard
        .resume_after_user_ack()
        .expect("resume after vt return");
    assert!(guard.assert_actionable().is_ok());

    guard.notify_suspend();
    assert_eq!(guard.assert_actionable(), Err(GuardBlock::Suspended));
    guard.resume_after_user_ack().expect("resume after suspend");
    assert!(guard.assert_actionable().is_ok());

    guard.set_session_id(Some("sess_b".to_owned()));
    assert_eq!(
        guard.assert_actionable(),
        Err(GuardBlock::SessionMismatch {
            expected: "sess_a".to_owned(),
            actual: Some("sess_b".to_owned()),
        })
    );
    guard.set_session_id(Some("sess_a".to_owned()));
    guard
        .resume_after_user_ack()
        .expect("resume after session restore");
    assert!(guard.assert_actionable().is_ok());

    guard.set_target_identity(Some("0xother".to_owned()));
    assert_eq!(
        guard.assert_actionable(),
        Err(GuardBlock::TargetMismatch {
            expected: "0xwin1".to_owned(),
            actual: Some("0xother".to_owned()),
        })
    );
    guard.set_target_identity(Some("0xwin1".to_owned()));
    assert!(guard.assert_actionable().is_ok());
}
