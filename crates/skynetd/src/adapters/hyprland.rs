//! Structured Hyprland IPC adapters (focus, workspace, launch).
//!
//! Uses Hyprland 0.57+ `hl.dsp.*` dispatchers and direct `Command` spawning
//! (`shell: false`), never Hyprland's shell-invoking `exec` dispatcher.

use std::collections::BTreeMap;

use serde_json::{Value, json};
use skynet_protocol::ErrorCode;

use crate::adapters::ProgramSpec;
use crate::adapters::program::{ProgramError, spawn_detached};
use crate::context::{ContextError, HyprlandContext};
use crate::input::CancellationToken;

fn is_safe_selector(value: &str) -> bool {
    !value.is_empty()
        && value
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'.' | b'_' | b'-' | b':'))
}

fn check_cancel(cancel: &CancellationToken) -> Result<(), ProgramError> {
    if cancel.is_cancelled() {
        Err(ProgramError::new(
            ErrorCode::InjectionSuspended,
            "cancelled before Hyprland dispatch",
        ))
    } else {
        Ok(())
    }
}

fn map_context_error(error: ContextError) -> ProgramError {
    match error {
        ContextError::UnknownWindow { .. } | ContextError::StaleTarget(_) => {
            ProgramError::new(ErrorCode::StaleTarget, error.to_string())
        }
        ContextError::Malformed(_) => {
            ProgramError::new(ErrorCode::SchemaInvalid, error.to_string())
        }
        _ => ProgramError::new(ErrorCode::Internal, error.to_string()),
    }
}

pub fn execute_focus(
    hyprland: Option<&HyprlandContext>,
    address: Option<&str>,
    window_class: Option<&str>,
    cancel: &CancellationToken,
) -> Result<Value, ProgramError> {
    check_cancel(cancel)?;
    let Some(context) = hyprland else {
        return Err(ProgramError::new(
            ErrorCode::Internal,
            "Hyprland context is unavailable",
        ));
    };
    let resolved_address = match (address, window_class) {
        (Some(addr), None) => {
            if !is_safe_selector(addr) {
                return Err(ProgramError::new(
                    ErrorCode::SchemaInvalid,
                    "unsafe window address",
                ));
            }
            addr.to_owned()
        }
        (None, Some(class_name)) => {
            if !is_safe_selector(class_name) {
                return Err(ProgramError::new(
                    ErrorCode::SchemaInvalid,
                    "unsafe window class",
                ));
            }
            let state = context.query_state().map_err(map_context_error)?;
            check_cancel(cancel)?;
            let matched = state
                .clients
                .iter()
                .find(|c| c.mapped && !c.hidden && c.class.eq_ignore_ascii_case(class_name))
                .ok_or_else(|| {
                    ProgramError::new(
                        ErrorCode::StaleTarget,
                        format!("no mapped window for class {class_name:?}"),
                    )
                })?;
            matched.address.clone()
        }
        _ => {
            return Err(ProgramError::new(
                ErrorCode::SchemaInvalid,
                "focus requires exactly one of address or class",
            ));
        }
    };

    check_cancel(cancel)?;
    let expr = format!("hl.dsp.focus({{ window = \"address:{resolved_address}\" }})");
    context.dispatch(&expr).map_err(map_context_error)?;
    Ok(json!({"focused_address": resolved_address}))
}

pub fn execute_workspace(
    hyprland: Option<&HyprlandContext>,
    params: &Value,
    cancel: &CancellationToken,
) -> Result<Value, ProgramError> {
    check_cancel(cancel)?;
    let Some(context) = hyprland else {
        return Err(ProgramError::new(
            ErrorCode::Internal,
            "Hyprland context is unavailable",
        ));
    };
    let Some(ws) = params.get("workspace").and_then(Value::as_u64) else {
        return Err(ProgramError::new(
            ErrorCode::SchemaInvalid,
            "workspace parameter must be a positive integer",
        ));
    };
    if ws == 0 || ws > u64::from(u32::MAX) {
        return Err(ProgramError::new(
            ErrorCode::OutOfRange,
            "workspace id is out of range",
        ));
    }
    let address = params.get("address").and_then(Value::as_str);
    let class_name = params.get("class").and_then(Value::as_str);
    if let Some(addr) = address {
        if !is_safe_selector(addr) {
            return Err(ProgramError::new(
                ErrorCode::SchemaInvalid,
                "unsafe window address",
            ));
        }
        check_cancel(cancel)?;
        let expr =
            format!("hl.dsp.window.move({{ workspace = {ws}, window = \"address:{addr}\" }})");
        context.dispatch(&expr).map_err(map_context_error)?;
        return Ok(json!({"workspace": ws, "moved_address": addr}));
    }
    if let Some(cls) = class_name {
        if !is_safe_selector(cls) {
            return Err(ProgramError::new(
                ErrorCode::SchemaInvalid,
                "unsafe window class",
            ));
        }
        let state = context.query_state().map_err(map_context_error)?;
        check_cancel(cancel)?;
        let mut matches = state
            .clients
            .iter()
            .filter(|c| c.mapped && !c.hidden && c.class.eq_ignore_ascii_case(cls));
        let (Some(client), None) = (matches.next(), matches.next()) else {
            return Err(ProgramError::new(
                ErrorCode::StaleTarget,
                format!("expected exactly one mapped window for class {cls:?}"),
            ));
        };
        let addr = &client.address;
        if !is_safe_selector(addr) {
            return Err(ProgramError::new(
                ErrorCode::StaleTarget,
                "unsafe window address",
            ));
        }
        check_cancel(cancel)?;
        let expr = format!(
            "hl.dsp.window.move({{ workspace = {ws}, window = \"address:{addr}\", follow = false }})"
        );
        context.dispatch(&expr).map_err(map_context_error)?;
        return Ok(json!({"workspace": ws, "moved_address": addr}));
    }

    check_cancel(cancel)?;
    let expr = format!("hl.dsp.focus({{ workspace = {ws} }})");
    context.dispatch(&expr).map_err(map_context_error)?;
    Ok(json!({"workspace": ws}))
}

pub fn execute_launch(
    hyprland: Option<&HyprlandContext>,
    allowed_commands: &BTreeMap<String, ProgramSpec>,
    command_key: &str,
    workspace: Option<u64>,
    cancel: &CancellationToken,
) -> Result<Value, ProgramError> {
    check_cancel(cancel)?;
    let Some(spec) = allowed_commands.get(command_key) else {
        return Err(ProgramError::new(
            ErrorCode::PolicyDenied,
            format!("command {command_key:?} is not allowlisted"),
        ));
    };
    if super::desktop::hard_denied_class(command_key)
        || !super::desktop::program_allowed(command_key, &spec.executable, &spec.argv)
    {
        return Err(ProgramError::new(
            ErrorCode::PolicyDenied,
            "unsafe launch executable",
        ));
    }
    if let Some(ws) = workspace {
        if ws == 0 || ws > u64::from(u32::MAX) {
            return Err(ProgramError::new(
                ErrorCode::OutOfRange,
                "workspace id is out of range",
            ));
        }
        let Some(context) = hyprland else {
            return Err(ProgramError::new(
                ErrorCode::Internal,
                "Hyprland context is unavailable for workspace switch",
            ));
        };
        check_cancel(cancel)?;
        let expr = format!("hl.dsp.focus({{ workspace = {ws} }})");
        context.dispatch(&expr).map_err(map_context_error)?;
    }
    check_cancel(cancel)?;
    let (pid, unit) = spawn_detached(&spec.executable, &spec.argv, cancel)?;
    Ok(json!({
        "command": command_key,
        "executable": spec.executable.display().to_string(),
        "pid": pid,
        "unit": unit,
        "workspace": workspace,
    }))
}
