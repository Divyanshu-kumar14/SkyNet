use std::io::{self, BufRead, BufReader, Read, Write};
use std::os::unix::net::UnixStream;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::thread;
use std::time::Duration;

use serde_json::{Value, json};

const FRAME_LIMIT: u64 = 128 * 1024;

pub type Latest<T> = Arc<Mutex<Option<T>>>;

pub fn agent_socket() -> PathBuf {
    if let Some(path) = std::env::var_os("SKYNET_AGENT_SOCKET").filter(|path| !path.is_empty()) {
        return path.into();
    }
    std::env::var_os("XDG_RUNTIME_DIR")
        .map(PathBuf::from)
        .unwrap_or_default()
        .join("skynet/agent.sock")
}

pub fn connect(path: &Path, timeout: Duration) -> io::Result<BufReader<UnixStream>> {
    let stream = UnixStream::connect(path)?;
    let credentials = rustix::net::sockopt::socket_peercred(&stream)?;
    if credentials.uid.as_raw() != crate::effective_uid() {
        return Err(io::Error::new(
            io::ErrorKind::PermissionDenied,
            "socket peer UID mismatch",
        ));
    }
    stream.set_read_timeout(Some(timeout))?;
    stream.set_write_timeout(Some(Duration::from_secs(2)))?;
    Ok(BufReader::new(stream))
}

pub fn frame(reader: &mut impl BufRead) -> io::Result<Value> {
    let mut bytes = Vec::new();
    reader.take(FRAME_LIMIT + 1).read_until(b'\n', &mut bytes)?;
    if bytes.is_empty() {
        return Err(io::Error::new(
            io::ErrorKind::UnexpectedEof,
            "connection closed",
        ));
    }
    if bytes.len() as u64 > FRAME_LIMIT || bytes.last() != Some(&b'\n') {
        return Err(io::Error::new(
            io::ErrorKind::InvalidData,
            "invalid IPC frame size",
        ));
    }
    Ok(serde_json::from_slice(&bytes)?)
}

pub fn open(
    op: &str,
    payload: Value,
    control: bool,
    timeout: Duration,
) -> io::Result<BufReader<UnixStream>> {
    let path = agent_socket();
    let mut conn = if control {
        connect(&path.with_extension("ctl"), timeout).or_else(|error| {
            if error.kind() == io::ErrorKind::NotFound {
                connect(&path, timeout)
            } else {
                Err(error)
            }
        })?
    } else {
        connect(&path, timeout)?
    };
    writeln!(
        conn.get_mut(),
        "{}",
        json!({"id": "desktop", "op": op, "payload": payload})
    )?;
    Ok(conn)
}

pub fn agent_frame(reader: &mut impl BufRead) -> io::Result<Value> {
    let value = frame(reader)?;
    if value["id"] != "desktop" && value["id"] != "cli" {
        return Err(io::Error::new(
            io::ErrorKind::InvalidData,
            "unmatched runtime reply",
        ));
    }
    Ok(value)
}

pub fn result(reply: Value) -> Result<Value, String> {
    if reply["ok"] == true {
        return Ok(reply["result"].clone());
    }
    let code = reply["error"]["code"].as_str().unwrap_or("request_failed");
    let message = reply["error"]["message"]
        .as_str()
        .unwrap_or("Request failed");
    Err(format!("{} · {message}", code.replace('_', " ")))
}

pub fn watch(output: Latest<Result<(u64, u64, Value), String>>) {
    thread::spawn(move || {
        for epoch in 1..=u64::MAX {
            let watch = || -> io::Result<()> {
                let mut conn = open(
                    "agent.desktop_watch",
                    json!({}),
                    false,
                    Duration::from_secs(3),
                )?;
                let mut revision = 0;
                loop {
                    let mut reply = agent_frame(&mut conn)?;
                    if reply["heartbeat"].as_u64() == Some(revision) && revision != 0 {
                        continue;
                    }
                    let next = reply["revision"].as_u64().unwrap_or_default();
                    if next == 0 || !reply["snapshot"].is_object() {
                        return Err(io::Error::other(
                            result(reply)
                                .err()
                                .unwrap_or_else(|| "invalid desktop snapshot".to_owned()),
                        ));
                    }
                    if next > revision {
                        revision = next;
                        *output.lock().unwrap() =
                            Some(Ok((epoch, revision, reply["snapshot"].take())));
                    }
                }
            };
            if let Err(error) = watch() {
                *output.lock().unwrap() = Some(Err(error.to_string()));
                thread::sleep(Duration::from_secs(1));
            }
        }
    });
}

pub fn watch_stop(signal: Arc<AtomicBool>) {
    let Some(path) = crate::default_stop_socket() else {
        return;
    };
    thread::spawn(move || {
        loop {
            let subscribe = || -> io::Result<()> {
                let mut conn = connect(&path, Duration::from_secs(2))?;
                conn.get_mut().write_all(b"{\"command\":\"subscribe\"}\n")?;
                if frame(&mut conn)?["subscribed"] != true {
                    return Err(io::Error::other("stop subscription rejected"));
                }
                if std::env::var_os("SKYNET_DESKTOP_TRACE").is_some() {
                    eprintln!("skynet-desktop stop subscribed");
                }
                conn.get_ref().set_read_timeout(None)?;
                loop {
                    let event = frame(&mut conn)?;
                    if event["event"] == "stop" {
                        if std::env::var_os("SKYNET_DESKTOP_TRACE").is_some() {
                            eprintln!(
                                "skynet-desktop stop source {}",
                                event["source"].as_str().unwrap_or("unknown")
                            );
                        }
                        signal.store(true, Ordering::Release);
                    }
                }
            };
            let _ = subscribe();
            thread::sleep(Duration::from_secs(1));
        }
    });
}
