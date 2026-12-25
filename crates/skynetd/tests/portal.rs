//! Task 20 portal capture and context fail-closed tests.
//!
//! These tests use injected portal/PipeWire fakes and never require a live
//! portal service or touch the real desktop. The live zbus/GStreamer bridge is
//! compiled and available but the disposable test session has no portal, so
//! every unavailable/unconsented path must fail closed without side effects.

use std::fs;
use std::os::fd::OwnedFd;
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use skynet_protocol::{Target, TargetKind};
use skynetd::capture::CaptureRequest;
use skynetd::capture::portal::{
    PortalCapture, PortalCaptureConfig, PortalClient, PortalConsent, PortalError, PortalFrame,
    PortalScope, PortalSessionOptions, PortalSourceOptions, PortalStart, PortalStream,
    PortalStreamInfo,
};
use skynetd::context::ContextProvider;
use skynetd::context::portal::{PortalContext, PortalSource, PortalSourceKind};

#[derive(Clone)]
struct FakePortal {
    calls: Arc<Mutex<Vec<String>>>,
    closed: Arc<Mutex<Vec<String>>>,
    create: Option<Result<String, PortalError>>,
    select: Option<Result<(), PortalError>>,
    start: Option<Result<PortalStart, PortalError>>,
}

impl Default for FakePortal {
    fn default() -> Self {
        Self {
            calls: Arc::new(Mutex::new(Vec::new())),
            closed: Arc::new(Mutex::new(Vec::new())),
            create: None,
            select: None,
            start: None,
        }
    }
}

impl PortalClient for FakePortal {
    fn create_session(&mut self, options: &PortalSessionOptions) -> Result<String, PortalError> {
        self.calls
            .lock()
            .unwrap()
            .push(format!("create:{}", options.handle_token));
        match &self.create {
            Some(result) => result.clone(),
            None => Ok(format!("/session/{}", options.session_handle_token)),
        }
    }

    fn select_sources(
        &mut self,
        session: &str,
        options: &PortalSourceOptions,
    ) -> Result<(), PortalError> {
        self.calls
            .lock()
            .unwrap()
            .push(format!("select:{session}:{:?}", options.restore_token));
        match &self.select {
            Some(result) => result.clone(),
            None => Ok(()),
        }
    }

    fn start(&mut self, session: &str) -> Result<PortalStart, PortalError> {
        self.calls.lock().unwrap().push(format!("start:{session}"));
        match &self.start {
            Some(result) => result.clone(),
            None => Ok(PortalStart {
                streams: vec![PortalStreamInfo {
                    id: 7,
                    source_type: 1,
                    position: Some((0, 0)),
                    size: Some((100, 50)),
                }],
                restore_token: Some("restored-token".to_owned()),
            }),
        }
    }

    fn open_pipewire_remote(&mut self, session: &str) -> Result<OwnedFd, PortalError> {
        self.calls.lock().unwrap().push(format!("remote:{session}"));
        let (read, _write) = std::os::unix::net::UnixStream::pair().unwrap();
        Ok(OwnedFd::from(read))
    }

    fn close_session(&mut self, session: &str) {
        self.closed.lock().unwrap().push(session.to_owned());
    }
}

struct FakeStream {
    frames: Vec<Result<PortalFrame, PortalError>>,
}

impl PortalStream for FakeStream {
    fn next_frame(
        &mut self,
        _deadline: Instant,
        max_bytes: usize,
    ) -> Result<PortalFrame, PortalError> {
        if self.frames.is_empty() {
            return Err(PortalError::StreamDisconnected);
        }
        let frame = self.frames.remove(0)?;
        frame.validate(max_bytes)?;
        Ok(frame)
    }
}

fn frame(width: u32, height: u32) -> PortalFrame {
    PortalFrame {
        width,
        height,
        stride: width * 4,
        bytes: vec![7; (width * height * 4) as usize],
    }
}

fn consent() -> PortalConsent {
    PortalConsent {
        explicit: true,
        scope: PortalScope::ScreenCast,
        selected_source: Some("stream:7".to_owned()),
        sensitive_content: false,
    }
}

fn request(deadline: Option<Instant>) -> CaptureRequest {
    CaptureRequest {
        target: Target {
            kind: TargetKind::Monitor,
            address: None,
            connector: Some("portal:stream:7".to_owned()),
            observation_seq: 0,
        },
        fresh_after_seq: None,
        max_width: None,
        deadline,
    }
}

fn capture(
    client: FakePortal,
    stream: Option<FakeStream>,
    config: PortalCaptureConfig,
) -> PortalCapture {
    let mut capture = PortalCapture::new(Box::new(client), config).expect("capture");
    if let Some(stream) = stream {
        capture = capture
            .with_stream_factory(Box::new(move || Box::new(stream) as Box<dyn PortalStream>));
    }
    capture
}

#[test]
fn no_consent_fails_closed_before_portal() {
    let client = FakePortal::default();
    let calls = Arc::clone(&client.calls);
    let mut portal = capture(client, None, PortalCaptureConfig::default());
    assert_eq!(portal.open(100, 50), Err(PortalError::ConsentRequired));
    assert_eq!(
        portal.capture_frame(&request(None)),
        Err(PortalError::ConsentRequired)
    );
    assert!(calls.lock().unwrap().is_empty());
}

#[test]
fn wrong_consent_scope_fails_closed() {
    let client = FakePortal::default();
    let calls = Arc::clone(&client.calls);
    let mut portal = capture(client, None, PortalCaptureConfig::default());
    let mut wrong = consent();
    wrong.scope = PortalScope::RemoteDesktop;
    portal.set_consent(wrong);
    assert_eq!(portal.open(100, 50), Err(PortalError::WrongScope));
    assert!(calls.lock().unwrap().is_empty());
}

#[test]
fn portal_denial_fails_closed() {
    let client = FakePortal {
        create: Some(Err(PortalError::PortalDenied {
            code: 1,
            reason: "user cancelled".to_owned(),
        })),
        ..FakePortal::default()
    };
    let mut portal = capture(client, None, PortalCaptureConfig::default());
    portal.set_consent(consent());
    assert_eq!(
        portal.open(100, 50),
        Err(PortalError::PortalDenied {
            code: 1,
            reason: "user cancelled".to_owned()
        })
    );
}

#[test]
fn revoked_restore_token_fails_closed() {
    let client = FakePortal {
        select: Some(Err(PortalError::RevokedToken)),
        ..FakePortal::default()
    };
    let closed = Arc::clone(&client.closed);
    let mut portal = capture(client, None, PortalCaptureConfig::default());
    portal.set_consent(consent());
    assert_eq!(portal.open(100, 50), Err(PortalError::RevokedToken));
    assert_eq!(closed.lock().unwrap().len(), 1);
}

#[test]
fn pipewire_disconnect_fails_closed() {
    let client = FakePortal::default();
    let closed = Arc::clone(&client.closed);
    let mut portal = capture(
        client,
        Some(FakeStream {
            frames: vec![Err(PortalError::StreamDisconnected)],
        }),
        PortalCaptureConfig::default(),
    );
    portal.set_consent(consent());
    portal.open(100, 50).unwrap();
    assert_eq!(
        portal.capture_frame(&request(None)),
        Err(PortalError::StreamDisconnected)
    );
    assert!(portal.active_session().is_none());
    assert_eq!(closed.lock().unwrap().len(), 1);
    // No silent reconnect/re-escalation after disconnect.
    assert_eq!(portal.open(100, 50), Err(PortalError::StreamDisconnected));
}

#[test]
fn provider_timeout_fails_closed() {
    struct TimeoutStream;
    impl PortalStream for TimeoutStream {
        fn next_frame(
            &mut self,
            _deadline: Instant,
            _max_bytes: usize,
        ) -> Result<PortalFrame, PortalError> {
            Err(PortalError::Timeout)
        }
    }
    let mut portal = PortalCapture::new(
        Box::new(FakePortal::default()),
        PortalCaptureConfig {
            request_timeout: Duration::from_millis(1),
            ..PortalCaptureConfig::default()
        },
    )
    .unwrap();
    portal = portal.with_stream_factory(Box::new(|| {
        Box::new(TimeoutStream) as Box<dyn PortalStream>
    }));
    portal.set_consent(consent());
    portal.open(100, 50).unwrap();
    assert_eq!(
        portal.capture_frame(&request(Some(Instant::now()))),
        Err(PortalError::Timeout)
    );
    let _ = portal.capture_frame(&request(Some(Instant::now() + Duration::from_millis(1))));
}

#[test]
fn sensitive_content_fails_closed() {
    let client = FakePortal::default();
    let calls = Arc::clone(&client.calls);
    let mut portal = capture(client, None, PortalCaptureConfig::default());
    let mut sensitive = consent();
    sensitive.sensitive_content = true;
    portal.set_consent(sensitive);
    assert_eq!(portal.open(100, 50), Err(PortalError::SensitiveContent));
    assert!(calls.lock().unwrap().is_empty());
}

#[test]
fn silent_escalation_and_revoke_require_explicit_consent() {
    let client = FakePortal::default();
    let calls = Arc::clone(&client.calls);
    let mut portal = capture(
        client,
        Some(FakeStream {
            frames: vec![Ok(frame(100, 50))],
        }),
        PortalCaptureConfig::default(),
    );
    portal.set_consent(consent());
    portal.open(100, 50).unwrap();
    assert_eq!(
        portal.capture_frame(&request(None)).map(|(seq, _)| seq),
        Ok(1)
    );
    // Immediate revoke stops the active session and blocks further calls.
    portal.revoke_consent();
    let call_count = calls.lock().unwrap().len();
    assert_eq!(
        portal.capture_frame(&request(None)),
        Err(PortalError::ConsentRequired)
    );
    assert_eq!(portal.open(100, 50), Err(PortalError::ConsentRequired));
    assert_eq!(calls.lock().unwrap().len(), call_count);
}

#[test]
fn restore_token_is_bounded_private_and_never_follows_symlinks() {
    let dir = std::env::temp_dir().join(format!(
        "skynet-portal-test-{}-{}",
        std::process::id(),
        std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap()
            .as_nanos()
    ));
    fs::create_dir_all(&dir).unwrap();
    let path = dir.join("token");
    skynetd::capture::portal::store_restore_token(&path, "token-value").unwrap();
    assert_eq!(
        skynetd::capture::portal::load_restore_token(&path)
            .unwrap()
            .as_deref(),
        Some("token-value")
    );
    let link = dir.join("link");
    std::os::unix::fs::symlink(&path, &link).unwrap();
    assert!(skynetd::capture::portal::load_restore_token(&link).is_err());
    let _ = fs::remove_dir_all(&dir);
}

#[test]
fn portal_context_requires_scoped_consent_and_revokes_fail_closed() {
    let source = PortalSource {
        id: "7".to_owned(),
        kind: PortalSourceKind::Window,
        title: "Fixture\nWindow\u{0007}".to_owned(),
        app_id: Some("dev.skynet.fixture".to_owned()),
        pid: Some(42),
        x: 10.0,
        y: 20.0,
        width: 800.0,
        height: 600.0,
        scale: 1.25,
    };
    let context = PortalContext::new(source).unwrap();
    assert!(context.snapshot().is_err());
    assert!(!context.is_active());
    assert!(context.set_consent(PortalConsent::default()).is_err());
    context.set_consent(consent()).unwrap();
    assert!(context.is_active());
    let snapshot = context.snapshot().unwrap();
    let active = snapshot.active_window.expect("active portal window");
    assert_eq!(active.title, "FixtureWindow");
    assert_eq!(active.class, "dev.skynet.fixture");
    assert_eq!(snapshot.monitors[0].scale, 1.25);
    context.revoke();
    assert!(context.snapshot().is_err());
}
