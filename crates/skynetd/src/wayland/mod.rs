//! Wayland protocol inspection.
//!
//! The registry probe is read-only: it connects, enumerates globals, and never
//! binds or emits input events.

pub mod protocols;
pub mod registry;

use std::collections::BTreeMap;
use std::io;
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::Instant;

use rustix::event::{PollFd, PollFlags, Timespec, poll};
use wayland_client::backend::WaylandError;
use wayland_client::globals::GlobalList;
use wayland_client::protocol::{wl_callback, wl_output, wl_registry};
use wayland_client::{Connection, Dispatch, EventQueue, Proxy, QueueHandle};

pub use registry::{
    Capabilities, GLOBAL_SHORTCUTS_GLOBAL, ProbeError, SCREENCOPY_GLOBAL, TOPLEVEL_EXPORT_GLOBAL,
    VIRTUAL_KEYBOARD_GLOBAL, VIRTUAL_POINTER_GLOBAL, probe,
};

#[derive(Default)]
pub(crate) struct Outputs(BTreeMap<u32, (String, wl_output::WlOutput)>);

impl Outputs {
    pub(crate) fn bind_initial<State>(&mut self, globals: &GlobalList, queue: &QueueHandle<State>)
    where
        State: Dispatch<wl_output::WlOutput, u32> + 'static,
    {
        for global in globals.contents().clone_list() {
            if global.interface == "wl_output" {
                self.bind(globals.registry(), queue, global.name, global.version);
            }
        }
    }

    fn bind<State>(
        &mut self,
        registry: &wl_registry::WlRegistry,
        queue: &QueueHandle<State>,
        name: u32,
        version: u32,
    ) where
        State: Dispatch<wl_output::WlOutput, u32> + 'static,
    {
        self.0.entry(name).or_insert_with(|| {
            let output = registry.bind(name, version.min(4), queue, name);
            (String::new(), output)
        });
    }

    pub(crate) fn registry_event<State>(
        &mut self,
        registry: &wl_registry::WlRegistry,
        queue: &QueueHandle<State>,
        event: wl_registry::Event,
    ) where
        State: Dispatch<wl_output::WlOutput, u32> + 'static,
    {
        match event {
            wl_registry::Event::Global {
                name,
                interface,
                version,
            } if interface == "wl_output" => {
                self.bind(registry, queue, name, version);
            }
            wl_registry::Event::GlobalRemove { name } => {
                if let Some((_, output)) = self.0.remove(&name)
                    && output.version() >= 3
                {
                    output.release();
                }
            }
            _ => {}
        }
    }

    pub(crate) fn output_event(&mut self, id: u32, event: wl_output::Event) {
        if let wl_output::Event::Name { name } = event
            && let Some((current, _)) = self.0.get_mut(&id)
        {
            *current = name;
        }
    }

    pub(crate) fn get(&self, name: &str) -> Option<&wl_output::WlOutput> {
        self.0
            .values()
            .find(|(current, _)| current == name)
            .map(|(_, output)| output)
    }
}

pub(crate) fn dispatch_ready<State>(
    queue: &mut EventQueue<State>,
    state: &mut State,
) -> Result<(), String> {
    if let Some(guard) = queue.prepare_read() {
        read_events(guard)?;
    }
    queue
        .dispatch_pending(state)
        .map_err(|error| format!("dispatch: {error}"))?;
    Ok(())
}

fn read_events(guard: wayland_client::backend::ReadEventsGuard) -> Result<(), String> {
    match guard.read() {
        Ok(_) => Ok(()),
        Err(WaylandError::Io(error)) if error.kind() == io::ErrorKind::WouldBlock => Ok(()),
        Err(error) => Err(format!("read: {error}")),
    }
}

pub(crate) fn dispatch_until<State>(
    queue: &mut EventQueue<State>,
    state: &mut State,
    deadline: Instant,
    mut ready: impl FnMut(&State) -> bool,
) -> Result<bool, String> {
    loop {
        queue
            .dispatch_pending(state)
            .map_err(|error| format!("dispatch: {error}"))?;
        if ready(state) {
            return Ok(true);
        }
        let now = Instant::now();
        if now >= deadline {
            return Ok(false);
        }
        let mut interest = PollFlags::IN;
        match queue.flush() {
            Ok(()) => {}
            Err(WaylandError::Io(error)) if error.kind() == io::ErrorKind::WouldBlock => {
                interest |= PollFlags::OUT;
            }
            Err(error) => return Err(format!("flush: {error}")),
        }
        let Some(guard) = queue.prepare_read() else {
            continue;
        };
        let fd = guard.connection_fd();
        let mut fds = [PollFd::new(&fd, interest)];
        let remaining = deadline - now;
        let timeout = Timespec {
            tv_sec: i64::try_from(remaining.as_secs()).unwrap_or(i64::MAX),
            tv_nsec: i64::from(remaining.subsec_nanos()),
        };
        match poll(&mut fds, Some(&timeout)) {
            Ok(0) => return Ok(false),
            Ok(_) if fds[0].revents().contains(PollFlags::NVAL) => {
                return Err("poll: Wayland connection descriptor is invalid".to_owned());
            }
            Ok(_)
                if fds[0]
                    .revents()
                    .intersects(PollFlags::IN | PollFlags::ERR | PollFlags::HUP) =>
            {
                read_events(guard)?;
            }
            Ok(_) => {}
            Err(rustix::io::Errno::INTR) => continue,
            Err(error) => return Err(format!("poll: {error}")),
        }
    }
}

pub(crate) fn sync<State>(
    connection: &Connection,
    queue: &mut EventQueue<State>,
    state: &mut State,
    deadline: Instant,
) -> Result<bool, String>
where
    State: Dispatch<wl_callback::WlCallback, Arc<AtomicBool>> + 'static,
{
    let done = Arc::new(AtomicBool::new(false));
    connection
        .display()
        .sync(&queue.handle(), Arc::clone(&done));
    dispatch_until(queue, state, deadline, |_| done.load(Ordering::Relaxed))
}

pub(crate) fn sync_done(event: wl_callback::Event, done: &AtomicBool) {
    if let wl_callback::Event::Done { .. } = event {
        done.store(true, Ordering::Relaxed);
    }
}

pub(crate) type SyncDone = Arc<AtomicBool>;
