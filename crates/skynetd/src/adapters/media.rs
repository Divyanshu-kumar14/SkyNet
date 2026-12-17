//! Structured media and PipeWire volume adapters (`adapter.media`).
//!
//! Transport control talks to MPRIS2 over session D-Bus via `dbus-send`
//! (`shell: false`). Volume/mute control uses `wpctl` with strict bounds.

use std::time::Duration;

use serde_json::{Value, json};
use skynet_protocol::ErrorCode;

use crate::adapters::MediaConfig;
use crate::adapters::program::{ProgramError, execute_sanitized_blocking};
use crate::input::CancellationToken;

const MEDIA_TIMEOUT: Duration = Duration::from_millis(2000);

fn is_safe_player_name(value: &str) -> bool {
    !value.is_empty()
        && value.len() <= 128
        && value
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'.' | b'_' | b'-'))
}

fn discover_mpris_bus_name(
    config: &MediaConfig,
    cancel: &CancellationToken,
) -> Result<String, ProgramError> {
    if let Some(player) = config.default_player.as_deref()
        && is_safe_player_name(player)
    {
        if player.starts_with("org.mpris.MediaPlayer2.") {
            return Ok(player.to_owned());
        }
        return Ok(format!("org.mpris.MediaPlayer2.{player}"));
    }
    let argv = vec![
        "--session".to_owned(),
        "--print-reply".to_owned(),
        "--dest=org.freedesktop.DBus".to_owned(),
        "/org/freedesktop/DBus".to_owned(),
        "org.freedesktop.DBus.ListNames".to_owned(),
    ];
    let output = execute_sanitized_blocking(&config.dbus_send_bin, &argv, MEDIA_TIMEOUT, cancel)?;
    if output.exit_code != 0 {
        return Err(ProgramError::new(
            ErrorCode::Internal,
            format!("dbus ListNames failed: {}", output.stderr.trim()),
        ));
    }
    for line in output.stdout.lines() {
        if let Some(start) = line.find("org.mpris.MediaPlayer2.") {
            let candidate: String = line[start..]
                .chars()
                .take_while(|ch| ch.is_ascii_alphanumeric() || matches!(ch, '.' | '_' | '-'))
                .collect();
            if candidate.len() > "org.mpris.MediaPlayer2.".len() {
                return Ok(candidate);
            }
        }
    }
    Err(ProgramError::new(
        ErrorCode::StaleTarget,
        "no active MPRIS2 media player found on session D-Bus",
    ))
}

pub fn execute_media(
    config: &MediaConfig,
    params: &Value,
    cancel: &CancellationToken,
) -> Result<Value, ProgramError> {
    if cancel.is_cancelled() {
        return Err(ProgramError::new(
            ErrorCode::InjectionSuspended,
            "cancelled before media adapter",
        ));
    }
    let Some(kind) = params.get("kind").and_then(Value::as_str) else {
        return Err(ProgramError::new(
            ErrorCode::SchemaInvalid,
            "media requires kind",
        ));
    };
    let Some(action) = params.get("action").and_then(Value::as_str) else {
        return Err(ProgramError::new(
            ErrorCode::SchemaInvalid,
            "media requires action",
        ));
    };

    match kind {
        "transport" => {
            let method = match action {
                "play" => "Play",
                "pause" => "Pause",
                "play_pause" => "PlayPause",
                "next" => "Next",
                "previous" => "Previous",
                "stop" => "Stop",
                other => {
                    return Err(ProgramError::new(
                        ErrorCode::PolicyDenied,
                        format!("unsupported media transport action {other:?}"),
                    ));
                }
            };
            let dest = match params.get("player").and_then(Value::as_str) {
                Some(player) => {
                    if !is_safe_player_name(player) {
                        return Err(ProgramError::new(
                            ErrorCode::SchemaInvalid,
                            "invalid player identifier",
                        ));
                    }
                    if player.starts_with("org.mpris.MediaPlayer2.") {
                        player.to_owned()
                    } else {
                        format!("org.mpris.MediaPlayer2.{player}")
                    }
                }
                None => discover_mpris_bus_name(config, cancel)?,
            };
            if cancel.is_cancelled() {
                return Err(ProgramError::new(
                    ErrorCode::InjectionSuspended,
                    "cancelled before media D-Bus call",
                ));
            }
            let argv = vec![
                "--session".to_owned(),
                "--type=method_call".to_owned(),
                format!("--dest={dest}"),
                "/org/mpris/MediaPlayer2".to_owned(),
                format!("org.mpris.MediaPlayer2.Player.{method}"),
            ];
            let output =
                execute_sanitized_blocking(&config.dbus_send_bin, &argv, MEDIA_TIMEOUT, cancel)?;
            if output.exit_code != 0 {
                return Err(ProgramError::new(
                    ErrorCode::Internal,
                    format!("dbus-send failed: {}", output.stderr.trim()),
                ));
            }
            Ok(json!({
                "kind": "transport",
                "action": action,
                "dest": dest,
                "method": method,
            }))
        }
        "volume" => {
            let sink = match params.get("sink").and_then(Value::as_str) {
                Some(raw) => {
                    if !matches!(raw, "@DEFAULT_AUDIO_SINK@" | "@DEFAULT_SINK@") {
                        return Err(ProgramError::new(
                            ErrorCode::PolicyDenied,
                            "sink is not allowlisted",
                        ));
                    }
                    raw
                }
                None => "@DEFAULT_AUDIO_SINK@",
            };
            let argv: Vec<String> = match action {
                "set" => {
                    let Some(pct) = params.get("percent").and_then(Value::as_u64) else {
                        return Err(ProgramError::new(
                            ErrorCode::SchemaInvalid,
                            "volume set requires integer percent",
                        ));
                    };
                    if pct > 150 {
                        return Err(ProgramError::new(
                            ErrorCode::OutOfRange,
                            "volume percent must be 0..=150",
                        ));
                    }
                    vec!["set-volume".to_owned(), sink.to_owned(), format!("{pct}%")]
                }
                "adjust" => {
                    let Some(delta) = params.get("delta").and_then(Value::as_i64) else {
                        return Err(ProgramError::new(
                            ErrorCode::SchemaInvalid,
                            "volume adjust requires integer delta",
                        ));
                    };
                    if !(-100..=100).contains(&delta) {
                        return Err(ProgramError::new(
                            ErrorCode::OutOfRange,
                            "volume delta must be -100..=100",
                        ));
                    }
                    let arg = if delta >= 0 {
                        format!("{delta}%+")
                    } else {
                        format!("{}%-", delta.unsigned_abs())
                    };
                    vec!["set-volume".to_owned(), sink.to_owned(), arg]
                }
                "mute" => vec!["set-mute".to_owned(), sink.to_owned(), "1".to_owned()],
                "unmute" => vec!["set-mute".to_owned(), sink.to_owned(), "0".to_owned()],
                "toggle_mute" => vec!["set-mute".to_owned(), sink.to_owned(), "toggle".to_owned()],
                other => {
                    return Err(ProgramError::new(
                        ErrorCode::PolicyDenied,
                        format!("unsupported volume action {other:?}"),
                    ));
                }
            };
            let output =
                execute_sanitized_blocking(&config.wpctl_bin, &argv, MEDIA_TIMEOUT, cancel)?;
            if output.exit_code != 0 {
                return Err(ProgramError::new(
                    ErrorCode::Internal,
                    format!("wpctl failed: {}", output.stderr.trim()),
                ));
            }
            Ok(json!({
                "kind": "volume",
                "action": action,
                "sink": sink,
                "argv": argv,
            }))
        }
        other => Err(ProgramError::new(
            ErrorCode::PolicyDenied,
            format!("unsupported media kind {other:?}"),
        )),
    }
}
