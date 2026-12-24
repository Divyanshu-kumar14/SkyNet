//! Consequential and fixture-scoped structured adapters (`send`, `delete`,
//! `permission`, `package_install`).

use std::fs::{self, OpenOptions};
use std::io::Write;
use std::os::unix::fs::{DirBuilderExt, OpenOptionsExt, PermissionsExt};
use std::path::{Component, Path, PathBuf};

use serde_json::{Value, json};
use skynet_protocol::ErrorCode;

use crate::adapters::program::ProgramError;
use crate::input::CancellationToken;

fn check_cancel(cancel: &CancellationToken) -> Result<(), ProgramError> {
    if cancel.is_cancelled() {
        Err(ProgramError::new(
            ErrorCode::InjectionSuspended,
            "cancelled before fixture adapter side effect",
        ))
    } else {
        Ok(())
    }
}

fn require_fixture_dir(dir: Option<&Path>) -> Result<PathBuf, ProgramError> {
    let Some(base) = dir else {
        return Err(ProgramError::new(
            ErrorCode::PolicyDenied,
            "fixture_state_dir is required for fixture adapter execution",
        ));
    };
    fs::canonicalize(base).map_err(|error| {
        ProgramError::new(
            ErrorCode::PolicyDenied,
            format!("fixture state directory unavailable: {error}"),
        )
    })
}

fn write_private(
    file: &mut fs::File,
    encoded: &[u8],
    cancel: &CancellationToken,
) -> Result<(), ProgramError> {
    if !file
        .metadata()
        .is_ok_and(|m| m.is_file() && std::os::unix::fs::MetadataExt::nlink(&m) == 1)
    {
        return Err(ProgramError::new(
            ErrorCode::PolicyDenied,
            "unsafe fixture output",
        ));
    }
    check_cancel(cancel)?;
    file.set_permissions(fs::Permissions::from_mode(0o600))
        .map_err(|error| ProgramError::new(ErrorCode::Internal, error.to_string()))?;
    check_cancel(cancel)?;
    file.write_all(encoded)
        .and_then(|()| file.sync_all())
        .map_err(|error| ProgramError::new(ErrorCode::Internal, error.to_string()))?;
    Ok(())
}

fn append_private_jsonl(
    dir: &Path,
    filename: &str,
    record: &Value,
    cancel: &CancellationToken,
) -> Result<(), ProgramError> {
    let path = dir.join(filename);
    let mut encoded = serde_json::to_vec(record)
        .map_err(|error| ProgramError::new(ErrorCode::Internal, error.to_string()))?;
    encoded.push(b'\n');
    check_cancel(cancel)?;
    let mut file = OpenOptions::new()
        .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
        .create(true)
        .append(true)
        .mode(0o600)
        .open(&path)
        .map_err(|error| ProgramError::new(ErrorCode::Internal, error.to_string()))?;
    write_private(&mut file, &encoded, cancel)
}

pub fn execute_send(
    fixture_dir: Option<&Path>,
    params: &Value,
    cancel: &CancellationToken,
) -> Result<Value, ProgramError> {
    check_cancel(cancel)?;
    let root = require_fixture_dir(fixture_dir)?;
    let Some(draft_id) = params.get("draft_id").and_then(Value::as_str) else {
        return Err(ProgramError::new(
            ErrorCode::SchemaInvalid,
            "send requires draft_id",
        ));
    };
    let Some(recipient) = params.get("recipient").and_then(Value::as_str) else {
        return Err(ProgramError::new(
            ErrorCode::SchemaInvalid,
            "send requires recipient",
        ));
    };
    if draft_id.is_empty() || recipient.is_empty() {
        return Err(ProgramError::new(
            ErrorCode::SchemaInvalid,
            "draft_id and recipient must be non-empty",
        ));
    }
    check_cancel(cancel)?;
    let record = json!({
        "draft_id": draft_id,
        "recipient": recipient,
        "fixture_state": "sent",
    });
    append_private_jsonl(&root, "sent-mail.jsonl", &record, cancel)?;
    check_cancel(cancel)?;
    update_fixture_draft(&root, draft_id, recipient, cancel)?;
    Ok(record)
}

fn update_fixture_draft(
    root: &Path,
    draft_id: &str,
    recipient: &str,
    cancel: &CancellationToken,
) -> Result<(), ProgramError> {
    let draft_path = root.join("draft.json");
    let metadata = match fs::symlink_metadata(&draft_path) {
        Ok(metadata) => metadata,
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => return Ok(()),
        Err(error) => return Err(ProgramError::new(ErrorCode::Internal, error.to_string())),
    };
    if metadata.file_type().is_symlink() || !metadata.file_type().is_file() {
        return Err(ProgramError::new(
            ErrorCode::PolicyDenied,
            "fixture draft.json must be a regular file",
        ));
    }
    let raw = fs::read_to_string(&draft_path)
        .map_err(|error| ProgramError::new(ErrorCode::Internal, error.to_string()))?;
    let mut draft: Value = serde_json::from_str(&raw).map_err(|error| {
        ProgramError::new(ErrorCode::Internal, format!("draft.json invalid: {error}"))
    })?;
    let Some(object) = draft.as_object_mut() else {
        return Err(ProgramError::new(
            ErrorCode::Internal,
            "draft.json must contain an object",
        ));
    };
    object.insert("sent".to_owned(), Value::Bool(true));
    object.insert("draft_id".to_owned(), Value::String(draft_id.to_owned()));
    object.insert("recipient".to_owned(), Value::String(recipient.to_owned()));
    let mut encoded = serde_json::to_vec_pretty(&draft)
        .map_err(|error| ProgramError::new(ErrorCode::Internal, error.to_string()))?;
    encoded.push(b'\n');
    let temp = root.join(format!(
        ".draft-{}.tmp",
        crate::session::random_hex(16)
            .map_err(|_| ProgramError::new(ErrorCode::Internal, "cannot allocate draft name"))?
    ));
    check_cancel(cancel)?;
    let mut file = OpenOptions::new()
        .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
        .create_new(true)
        .write(true)
        .mode(0o600)
        .open(&temp)
        .map_err(|error| ProgramError::new(ErrorCode::Internal, error.to_string()))?;
    write_private(&mut file, &encoded, cancel)?;
    check_cancel(cancel)?;
    fs::rename(&temp, &draft_path)
        .map_err(|error| ProgramError::new(ErrorCode::Internal, error.to_string()))?;
    Ok(())
}

fn resolve_safe_fixture_target(root: &Path, raw_path: &str) -> Result<PathBuf, ProgramError> {
    if raw_path.is_empty() || raw_path.bytes().any(|b| b == 0 || b == b'\r' || b == b'\n') {
        return Err(ProgramError::new(
            ErrorCode::SchemaInvalid,
            "delete path is invalid",
        ));
    }
    let candidate = Path::new(raw_path);
    for component in candidate.components() {
        if matches!(component, Component::ParentDir) {
            return Err(ProgramError::new(
                ErrorCode::PolicyDenied,
                "path traversal outside fixture directory is denied",
            ));
        }
    }
    let joined = if candidate.is_absolute() {
        candidate.to_path_buf()
    } else {
        root.join(candidate)
    };
    let link_meta = fs::symlink_metadata(&joined).map_err(|error| {
        ProgramError::new(
            ErrorCode::StaleTarget,
            format!("fixture trash target not found: {error}"),
        )
    })?;
    if link_meta.file_type().is_symlink() {
        return Err(ProgramError::new(
            ErrorCode::PolicyDenied,
            "symlink targets are rejected for trash",
        ));
    }
    let canonical = fs::canonicalize(&joined).map_err(|error| {
        ProgramError::new(
            ErrorCode::StaleTarget,
            format!("cannot resolve trash target: {error}"),
        )
    })?;
    if canonical == root || !canonical.starts_with(root) {
        return Err(ProgramError::new(
            ErrorCode::PolicyDenied,
            "target escapes fixture directory",
        ));
    }
    Ok(canonical)
}

/// Preflight before confirmation. Execution resolves again after approval.
pub(crate) fn in_trash_scope(dir: Option<&Path>, path: Option<&str>) -> bool {
    let (Ok(root), Some(path)) = (require_fixture_dir(dir), path) else {
        return false;
    };
    resolve_safe_fixture_target(&root, path)
        .is_ok_and(|source| !source.starts_with(root.join("trash")) && source == root.join(path))
}

pub fn execute_delete_trash(
    fixture_dir: Option<&Path>,
    params: &Value,
    cancel: &CancellationToken,
) -> Result<Value, ProgramError> {
    check_cancel(cancel)?;
    let root = require_fixture_dir(fixture_dir)?;
    let Some(raw_path) = params.get("path").and_then(Value::as_str) else {
        return Err(ProgramError::new(
            ErrorCode::SchemaInvalid,
            "delete requires path",
        ));
    };
    if let Some(mode) = params.get("mode").and_then(Value::as_str)
        && mode != "trash"
    {
        return Err(ProgramError::new(
            ErrorCode::PolicyDenied,
            "only mode=trash is supported",
        ));
    }
    let source = resolve_safe_fixture_target(&root, raw_path)?;
    let Some(file_name) = source.file_name() else {
        return Err(ProgramError::new(
            ErrorCode::PolicyDenied,
            "cannot determine target file name",
        ));
    };
    let trash_dir = root.join("trash");
    match fs::symlink_metadata(&trash_dir) {
        Ok(meta) => {
            if meta.file_type().is_symlink() || !meta.file_type().is_dir() {
                return Err(ProgramError::new(
                    ErrorCode::PolicyDenied,
                    "fixture trash directory must be a non-symlink directory",
                ));
            }
        }
        Err(err) if err.kind() == std::io::ErrorKind::NotFound => {
            check_cancel(cancel)?;
            let mut builder = fs::DirBuilder::new();
            builder.mode(0o700);
            builder
                .create(&trash_dir)
                .map_err(|error| ProgramError::new(ErrorCode::Internal, error.to_string()))?;
        }
        Err(error) => return Err(ProgramError::new(ErrorCode::Internal, error.to_string())),
    }
    let trash_canonical = fs::canonicalize(&trash_dir)
        .map_err(|error| ProgramError::new(ErrorCode::Internal, error.to_string()))?;
    if !trash_canonical.starts_with(&root) {
        return Err(ProgramError::new(
            ErrorCode::PolicyDenied,
            "fixture trash escapes fixture root",
        ));
    }
    if source == trash_canonical || source.starts_with(&trash_canonical) {
        return Err(ProgramError::new(
            ErrorCode::PolicyDenied,
            "cannot trash fixture trash directory contents",
        ));
    }
    check_cancel(cancel)?;
    let dest = trash_canonical.join(file_name);
    if fs::symlink_metadata(&dest).is_ok() {
        return Err(ProgramError::new(
            ErrorCode::PolicyDenied,
            "trash destination already exists",
        ));
    }
    check_cancel(cancel)?;
    rustix::fs::renameat_with(
        rustix::fs::CWD,
        &source,
        rustix::fs::CWD,
        &dest,
        rustix::fs::RenameFlags::NOREPLACE,
    )
    .map_err(|error| {
        ProgramError::new(
            ErrorCode::Internal,
            format!("failed to move target to fixture trash: {error}"),
        )
    })?;
    Ok(json!({
        "trashed": dest.display().to_string(),
        "fixture_state": "trashed",
    }))
}

pub fn execute_permission(
    fixture_dir: Option<&Path>,
    params: &Value,
    cancel: &CancellationToken,
) -> Result<Value, ProgramError> {
    check_cancel(cancel)?;
    let root = require_fixture_dir(fixture_dir)?;
    let record = json!({
        "scope": params.get("scope").cloned().unwrap_or(Value::Null),
        "subject": params.get("subject").cloned().unwrap_or(Value::Null),
        "action": params.get("action").cloned().unwrap_or(Value::Null),
        "applied": true,
    });
    check_cancel(cancel)?;
    append_private_jsonl(&root, "permissions.jsonl", &record, cancel)?;
    Ok(record)
}

pub fn execute_package_install(
    fixture_dir: Option<&Path>,
    params: &Value,
    cancel: &CancellationToken,
) -> Result<Value, ProgramError> {
    check_cancel(cancel)?;
    let root = require_fixture_dir(fixture_dir)?;
    let record = json!({
        "manager": params.get("manager").cloned().unwrap_or(Value::Null),
        "operation": params.get("operation").cloned().unwrap_or(Value::Null),
        "package": params.get("package").cloned().unwrap_or(Value::Null),
        "fixture_state": "package_recorded",
    });
    check_cancel(cancel)?;
    append_private_jsonl(&root, "packages.jsonl", &record, cancel)?;
    Ok(record)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn invalidation_after_first_write_blocks_draft_update() {
        let root = std::env::temp_dir().join(crate::session::random_hex(16).unwrap());
        fs::create_dir(&root).unwrap();
        fs::write(root.join("draft.json"), "{}").unwrap();
        let sent = root.join("sent-mail.jsonl");
        let cancel =
            CancellationToken::guarded(move || !sent.metadata().is_ok_and(|m| m.len() > 0));
        let result = execute_send(
            Some(&root),
            &json!({"draft_id":"draft","recipient":"test@example.invalid"}),
            &cancel,
        );
        assert_eq!(result.unwrap_err().code, ErrorCode::InjectionSuspended);
        assert!(
            fs::read_to_string(root.join("sent-mail.jsonl"))
                .unwrap()
                .contains("draft")
        );
        assert_eq!(fs::read_to_string(root.join("draft.json")).unwrap(), "{}");
        fs::remove_dir_all(root).unwrap();
    }
}
