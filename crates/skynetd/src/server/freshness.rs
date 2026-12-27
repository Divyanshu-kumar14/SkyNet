use crate::accessibility::atspi::{NodeBounds, UiNode, clip_bounds};
use crate::capture::Observation;
use crate::frames::{Frame, with_read_only_mapping};
use skynet_protocol::{Action, ActionProposal};
use std::os::fd::OwnedFd;
use std::sync::Arc;
use std::time::{Duration, Instant};

pub(super) struct FreshFrame {
    fd: Arc<OwnedFd>,
    pub(super) observation: Observation,
    pub(super) generation: u64,
    stride: usize,
    pub(super) published_at: Instant,
    pub(super) capture_duration: Duration,
}

impl FreshFrame {
    pub(super) fn new(
        frame: &Frame,
        mut observation: Observation,
        generation: u64,
        capture_duration: Duration,
    ) -> Result<Self, crate::frames::FrameError> {
        if observation.pixel_geometry.width != frame.width
            || observation.pixel_geometry.height != frame.height
        {
            return Err(crate::frames::FrameError::InvalidFrame(
                "observation and frame dimensions differ",
            ));
        }
        observation.seq = frame.seq;
        observation.target = frame.target.clone();
        Ok(Self {
            fd: Arc::clone(&frame.fd),
            observation,
            generation,
            stride: frame.stride as usize,
            published_at: Instant::now(),
            capture_duration,
        })
    }

    pub(super) fn matches(
        &self,
        latest: &Self,
        action: &ActionProposal,
        caret: Option<CaretScope>,
    ) -> bool {
        let before = &self.observation;
        let after = &latest.observation;
        if self.generation != latest.generation
            || before.target != action.target
            || before.target.kind != after.target.kind
            || before.target.address != after.target.address
            || before.target.connector != after.target.connector
            || before.logical_geometry != after.logical_geometry
            || before.pixel_geometry != after.pixel_geometry
            || before.transform != after.transform
            || self.stride != latest.stride
            || focus(before) != focus(after)
        {
            return false;
        }
        let width = before.pixel_geometry.width as usize;
        let height = before.pixel_geometry.height as usize;
        let region = match action.action {
            Action::Click | Action::Move | Action::Scroll | Action::Drag => {
                let Some(region) = PixelRegion::for_action(action, width, height) else {
                    return false;
                };
                region
            }
            // Keys have no pointer coordinate. Keep a full pixel comparison
            // alongside the live focused-window and AT-SPI checks.
            Action::Type | Action::Key => PixelRegion {
                left: 0,
                top: 0,
                right: width,
                bottom: height,
            },
            _ => return false,
        };
        let caret =
            caret.filter(|_| action.action == Action::Type && before.active_window.is_some());
        let length = self.stride * height;
        with_read_only_mapping(&self.fd, length, |before| {
            with_read_only_mapping(&latest.fd, length, |after| {
                region.unchanged(before, after, self.stride)
                    || caret.is_some_and(|caret| {
                        caret.pixels(width, height).only_caret_changed(
                            before,
                            after,
                            self.stride,
                            width,
                        )
                    })
            })
            .unwrap_or(false)
        })
        .unwrap_or(false)
    }
}

fn focus(observation: &Observation) -> Option<(&str, &str, i64)> {
    observation.active_window.as_ref().map(|window| {
        (
            window.address.as_str(),
            window.class.as_str(),
            window.workspace_id,
        )
    })
}

#[derive(Clone, Copy, PartialEq, Eq)]
pub(super) struct CaretScope {
    field: NodeBounds,
    window: NodeBounds,
}

impl CaretScope {
    pub(super) fn from_nodes(nodes: &[UiNode]) -> Option<Self> {
        let root = nodes
            .iter()
            .find(|node| matches!(node.role.as_str(), "frame" | "window"))?
            .bounds?;
        let window = NodeBounds { x: 0, y: 0, ..root };
        let mut focused = nodes.iter().filter(|node| {
            node.state.iter().any(|state| state == "focused")
                && node.state.iter().any(|state| state == "editable")
        });
        let node = focused.next()?;
        if node.sensitive || focused.next().is_some() {
            return None;
        }
        let field = clip_bounds(node.bounds?, window)?;
        Some(Self { field, window })
    }

    pub(super) fn from_nodes_in_monitor(
        nodes: &[UiNode],
        client: &crate::context::ClientInfo,
        monitor: &crate::context::MonitorInfo,
    ) -> Option<Self> {
        if monitor.disabled
            || monitor.transform != crate::context::Transform::Normal
            || client.width <= 0
            || client.height <= 0
        {
            return None;
        }
        let inner = Self::from_nodes(nodes)?;
        let logical = monitor.logical_geometry();
        if logical.width <= 0.0 || logical.height <= 0.0 {
            return None;
        }
        let monitor_bounds = NodeBounds {
            x: 0,
            y: 0,
            width: logical.width.round() as i32,
            height: logical.height.round() as i32,
        };
        let shifted = NodeBounds {
            x: client
                .x
                .checked_sub(monitor.x)?
                .checked_add(inner.field.x)?,
            y: client
                .y
                .checked_sub(monitor.y)?
                .checked_add(inner.field.y)?,
            width: inner.field.width,
            height: inner.field.height,
        };
        let field = clip_bounds(shifted, monitor_bounds)?;
        Some(Self {
            field,
            window: monitor_bounds,
        })
    }

    fn pixels(self, width: usize, height: usize) -> PixelRegion {
        let scale = |coordinate, logical_extent, pixel_extent| {
            (f64::from(coordinate) / f64::from(logical_extent) * pixel_extent as f64).round()
                as usize
        };
        PixelRegion {
            left: scale(self.field.x, self.window.width, width),
            top: scale(self.field.y, self.window.height, height),
            right: scale(self.field.x + self.field.width, self.window.width, width),
            bottom: scale(self.field.y + self.field.height, self.window.height, height),
        }
    }
}

struct PixelRegion {
    left: usize,
    top: usize,
    right: usize,
    bottom: usize,
}

impl PixelRegion {
    fn unchanged(&self, before: &[u8], after: &[u8], stride: usize) -> bool {
        (self.top..self.bottom).all(|y| {
            let row = y * stride;
            let range = row + 4 * self.left..row + 4 * self.right;
            before[range.clone()] == after[range]
        })
    }

    // Preserve the agent's caret-blink bounds for a verified editable field.
    // Every other pixel in the window must still match.
    fn only_caret_changed(&self, before: &[u8], after: &[u8], stride: usize, width: usize) -> bool {
        let mut left = width;
        let mut right = 0;
        let mut first_row = None;
        for (y, (old, new)) in before
            .chunks_exact(stride)
            .zip(after.chunks_exact(stride))
            .enumerate()
        {
            let old = &old[..4 * width];
            let new = &new[..4 * width];
            if old == new {
                continue;
            }
            if y < self.top || y >= self.bottom || y - *first_row.get_or_insert(y) >= 40 {
                return false;
            }
            for (x, (old, new)) in old
                .as_chunks::<4>()
                .0
                .iter()
                .zip(new.as_chunks::<4>().0)
                .enumerate()
            {
                if old != new {
                    if x < self.left || x >= self.right {
                        return false;
                    }
                    left = left.min(x);
                    right = right.max(x);
                    if right - left >= 4 {
                        return false;
                    }
                }
            }
        }
        first_row.is_some()
    }

    fn for_action(action: &ActionProposal, width: usize, height: usize) -> Option<Self> {
        let (mut left, mut top, mut right, mut bottom) = if action.action == Action::Drag {
            let (from, to) = (action.from?, action.to?);
            (
                from.x.get().min(to.x.get()),
                from.y.get().min(to.y.get()),
                from.x.get().max(to.x.get()),
                from.y.get().max(to.y.get()),
            )
        } else {
            let (x, y) = (action.x?.get(), action.y?.get());
            (x, y, x, y)
        };
        if let Some(bbox) = action.bbox {
            left = left.min(bbox.x.get());
            top = top.min(bbox.y.get());
            right = right.max(bbox.x.get() + bbox.w.get());
            bottom = bottom.max(bbox.y.get() + bbox.h.get());
        }
        // Include neighboring pixels even when the model supplies only a point.
        const MARGIN: usize = 8;
        let pixel =
            |coord: f64, dimension: usize| ((coord * dimension as f64) as usize).min(dimension - 1);
        Some(Self {
            left: pixel(left, width).saturating_sub(MARGIN),
            top: pixel(top, height).saturating_sub(MARGIN),
            right: (pixel(right, width) + MARGIN + 1).min(width),
            bottom: (pixel(bottom, height) + MARGIN + 1).min(height),
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn typing_only_tolerates_a_caret_sized_change_inside_the_focused_field() {
        let field = PixelRegion {
            left: 25,
            top: 10,
            right: 60,
            bottom: 60,
        };
        let before = vec![0; 64 * 64 * 4];
        let mut after = before.clone();
        for y in 15..30 {
            after[4 * (y * 64 + 32)] = 255;
        }
        assert!(field.only_caret_changed(&before, &after, 256, 64));
        after[4 * (20 * 64 + 36)] = 255;
        assert!(!field.only_caret_changed(&before, &after, 256, 64));
        after[4 * (20 * 64 + 36)] = 0;
        after[4] = 255;
        assert!(!field.only_caret_changed(&before, &after, 256, 64));
    }

    #[test]
    fn drag_region_covers_both_ends_and_the_supplied_bbox() {
        let action = serde_json::from_value(json!({
            "v": 1, "id": "drag-test", "action": "drag", "effect": "unknown", "timeout_ms": 500,
            "target": {"kind": "window", "address": "0xabc", "observation_seq": 1},
            "from": {"x": 1.0, "y": 0.5}, "to": {"x": 0.25, "y": 0.75},
            "duration_ms": 200,
            "bbox": {"x": 0.4, "y": 0.0, "w": 0.1, "h": 0.2}
        }))
        .unwrap();
        let region = PixelRegion::for_action(&action, 128, 128).unwrap();
        assert_eq!(
            (region.left, region.top, region.right, region.bottom),
            (24, 0, 128, 105)
        );
    }

    #[test]
    fn monitor_caret_scope_translates_window_field_into_monitor_pixels() {
        use crate::context::{ClientInfo, MonitorInfo, Transform};
        let monitor = MonitorInfo {
            id: 0,
            name: "HEADLESS-1".to_owned(),
            x: 100,
            y: 50,
            width: 1920,
            height: 1080,
            scale: 1.0,
            transform: Transform::Normal,
            focused: true,
            disabled: false,
            active_workspace_id: Some(1),
        };
        let client = ClientInfo {
            address: "0xabc".to_owned(),
            class: "dev.skynet.fixture".to_owned(),
            title: "Fixture".to_owned(),
            x: 300,
            y: 250,
            width: 400,
            height: 300,
            workspace_id: 1,
            workspace_name: "1".to_owned(),
            monitor: 0,
            mapped: true,
            hidden: false,
            floating: true,
            fullscreen: 0,
            focus_history_id: 0,
            pid: Some(42),
        };
        let nodes = vec![
            UiNode {
                role: "frame".to_owned(),
                name: "Fixture".to_owned(),
                state: vec![],
                bounds: Some(NodeBounds {
                    x: 0,
                    y: 0,
                    width: 400,
                    height: 300,
                }),
                actions: vec![],
                sensitive: false,
                trusted: true,
                filled: None,
                slider_percent: None,
            },
            UiNode {
                role: "text".to_owned(),
                name: "Code".to_owned(),
                state: vec!["focused".to_owned(), "editable".to_owned()],
                bounds: Some(NodeBounds {
                    x: 20,
                    y: 40,
                    width: 100,
                    height: 30,
                }),
                actions: vec![],
                sensitive: false,
                trusted: true,
                filled: None,
                slider_percent: None,
            },
        ];
        let scope = CaretScope::from_nodes_in_monitor(&nodes, &client, &monitor)
            .expect("normal monitor caret scope");
        let px = scope.pixels(1920, 1080);
        // client offset = (200, 200), field = (20, 40, 100, 30) -> (220, 240, 320, 270)
        assert_eq!((px.left, px.top, px.right, px.bottom), (220, 240, 320, 270));
    }
}
