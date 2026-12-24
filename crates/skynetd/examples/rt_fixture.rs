//! Task 15 only. Never installed. No new daemon protocol action or production hold knob.
use skynet_protocol::{Target, TargetKind};
use skynetd::accessibility::{AtspiProvider, ZbusAtspiClient};
use skynetd::context::HyprlandContext;
use skynetd::coordinates::CurrentTarget;
use skynetd::input::{
    CancellationToken, InputBackend, InputError, InputReceipt, NativeAction, NativeInput,
};
use skynetd::server::{DaemonServer, ServerConfig};
use skynetd::service::{
    DaemonService, HyprlandTargetResolver, ServiceConfig, WaylandServiceCapture,
};
use skynetd::stop::effective_uid;
use std::{env, fs, path::PathBuf, sync::Arc, time::Duration};

struct HeldCtrl(NativeInput);

impl InputBackend for HeldCtrl {
    fn execute(
        &mut self,
        action: NativeAction,
        target: &CurrentTarget,
        cancel: &CancellationToken,
    ) -> Result<InputReceipt, InputError> {
        // Only the approved standalone modifier can reach native input.
        match action {
            NativeAction::Key { keys } if keys == ["CTRL"] => self.0.execute(
                NativeAction::Hold {
                    keys,
                    duration_ms: 5000,
                },
                target,
                cancel,
            ),
            _ => Err(InputError::InvalidAction("expected Ctrl alone".into())),
        }
    }
}

fn main() -> Result<(), Box<dyn std::error::Error>> {
    let args: Vec<_> = env::args().skip(1).collect();
    if args.as_slice() == ["peer"] {
        assert_ne!(effective_uid(), 0);
        // No desktop or input backend. Keep the real default UID and socket permissions.
        let server = DaemonServer::bind("peer.sock", ServerConfig::default())?;
        server.accept_one()?;
        return Ok(());
    }
    assert_eq!(args.len(), 1);
    assert_eq!(effective_uid(), 1001);
    assert!(env::var_os("SKYNET_SESSION_MARKER").is_some());
    let mapping = fs::read_to_string("/proc/self/uid_map")?;
    let fields: Vec<_> = mapping.split_whitespace().collect();
    assert!(matches!(fields.as_slice(), ["1001", _, "1"]));
    let context = HyprlandContext::from_env()?;
    let runtime = PathBuf::from(env::var("XDG_RUNTIME_DIR")?);
    let mut cfg = ServiceConfig::new(runtime.join("skynet/ctrl.sock"));
    cfg.server.context_provider = Some(Arc::new(context.clone()));
    cfg.server.atspi_provider = Some(Arc::new(AtspiProvider::with_cache_ttl(
        Box::new(ZbusAtspiClient::new()),
        Duration::ZERO,
    )));
    cfg.target_resolver = Some(Arc::new(HyprlandTargetResolver::new(context.clone())));
    cfg.capture_target = Some(Target {
        kind: TargetKind::Window,
        address: Some(args[0].clone()),
        connector: None,
        observation_seq: 0,
    });
    cfg.capture = Some(Box::new(WaylandServiceCapture::connect(context.clone())?));
    // Keep this static fixture's first observation current across the
    // independent confirmation round trip. All freshness checks still apply.
    cfg.capture_max_fps = 1;
    cfg.input_factory = Some(Box::new(move || {
        NativeInput::connect(context)
            .map(|input| Box::new(HeldCtrl(input)) as Box<dyn InputBackend>)
            .map_err(|error| error.to_string())
    }));
    cfg.watchdog_timeout = Duration::from_secs(30);
    let service = DaemonService::start(cfg)?;
    service.handle().authorize_session_start();
    println!("ready");
    service.serve()?;
    Ok(())
}
