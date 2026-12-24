//! Durable, bounded, redacted daemon recovery journal.
//!
//! The daemon never writes raw frames, typed secrets, or recovery tokens to
//! this journal. Every record is keyed by
//! `{daemon_boot_epoch, session_id, seq}`. Intent is synced to disk before a
//! side effect is dispatched and the result is appended afterward so a crash
//! between those writes becomes an explicit `in_doubt` outcome on restart.

use std::fmt;
use std::fs::{self, File, OpenOptions};
use std::io::{ErrorKind, Write};
use std::os::unix::fs::{DirBuilderExt, OpenOptionsExt, PermissionsExt};
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex};
use std::time::{Instant, SystemTime, UNIX_EPOCH};

use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use skynet_protocol::{ActionProposal, canonical::action_hash, sha256_hex};

use crate::session::{SessionSnapshot, random_hex};

pub const JOURNAL_VERSION: u32 = 1;
pub const JOURNAL_FILE: &str = "journal.jsonl";
pub const JOURNAL_PREVIOUS_FILE: &str = "journal.jsonl.1";
pub const DEFAULT_MAX_JOURNAL_BYTES: u64 = 512 * 1024;
pub const JOURNAL_DIR_NAME: &str = "daemon-journal";
pub const SKYNET_STATE_DIR_NAME: &str = "skynet";

/// Shared journal handle used by the service and server state.
pub type JournalHandle = Arc<Mutex<DaemonJournal>>;

#[derive(Debug)]
pub struct JournalError(String);

impl JournalError {
    pub fn new(message: impl Into<String>) -> Self {
        Self(message.into())
    }
}

impl fmt::Display for JournalError {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        formatter.write_str(&self.0)
    }
}

impl std::error::Error for JournalError {}

impl From<std::io::Error> for JournalError {
    fn from(error: std::io::Error) -> Self {
        Self(format!("journal io error: {error}"))
    }
}

impl From<serde_json::Error> for JournalError {
    fn from(error: serde_json::Error) -> Self {
        Self(format!("journal JSON error: {error}"))
    }
}

/// One sequence-numbered journal record.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct JournalRecord {
    pub v: u32,
    pub daemon_boot_epoch: String,
    pub session_id: Option<String>,
    pub seq: u64,
    pub monotonic_ms: u64,
    pub ts_ms: u64,
    pub kind: String,
    #[serde(default)]
    pub data: Value,
}

/// Resolve the journal directory from explicit path components.
///
/// `state_directory` wins because systemd sets `STATE_DIRECTORY` to the
/// persistent state-directory path for `StateDirectory=skynet/daemon-journal`.
/// Otherwise the path is `$XDG_STATE_HOME/skynet/daemon-journal` or
/// `$HOME/.local/state/skynet/daemon-journal`.
pub fn resolve_journal_dir_from(
    home: Option<&Path>,
    xdg_state_home: Option<&Path>,
    state_directory: Option<&Path>,
) -> Result<PathBuf, JournalError> {
    if let Some(path) = state_directory {
        let text = path.to_string_lossy();
        let mut entries = text
            .split(':')
            .filter(|entry| !entry.is_empty())
            .map(PathBuf::from);
        if let Some(first) = entries.next() {
            return Ok(std::iter::once(first.clone())
                .chain(entries)
                .find(|entry| entry.ends_with(JOURNAL_DIR_NAME))
                .unwrap_or(first));
        }
    }
    if let Some(base) = xdg_state_home {
        return Ok(base.join(SKYNET_STATE_DIR_NAME).join(JOURNAL_DIR_NAME));
    }
    let Some(home) = home else {
        return Err(JournalError::new(
            "HOME is required to resolve the daemon journal directory",
        ));
    };
    Ok(home
        .join(".local")
        .join("state")
        .join(SKYNET_STATE_DIR_NAME)
        .join(JOURNAL_DIR_NAME))
}

/// Resolve the journal directory from the process environment.
pub fn resolve_journal_dir() -> Result<PathBuf, JournalError> {
    let state_directory = std::env::var_os("STATE_DIRECTORY")
        .filter(|value| !value.is_empty())
        .map(PathBuf::from);
    let xdg_state_home = std::env::var_os("XDG_STATE_HOME")
        .filter(|value| !value.is_empty())
        .map(PathBuf::from);
    let home = std::env::var_os("HOME")
        .filter(|value| !value.is_empty())
        .map(PathBuf::from);
    resolve_journal_dir_from(
        home.as_deref(),
        xdg_state_home.as_deref(),
        state_directory.as_deref(),
    )
}

/// Log-safe summary of typed or free-form text.
pub fn redact_text_summary(text: &str) -> Value {
    let digest = sha256_hex(text.as_bytes());
    json!({
        "type": "redacted",
        "chars": text.chars().count(),
        "sha256_prefix": &digest[..16],
    })
}

/// Sanitize an internal error/status message before it touches the journal.
pub fn sanitize_message(message: &str) -> String {
    use crate::policy::secrets::{Classification, SecretDetector};
    if SecretDetector::classify(message, "") == Classification::Deny {
        return "<redacted>".to_owned();
    }
    let cleaned: String = message
        .chars()
        .filter(|character| !character.is_control())
        .take(160)
        .collect();
    cleaned
}

/// Correlate unsafe identifiers without recording agent-controlled free text.
pub(crate) fn audit_id(id: &str) -> String {
    if id.len() <= 64
        && id
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'-' | b'_' | b'.'))
        && sanitize_message(id) == id
    {
        id.to_owned()
    } else {
        sha256_hex(id.as_bytes())
    }
}

/// Redact a proposal to audit-safe facts only.
///
/// The full canonical action hash is retained for correlation; typed text,
/// command bytes, labels, and adapter parameter values never enter records.
pub fn redacted_action(proposal: &ActionProposal) -> Value {
    let mut object = serde_json::Map::new();
    object.insert(
        "action_id".to_owned(),
        Value::String(audit_id(&proposal.id)),
    );
    object.insert(
        "action".to_owned(),
        Value::String(audit_id(&proposal.action.wire_name())),
    );
    object.insert(
        "effect".to_owned(),
        serde_json::to_value(proposal.effect).unwrap_or(Value::Null),
    );
    object.insert("target".to_owned(), redacted_target(&proposal.target));
    object.insert("timeout_ms".to_owned(), Value::from(proposal.timeout_ms));
    if let Ok(hash) = action_hash(proposal) {
        object.insert("action_hash".to_owned(), Value::String(hash));
    }
    if let Some(text) = proposal.text.as_deref() {
        object.insert("text".to_owned(), redact_text_summary(text));
    }
    if let Some(text) = proposal.utf8_command_with_enter.as_deref() {
        object.insert("text".to_owned(), redact_text_summary(text));
    }
    if let Some(parameters) = proposal.parameters.as_ref() {
        object.insert("parameter_count".to_owned(), Value::from(parameters.len()));
    }
    if proposal.label.is_some() {
        object.insert(
            "label".to_owned(),
            json!({"type": "redacted", "omitted": true}),
        );
    }
    Value::Object(object)
}

/// Only identity fields of a target are audit-safe.
pub fn redacted_target(target: &skynet_protocol::Target) -> Value {
    json!({
        "kind": target.kind,
        "address": target.address.as_deref().map(audit_id),
        "connector": target.connector.as_deref().map(audit_id),
        "observation_seq": target.observation_seq,
    })
}

/// The first record after rotation carries only live recovery state. A crash
/// before this record is synced leaves the preceding generation intact.
#[derive(Default, Serialize, Deserialize)]
pub(crate) struct RecoveryState {
    // Reserve disjoint frame and lease ranges across boots, even after rotation.
    #[serde(default)]
    pub frame_epoch: u32,
    pub session: Option<SessionSnapshot>,
    pending: Vec<JournalRecord>,
    pub doubts: Vec<JournalRecord>,
}

impl RecoveryState {
    fn replay(records: &[JournalRecord]) -> Result<Self, JournalError> {
        let mut state = Self::default();
        for record in records {
            match record.kind.as_str() {
                "journal.checkpoint" => state = serde_json::from_value(record.data.clone())?,
                "daemon.started" => {
                    state.frame_epoch = state
                        .frame_epoch
                        .checked_add(1)
                        .ok_or_else(|| JournalError::new("frame epochs exhausted"))?;
                }
                "session.snapshot" => {
                    state.session = Some(serde_json::from_value(record.data.clone())?);
                }
                "session.ended"
                    if state
                        .session
                        .as_ref()
                        .is_some_and(|s| Some(&s.handle.id) == record.session_id.as_ref()) =>
                {
                    state.session = None
                }
                "action.dispatch" => state.pending.push(record.clone()),
                "action.result" | "action.in_doubt" => {
                    let doubt = record.kind == "action.in_doubt";
                    let epoch = if doubt {
                        record.data["previous_boot_epoch"]
                            .as_str()
                            .unwrap_or(&record.daemon_boot_epoch)
                    } else {
                        &record.daemon_boot_epoch
                    };
                    // Legacy records omitted dispatch_seq. An explicit null is
                    // a failure before dispatch and cannot resolve any intent.
                    if let Some(index) = state.pending.iter().position(|intent| {
                        intent.daemon_boot_epoch == epoch
                            && intent.session_id == record.session_id
                            && intent.data["action_id"] == record.data["action_id"]
                            && record
                                .data
                                .get("dispatch_seq")
                                .is_none_or(|seq| seq.as_u64() == Some(intent.seq))
                    }) {
                        state.pending.remove(index);
                    }
                    if doubt {
                        state.doubts.push(record.clone());
                    }
                }
                "resumed" if record.data["source"] == "explicit_user_action" => {
                    state.doubts.clear()
                }
                _ => {}
            }
        }
        Ok(state)
    }
}

/// Durable JSONL journal with bounded rotation.
pub struct DaemonJournal {
    dir: PathBuf,
    current_path: PathBuf,
    previous_path: PathBuf,
    file: File,
    boot_epoch: String,
    next_seq: u64,
    current_bytes: u64,
    max_bytes: u64,
    started: Instant,
    records: Vec<JournalRecord>,
    failed: bool,
}

impl fmt::Debug for DaemonJournal {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        formatter
            .debug_struct("DaemonJournal")
            .field("dir", &self.dir)
            .field("boot_epoch", &self.boot_epoch)
            .field("next_seq", &self.next_seq)
            .field("current_bytes", &self.current_bytes)
            .field("max_bytes", &self.max_bytes)
            .finish()
    }
}

impl DaemonJournal {
    /// Open the journal directory with private permissions.
    pub fn open(dir: impl AsRef<Path>, max_bytes: u64) -> Result<Self, JournalError> {
        let dir = dir.as_ref().to_path_buf();
        let mut builder = fs::DirBuilder::new();
        builder.recursive(true).mode(0o700);
        builder.create(&dir)?;
        fs::set_permissions(&dir, fs::Permissions::from_mode(0o700))?;
        let current_path = dir.join(JOURNAL_FILE);
        let previous_path = dir.join(JOURNAL_PREVIOUS_FILE);
        let existed = current_path.exists();
        repair_partial_tail(&current_path)?;
        let records = read_records(&dir)?;
        let boot_epoch = format!(
            "boot_{}",
            random_hex(16).map_err(|error| {
                JournalError::new(format!("randomness unavailable for boot epoch: {error}"))
            })?
        );
        let file = open_journal_file(&current_path)?;
        if !existed {
            sync_directory(&dir)?;
        }
        let current_bytes = fs::metadata(&current_path)?.len();
        Ok(Self {
            dir,
            current_path,
            previous_path,
            file,
            boot_epoch,
            next_seq: 1,
            current_bytes,
            max_bytes: max_bytes.max(1024),
            started: Instant::now(),
            records,
            failed: false,
        })
    }

    pub fn dir(&self) -> &Path {
        &self.dir
    }

    pub fn current_path(&self) -> &Path {
        &self.current_path
    }

    pub fn previous_path(&self) -> &Path {
        &self.previous_path
    }

    pub fn boot_epoch(&self) -> &str {
        &self.boot_epoch
    }

    pub fn next_seq(&self) -> u64 {
        self.next_seq
    }

    pub fn records(&self) -> &[JournalRecord] {
        &self.records
    }

    /// Append one record and sync it to disk before returning.
    pub fn append(
        &mut self,
        kind: &str,
        session_id: Option<&str>,
        data: Value,
    ) -> Result<JournalRecord, JournalError> {
        if self.failed {
            return Err(JournalError::new(
                "journal requires restart after write failure",
            ));
        }
        let result = self.append_checked(kind, session_id, data);
        self.failed = result.is_err();
        result
    }

    fn append_checked(
        &mut self,
        kind: &str,
        session_id: Option<&str>,
        data: Value,
    ) -> Result<JournalRecord, JournalError> {
        let mut record = JournalRecord {
            v: JOURNAL_VERSION,
            daemon_boot_epoch: self.boot_epoch.clone(),
            session_id: session_id.map(ToOwned::to_owned),
            seq: self.next_seq,
            monotonic_ms: u64::try_from(self.started.elapsed().as_millis()).unwrap_or(u64::MAX),
            ts_ms: SystemTime::now()
                .duration_since(UNIX_EPOCH)
                .map(|duration| u64::try_from(duration.as_millis()).unwrap_or(u64::MAX))
                .unwrap_or(0),
            kind: kind.to_owned(),
            data,
        };
        let mut encoded = serde_json::to_vec(&record)?;
        encoded.push(b'\n');
        if self.current_bytes > 0
            && self.current_bytes.saturating_add(encoded.len() as u64) > self.max_bytes
        {
            self.rotate()?;
        }
        if self.current_bytes == 0 && !self.records.is_empty() {
            let live = self.recovery_state()?;
            if live.frame_epoch != 0
                || live.session.is_some()
                || !live.pending.is_empty()
                || !live.doubts.is_empty()
            {
                let checkpoint = JournalRecord {
                    kind: "journal.checkpoint".into(),
                    session_id: None,
                    data: serde_json::to_value(live)?,
                    ..record.clone()
                };
                let mut bytes = serde_json::to_vec(&checkpoint)?;
                bytes.push(b'\n');
                self.write_record(checkpoint, &bytes)?;
                record.seq = self.next_seq;
                encoded = serde_json::to_vec(&record)?;
                encoded.push(b'\n');
            }
        }
        self.write_record(record, &encoded)
    }

    fn write_record(
        &mut self,
        record: JournalRecord,
        encoded: &[u8],
    ) -> Result<JournalRecord, JournalError> {
        if self.current_bytes.saturating_add(encoded.len() as u64) > self.max_bytes {
            return Err(JournalError::new("journal record exceeds rotation limit"));
        }
        let previous_bytes = self.current_bytes;
        if let Err(error) = self
            .file
            .write_all(encoded)
            .and_then(|()| self.file.sync_data())
        {
            let _ = self.file.set_len(previous_bytes);
            let _ = self.file.sync_data();
            return Err(error.into());
        }
        self.current_bytes = self.current_bytes.saturating_add(encoded.len() as u64);
        self.next_seq = self.next_seq.saturating_add(1);
        self.records.push(record.clone());
        Ok(record)
    }

    fn rotate(&mut self) -> Result<(), JournalError> {
        self.file.sync_data()?;
        fs::rename(&self.current_path, &self.previous_path)?;
        fs::set_permissions(&self.previous_path, fs::Permissions::from_mode(0o600))?;
        self.file = open_journal_file(&self.current_path)?;
        self.current_bytes = 0;
        sync_directory(&self.dir)?;
        self.records = read_records(&self.dir)?;
        Ok(())
    }

    /// Reconcile pre-dispatch records with no result from previous boots.
    ///
    /// Every unresolved dispatch becomes an explicit blocking `in_doubt`
    /// record in the new boot epoch. It is never converted into a success.
    pub fn recover_unresolved_intents(&mut self) -> Result<Vec<JournalRecord>, JournalError> {
        let mut recovered = Vec::new();
        for record in self.recovery_state()?.pending {
            let action_id = record.data["action_id"]
                .as_str()
                .ok_or_else(|| JournalError::new("missing dispatch action_id"))?;
            let mut data = serde_json::Map::new();
            data.insert("action_id".to_owned(), Value::String(action_id.to_owned()));
            data.insert("dispatch_seq".to_owned(), Value::from(record.seq));
            data.insert(
                "previous_boot_epoch".to_owned(),
                Value::String(record.daemon_boot_epoch.clone()),
            );
            if let Some(kind) = record.data.get("action") {
                data.insert("action".to_owned(), kind.clone());
            }
            if let Some(target) = record.data.get("target") {
                data.insert("target".to_owned(), target.clone());
            }
            data.insert(
                "reason".to_owned(),
                Value::String("unknown_outcome".to_owned()),
            );
            data.insert("status".to_owned(), Value::String("in_doubt".to_owned()));
            let appended = self.append(
                "action.in_doubt",
                record.session_id.as_deref(),
                Value::Object(data),
            )?;
            recovered.push(appended);
        }
        Ok(recovered)
    }

    pub(crate) fn recovery_state(&self) -> Result<RecoveryState, JournalError> {
        RecoveryState::replay(&self.records)
    }
}

fn repair_partial_tail(path: &Path) -> Result<(), JournalError> {
    let metadata = match fs::symlink_metadata(path) {
        Ok(metadata) => metadata,
        Err(error) if error.kind() == ErrorKind::NotFound => return Ok(()),
        Err(error) => return Err(error.into()),
    };
    if !metadata.is_file() || std::os::unix::fs::MetadataExt::nlink(&metadata) != 1 {
        return Err(JournalError(
            "journal must be a private regular file".into(),
        ));
    }
    if metadata.len() == 0 {
        return Ok(());
    }
    let bytes = fs::read(path)?;
    if bytes.last() == Some(&b'\n') {
        return Ok(());
    }
    let complete_end = bytes
        .iter()
        .rposition(|byte| *byte == b'\n')
        .map_or(0, |position| position + 1);
    let file = OpenOptions::new()
        .write(true)
        .custom_flags(libc::O_NOFOLLOW)
        .open(path)?;
    file.set_len(complete_end as u64)?;
    file.sync_all()?;
    Ok(())
}

fn open_journal_file(path: &Path) -> Result<File, JournalError> {
    let file = OpenOptions::new()
        .create(true)
        .append(true)
        .custom_flags(libc::O_NOFOLLOW)
        .mode(0o600)
        .open(path)?;
    file.set_permissions(fs::Permissions::from_mode(0o600))?;
    Ok(file)
}

fn sync_directory(dir: &Path) -> Result<(), JournalError> {
    match File::open(dir) {
        Ok(handle) => handle.sync_all().map_err(JournalError::from),
        Err(error) => Err(error.into()),
    }
}

/// Read rotated and current journal files in replay order.
pub fn read_records(dir: &Path) -> Result<Vec<JournalRecord>, JournalError> {
    let mut records = Vec::new();
    for name in [JOURNAL_PREVIOUS_FILE, JOURNAL_FILE] {
        let path = dir.join(name);
        match fs::symlink_metadata(&path) {
            Ok(info) if !info.is_file() || std::os::unix::fs::MetadataExt::nlink(&info) != 1 => {
                return Err(JournalError("unsafe journal file".into()));
            }
            Err(error) if error.kind() == ErrorKind::NotFound => continue,
            Err(error) => return Err(error.into()),
            Ok(_) => {}
        }
        let text = match fs::read_to_string(&path) {
            Ok(text) => text,
            Err(error) if error.kind() == ErrorKind::NotFound => continue,
            Err(error) => return Err(error.into()),
        };
        for line in text
            .split_inclusive('\n')
            .filter(|line| line.ends_with('\n'))
        {
            let trimmed = line.trim();
            if trimmed.is_empty() {
                continue;
            }
            records.push(serde_json::from_str::<JournalRecord>(trimmed)?);
        }
    }
    Ok(records)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn temp_dir(label: &str) -> PathBuf {
        let dir = std::env::temp_dir().join(format!(
            "skynet-journal-{label}-{}-{}",
            std::process::id(),
            random_hex(4).unwrap_or_else(|_| "0000".to_owned())
        ));
        let _ = fs::remove_dir_all(&dir);
        dir
    }

    #[test]
    fn sanitize_message_redacts_secrets_strips_controls_and_caps_length() {
        assert_eq!(sanitize_message("leak sk-secret-value"), "<redacted>");
        assert_eq!(sanitize_message("token ghp_abc123"), "<redacted>");
        assert_eq!(sanitize_message("Bearer eyJhbGciOi"), "<redacted>");
        let cleaned = sanitize_message(&format!("hi\n\t{}", "x".repeat(200)));
        assert!(!cleaned.contains('\n'));
        assert!(!cleaned.contains('\t'));
        assert_eq!(cleaned.chars().count(), 160);
    }

    #[test]
    fn redact_text_summary_omits_plaintext() {
        let summary = redact_text_summary("super-secret");
        assert_eq!(summary["type"], "redacted");
        assert_eq!(summary["chars"], 12);
        assert_eq!(summary["sha256_prefix"].as_str().map(str::len), Some(16));
        assert!(!summary.to_string().contains("super-secret"));
    }

    #[test]
    fn resolve_journal_dir_from_prefers_state_directory_then_xdg_then_home() {
        let home = Path::new("/tmp/h");
        let xdg = Path::new("/tmp/x");
        let state = Path::new("/tmp/s1:/tmp/s2");
        assert_eq!(
            resolve_journal_dir_from(Some(home), Some(xdg), Some(state)).expect("state"),
            PathBuf::from("/tmp/s1")
        );
        assert_eq!(
            resolve_journal_dir_from(Some(home), Some(xdg), None).expect("xdg"),
            PathBuf::from("/tmp/x/skynet/daemon-journal")
        );
        assert_eq!(
            resolve_journal_dir_from(Some(home), None, None).expect("home"),
            PathBuf::from("/tmp/h/.local/state/skynet/daemon-journal")
        );
        assert!(resolve_journal_dir_from(None, None, None).is_err());
    }

    #[test]
    fn frame_epoch_survives_rotation_even_without_a_live_session() {
        let dir = temp_dir("frame-epoch");
        for epoch in 1..=3 {
            let mut journal = DaemonJournal::open(&dir, 1024).unwrap();
            journal.append("daemon.started", None, json!({})).unwrap();
            for _ in 0..12 {
                journal
                    .append("stop", None, json!({"source":"cli"}))
                    .unwrap();
            }
            assert!(journal.previous_path().exists());
            assert_eq!(journal.recovery_state().unwrap().frame_epoch, epoch);
        }
        fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn recover_unresolved_intents_marks_dispatch_in_doubt_once() {
        let dir = temp_dir("recover");
        {
            let mut journal = DaemonJournal::open(&dir, 64 * 1024).expect("open");
            journal
                .append(
                    "action.dispatch",
                    Some("sess_1"),
                    json!({"action_id": "a1", "action": "click"}),
                )
                .expect("dispatch");
            journal
                .append(
                    "action.dispatch",
                    Some("sess_1"),
                    json!({"action_id": "a2", "action": "click"}),
                )
                .expect("dispatch 2");
            journal
                .append(
                    "action.result",
                    Some("sess_1"),
                    json!({"action_id": "a2", "ok": true}),
                )
                .expect("result 2");
        }
        {
            let mut journal = DaemonJournal::open(&dir, 64 * 1024).expect("reopen 1");
            let recovered = journal.recover_unresolved_intents().expect("recover 1");
            assert_eq!(recovered.len(), 1);
            assert_eq!(recovered[0].kind, "action.in_doubt");
            assert_eq!(recovered[0].data["action_id"], "a1");
        }
        {
            let mut journal = DaemonJournal::open(&dir, 64 * 1024).expect("reopen 2");
            let recovered = journal.recover_unresolved_intents().expect("recover 2");
            assert!(recovered.is_empty(), "in_doubt recovery must be idempotent");
        }
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn cross_boot_seq_collision_does_not_mask_previous_boot_in_doubt() {
        let dir = temp_dir("cross-boot-seq");
        let dispatch_seq = {
            let mut boot_a = DaemonJournal::open(&dir, 64 * 1024).expect("boot a");
            let record = boot_a
                .append(
                    "action.dispatch",
                    Some("sess_a"),
                    json!({"action_id": "a1", "action": "click"}),
                )
                .expect("boot a dispatch");
            record.seq
        };
        {
            let mut boot_b = DaemonJournal::open(&dir, 64 * 1024).expect("boot b");
            boot_b
                .append(
                    "action.result",
                    Some("sess_b"),
                    json!({"action_id": "b1", "dispatch_seq": dispatch_seq, "ok": true}),
                )
                .expect("boot b unrelated result with colliding seq");
        }
        {
            let mut boot_c = DaemonJournal::open(&dir, 64 * 1024).expect("boot c");
            let recovered = boot_c.recover_unresolved_intents().expect("recover boot c");
            assert_eq!(
                recovered.len(),
                1,
                "boot b result with seq {dispatch_seq} must not mask boot a crashed dispatch"
            );
            assert_eq!(recovered[0].kind, "action.in_doubt");
            assert_eq!(recovered[0].data["action_id"], "a1");
            assert_eq!(recovered[0].data["dispatch_seq"], dispatch_seq);
        }
        {
            let mut boot_d = DaemonJournal::open(&dir, 64 * 1024).expect("boot d");
            let recovered = boot_d.recover_unresolved_intents().expect("recover boot d");
            assert!(
                recovered.is_empty(),
                "boot a in_doubt must stay idempotent on subsequent boot"
            );
        }
        let _ = fs::remove_dir_all(&dir);
    }
}
