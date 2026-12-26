//! Best-effort bridge to the existing click-through overlay control socket.

use std::collections::VecDeque;
use std::io::Write;
use std::os::unix::net::UnixStream;
use std::path::PathBuf;
use std::sync::{Arc, Mutex, mpsc};
use std::time::Duration;

use serde_json::{Value, json};
use skynet_protocol::{Action, ActionProposal};

use crate::context::LogicalGeometry;

const QUEUE_LIMIT: usize = 24;

#[derive(Clone)]
pub(super) struct OverlayClient {
    pending: Arc<Mutex<VecDeque<Value>>>,
    wake: mpsc::SyncSender<()>,
}

fn lock_pending(pending: &Mutex<VecDeque<Value>>) -> std::sync::MutexGuard<'_, VecDeque<Value>> {
    pending.lock().unwrap_or_else(|err| err.into_inner())
}

impl OverlayClient {
    pub(super) fn queue() -> (Self, mpsc::Receiver<()>) {
        let (wake, ready) = mpsc::sync_channel(1);
        (
            Self {
                pending: Arc::default(),
                wake,
            },
            ready,
        )
    }

    pub(super) fn connect(path: PathBuf) -> Option<Self> {
        let (client, ready) = Self::queue();
        let pending = Arc::clone(&client.pending);
        std::thread::Builder::new()
            .name("annotations".into())
            .spawn(move || {
                while ready.recv().is_ok() {
                    loop {
                        let command = lock_pending(&pending).pop_front();
                        let Some(command) = command else { break };
                        if let Ok(mut stream) = UnixStream::connect(&path) {
                            let _ = stream.set_write_timeout(Some(Duration::from_millis(25)));
                            let _ = writeln!(stream, "{command}");
                        }
                    }
                }
            })
            .ok()?;
        Some(client)
    }

    fn queue_commands(&self, commands: impl IntoIterator<Item = Value>) {
        let mut pending = lock_pending(&self.pending);
        pending.extend(commands);
        while pending.len() > QUEUE_LIMIT {
            pending.pop_front();
        }
        let _ = self.wake.try_send(());
    }

    #[cfg(test)]
    pub(super) fn drain(&self) -> Vec<Value> {
        lock_pending(&self.pending).drain(..).collect()
    }

    pub(super) fn clear(&self) {
        self.queue_commands([json!({"command": "clear"})]);
    }

    pub(super) fn mark_action(
        &self,
        action: &ActionProposal,
        area: &LogicalGeometry,
    ) -> Option<ClearOnDrop<'_>> {
        let at = |x, y| (area.x + area.width * x, area.y + area.height * y);
        let annotate = |annotation| {
            json!({
                "command": "annotate", "annotation": annotation, "layout_coordinates": true,
            })
        };
        let point = |(x, y)| annotate(json!({"type":"point","x":x,"y":y}));
        let circle =
            |(x, y), radius| annotate(json!({"type":"circle","x":x,"y":y,"radius":radius}));
        let text = |(x, y), label: &str| annotate(json!({"type":"text","x":x,"y":y,"text":label}));
        let xy = || action.x.zip(action.y).map(|(x, y)| at(x.get(), y.get()));
        match action.action {
            Action::OverlayPoint => self.queue_commands([point(xy()?)]),
            Action::OverlayCircle => {
                let b = action.bbox?;
                let center = at(b.x.get() + b.w.get() / 2.0, b.y.get() + b.h.get() / 2.0);
                let radius = (area.width * b.w.get()).max(area.height * b.h.get()) / 2.0;
                self.queue_commands([circle(center, radius)]);
            }
            Action::OverlayText => {
                let a = action.anchor?;
                self.queue_commands([text(at(a.x.get(), a.y.get()), action.text.as_deref()?)]);
            }
            Action::Click | Action::Scroll | Action::Move | Action::Drag | Action::Type => {
                let (start, end) = match action.action {
                    Action::Drag => {
                        let (from, to) = (action.from?, action.to?);
                        (at(from.x.get(), from.y.get()), at(to.x.get(), to.y.get()))
                    }
                    Action::Type => {
                        let center = at(0.5, 0.5);
                        (center, center)
                    }
                    _ => (xy()?, xy()?),
                };
                self.queue_commands([
                    point(start),
                    circle(end, 12.0),
                    text((end.0 + 16.0, end.1 + 16.0), &action.action.wire_name()),
                ]);
                return Some(ClearOnDrop(self));
            }
            _ => {}
        }
        None
    }
}

pub(super) struct ClearOnDrop<'a>(&'a OverlayClient);

impl Drop for ClearOnDrop<'_> {
    fn drop(&mut self) {
        self.0.clear();
    }
}
