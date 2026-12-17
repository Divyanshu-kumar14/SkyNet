//! Minimal local control CLI for the SkyNet global-stop service.
//!
//! `skynet-stop serve [--socket PATH] [--ready-file PATH]` registers the
//! `skynet:stop` global shortcut through Hyprland and serves the control
//! socket. `skynet-stop stop` and `skynet-stop status` are thin clients over
//! that socket. Exit codes: 0 success, 1 protocol/runtime error, 2 usage.

use std::path::PathBuf;
use std::process::ExitCode;

use serde_json::{Value, json};
use skynetd::stop;

fn usage(message: impl Into<String>) -> ExitCode {
    let message = message.into();
    if !message.is_empty() {
        eprintln!("{message}");
    }
    eprintln!(
        "usage: skynet-stop serve [--socket PATH] [--ready-file PATH]\n\
         \x20      skynet-stop stop [--socket PATH]\n\
         \x20      skynet-stop status [--socket PATH]"
    );
    ExitCode::from(2)
}

fn print_json(value: &Value) {
    println!(
        "{}",
        serde_json::to_string_pretty(value).unwrap_or_else(|_| "{}".to_owned())
    );
}

fn run_client(command: &str, socket_path: PathBuf) -> ExitCode {
    let request = json!({ "command": command });
    match stop::control_request(&socket_path, &request) {
        Ok(response) => {
            let ok = response.get("ok").and_then(Value::as_bool).unwrap_or(false);
            print_json(&response);
            if ok {
                ExitCode::SUCCESS
            } else {
                ExitCode::from(1)
            }
        }
        Err(error) => {
            print_json(&json!({
                "ok": false,
                "command": command,
                "error": error.to_string(),
                "socket": socket_path,
            }));
            ExitCode::from(1)
        }
    }
}

fn run() -> Result<ExitCode, String> {
    let mut args = std::env::args().skip(1);
    let Some(subcommand) = args.next() else {
        return Err("a subcommand is required".to_owned());
    };
    let mut socket: Option<PathBuf> = None;
    let mut ready_file: Option<PathBuf> = None;
    while let Some(arg) = args.next() {
        match arg.as_str() {
            "--socket" => {
                let value = args
                    .next()
                    .ok_or_else(|| "--socket requires a path".to_owned())?;
                if value.is_empty() {
                    return Err("--socket requires a non-empty path".to_owned());
                }
                socket = Some(PathBuf::from(value));
            }
            "--ready-file" => {
                let value = args
                    .next()
                    .ok_or_else(|| "--ready-file requires a path".to_owned())?;
                if value.is_empty() {
                    return Err("--ready-file requires a non-empty path".to_owned());
                }
                ready_file = Some(PathBuf::from(value));
            }
            "-h" | "--help" => return Err(String::new()),
            other => return Err(format!("unknown argument {other:?}")),
        }
    }
    let socket_path = match socket {
        Some(path) => path,
        None => stop::default_socket_path().map_err(|error| error.to_string())?,
    };

    match subcommand.as_str() {
        "serve" => match stop::serve(&socket_path, ready_file.as_deref()) {
            Ok(()) => Ok(ExitCode::SUCCESS),
            Err(error) => {
                print_json(&json!({
                    "ok": false,
                    "command": "serve",
                    "error": error.to_string(),
                    "socket": socket_path,
                }));
                Ok(ExitCode::from(1))
            }
        },
        "stop" => {
            if ready_file.is_some() {
                return Err("--ready-file is only valid with serve".to_owned());
            }
            Ok(run_client("stop", socket_path))
        }
        "status" => {
            if ready_file.is_some() {
                return Err("--ready-file is only valid with serve".to_owned());
            }
            Ok(run_client("status", socket_path))
        }
        other => Err(format!("unknown subcommand {other:?}")),
    }
}

fn main() -> ExitCode {
    match run() {
        Ok(code) => code,
        Err(message) => usage(message),
    }
}
