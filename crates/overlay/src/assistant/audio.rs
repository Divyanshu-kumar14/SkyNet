use std::io::{BufReader, Write};
use std::process::{Child, ChildStdin, Command, Stdio};
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, Ordering};
use std::thread;

use super::ipc::{Latest, frame};

#[derive(Default)]
pub struct Transcript {
    pub mic: String,
    pub partial: String,
    pub final_text: String,
    pub final_sequence: u64,
    pub auto_send: bool,
}

pub struct Microphone {
    child: Child,
    lease: Option<ChildStdin>,
    stop_requested: Arc<AtomicBool>,
    tts: bool,
}

impl Microphone {
    pub fn start(device: &str, tts: bool, latest: Latest<Transcript>) -> std::io::Result<Self> {
        let mut command = Command::new("skynet");
        command.args(["desktop-voice", "--device", device]);
        if tts {
            command.arg("--tts");
        }
        let mut child = command
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .spawn()?;
        let mut reader = BufReader::new(child.stdout.take().unwrap());
        let lease = child.stdin.take();
        let stop_requested = Arc::new(AtomicBool::new(false));
        let stop_signal = stop_requested.clone();
        thread::spawn(move || {
            let mut state = Transcript::default();
            while let Ok(event) = frame(&mut reader) {
                if event["kind"] == "final" && event["emergency_stop"] == true {
                    stop_signal.store(true, Ordering::Release);
                    continue;
                }
                if let Some(error) = event["error"].as_str() {
                    state.mic = format!("Microphone unavailable · {error}");
                }
                if let Some(mic) = event["mic"].as_str() {
                    state.mic = mic.to_owned();
                    if mic != "Listening" {
                        state.partial.clear();
                    }
                }
                if let Some(text) = event["transcript"].as_str() {
                    match event["kind"].as_str() {
                        Some("partial") => state.partial = text.chars().take(2000).collect(),
                        Some("final") => {
                            state.final_text = text.chars().take(2000).collect();
                            state.final_sequence += 1;
                            state.auto_send = event["auto_send"] == true;
                            state.partial.clear();
                        }
                        Some("started") => state.partial.clear(),
                        _ => {}
                    }
                }
                *latest.lock().unwrap() = Some(Transcript {
                    mic: state.mic.clone(),
                    partial: state.partial.clone(),
                    final_text: state.final_text.clone(),
                    final_sequence: state.final_sequence,
                    auto_send: state.auto_send,
                });
            }
        });
        Ok(Self {
            child,
            lease,
            stop_requested,
            tts,
        })
    }

    pub fn speak(&mut self, sequence: u64, text: &str) -> std::io::Result<()> {
        if self.tts
            && let Some(lease) = self.lease.as_mut()
        {
            let text: String = text.chars().take(512).collect();
            let command = serde_json::json!({"sequence": sequence, "text": text});
            writeln!(lease, "{command}")?;
        }
        Ok(())
    }

    pub fn spoken_replies(&self) -> bool {
        self.tts && self.enabled()
    }

    pub fn mute(&mut self) {
        self.lease.take();
    }

    pub fn enabled(&self) -> bool {
        self.lease.is_some()
    }

    pub fn take_stop_request(&self) -> bool {
        self.enabled() && self.stop_requested.swap(false, Ordering::AcqRel)
    }

    pub fn running(&mut self) -> bool {
        matches!(self.child.try_wait(), Ok(None))
    }
}

pub fn speak(text: String) -> std::io::Result<Child> {
    let mut child = Command::new("espeak-ng")
        .arg("--stdin")
        .stdin(Stdio::piped())
        .stdout(Stdio::null())
        .spawn()?;
    let mut input = child.stdin.take().unwrap();
    thread::spawn(move || {
        let _ = input.write_all(text.as_bytes());
    });
    Ok(child)
}
