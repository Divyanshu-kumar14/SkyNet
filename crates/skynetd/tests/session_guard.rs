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

#[test]
fn logind_events_fail_closed_and_never_auto_resume() {
    use skynetd::service::{LogindEvent, handle_logind_event};

    let mut guard = SessionGuard::new(
        Some(1),
        Some("sess_1".to_owned()),
        Some("window:0xabc".to_owned()),
    );
    assert!(guard.assert_actionable().is_ok());

    // Lock event latches pause and blocks; unlock clears lock bit but stays paused.
    assert_eq!(
        handle_logind_event(&mut guard, LogindEvent::LockChanged(true)),
        Some(("lock", "session_locked".to_owned()))
    );
    assert_eq!(guard.assert_actionable(), Err(GuardBlock::Locked));
    assert_eq!(
        handle_logind_event(&mut guard, LogindEvent::LockChanged(false)),
        None
    );
    assert!(matches!(
        guard.assert_actionable(),
        Err(GuardBlock::Paused(_))
    ));
    guard.resume_after_user_ack().expect("resume after unlock");

    // PrepareForSleep(true) latches suspend; PrepareForSleep(false) never resumes.
    assert_eq!(
        handle_logind_event(&mut guard, LogindEvent::PrepareForSleep(true)),
        Some(("suspend", "system_suspended".to_owned()))
    );
    assert_eq!(guard.assert_actionable(), Err(GuardBlock::Suspended));
    assert_eq!(
        handle_logind_event(&mut guard, LogindEvent::PrepareForSleep(false)),
        None
    );
    assert_eq!(guard.assert_actionable(), Err(GuardBlock::Suspended));
    guard.resume_after_user_ack().expect("resume after wake");

    // SessionActive(false) latches VT mismatch; SessionActive(true) never auto-resumes.
    assert_eq!(
        handle_logind_event(&mut guard, LogindEvent::SessionActive(false)),
        Some(("vt_changed", "session_inactive".to_owned()))
    );
    assert_eq!(
        guard.assert_actionable(),
        Err(GuardBlock::VtMismatch {
            expected: 1,
            actual: None
        })
    );
    assert_eq!(
        handle_logind_event(&mut guard, LogindEvent::ActiveVt(Some(1))),
        Some(("vt_changed", "active_vt:Some(1)".to_owned()))
    );
    assert!(
        guard.resume_after_user_ack().is_err(),
        "VT alone cannot restore an inactive seat"
    );
    handle_logind_event(&mut guard, LogindEvent::ActiveVt(Some(2)));
    handle_logind_event(&mut guard, LogindEvent::SessionActive(true));
    assert_eq!(
        guard.resume_after_user_ack(),
        Err(GuardBlock::VtMismatch {
            expected: 1,
            actual: Some(2)
        })
    );
    handle_logind_event(&mut guard, LogindEvent::ActiveVt(Some(1)));
    assert!(matches!(
        guard.assert_actionable(),
        Err(GuardBlock::Paused(_))
    ));
    guard
        .resume_after_user_ack()
        .expect("resume after VT return");

    // Bus unavailable fails closed as Locked so resume cannot bypass unknown lock state.
    let paused = handle_logind_event(&mut guard, LogindEvent::Unavailable("bus lost".to_owned()));
    assert_eq!(paused.map(|(r, _)| r), Some("logind_unavailable"));
    assert_eq!(guard.assert_actionable(), Err(GuardBlock::Locked));
    assert_eq!(guard.resume_after_user_ack(), Err(GuardBlock::Locked));
}

#[test]
fn target_identity_is_wired_into_server_session_guard() {
    use skynet_protocol::{Target, TargetKind};
    use skynetd::server::{DaemonServer, ServerConfig, target_identity};
    use skynetd::session_guard::GuardBlock;

    let dir = std::env::temp_dir().join(format!("skynet-guard-target-{}", std::process::id()));
    let _ = std::fs::remove_dir_all(&dir);
    let server =
        DaemonServer::bind(dir.join("daemon.sock"), ServerConfig::default()).expect("bind");
    let handle = server.handle();

    let win1 = Target {
        kind: TargetKind::Window,
        address: Some("0x111".to_owned()),
        connector: None,
        observation_seq: 1,
    };
    let win2 = Target {
        kind: TargetKind::Window,
        address: Some("0x222".to_owned()),
        connector: None,
        observation_seq: 2,
    };

    handle.set_expected_target(Some(target_identity(&win1)));
    handle.set_observation(win1);
    assert!(handle.with_guard_mut(|g| g.assert_actionable()).is_ok());

    handle.set_observation(win2);
    assert_eq!(
        handle.with_guard_mut(|g| g.assert_actionable()),
        Err(GuardBlock::TargetMismatch {
            expected: "window:0x111".to_owned(),
            actual: Some("window:0x222".to_owned()),
        })
    );
    let _ = std::fs::remove_dir_all(&dir);
}
