//! Coordinate mapping from normalized observation targets to compositor layout
//! coordinates.
//!
//! Physical pixels, logical compositor coordinates, and normalized model
//! coordinates are kept distinct. A normalized point is interpreted inside the
//! exact observation it was produced for; the target identity, observation
//! sequence, transform, scale, and logical rectangle are revalidated against
//! the live geometry immediately before mapping. A moved, resized, rescaled,
//! rotated, or retargeted observation is rejected rather than retargeted.

use crate::capture::Observation;
use crate::context::{CompositorState, ContextError, LogicalGeometry, MonitorInfo, Transform};
use skynet_protocol::{Target, TargetKind};

/// Tolerance for comparing observation and live geometry. Logical coordinates
/// are integers or scaled by an exact JSON float; anything beyond this is a
/// real move/resize/scale change.
const GEOMETRY_EPSILON: f64 = 1e-3;

/// A point in global compositor layout coordinates.
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct CompositorPoint {
    pub x: f64,
    pub y: f64,
}

/// The bounding box of the enabled outputs in compositor layout coordinates.
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct LayoutBounds {
    pub x: f64,
    pub y: f64,
    pub width: f64,
    pub height: f64,
}

impl LayoutBounds {
    pub const fn new(x: f64, y: f64, width: f64, height: f64) -> Self {
        Self {
            x,
            y,
            width,
            height,
        }
    }

    pub fn right(&self) -> f64 {
        self.x + self.width
    }

    pub fn bottom(&self) -> f64 {
        self.y + self.height
    }

    /// True when `point` lies inside the layout bounding box, allowing a small
    /// tolerance for floating-point rounding at the right/bottom edges.
    pub fn contains(&self, point: CompositorPoint) -> bool {
        point.x >= self.x - GEOMETRY_EPSILON
            && point.x <= self.right() + GEOMETRY_EPSILON
            && point.y >= self.y - GEOMETRY_EPSILON
            && point.y <= self.bottom() + GEOMETRY_EPSILON
    }
}

/// Identity, observed geometry, live geometry, and layout for an input target.
#[derive(Debug, Clone, PartialEq)]
pub struct CurrentTarget {
    /// The observation this action was derived from.
    pub observation: Observation,
    /// The live compositor geometry of the target right before injection.
    pub logical_geometry: LogicalGeometry,
    /// The live output transform for the target.
    pub transform: Transform,
    /// The monitor containing (or equal to) the target.
    pub monitor: String,
    /// Bounding box of the compositor layout used for absolute pointer extents.
    pub layout: LayoutBounds,
}

impl CurrentTarget {
    pub fn new(
        observation: Observation,
        logical_geometry: LogicalGeometry,
        transform: Transform,
        monitor: String,
        layout: LayoutBounds,
    ) -> Self {
        Self {
            observation,
            logical_geometry,
            transform,
            monitor,
            layout,
        }
    }

    /// Resolve the target from a live compositor snapshot and validate it
    /// against the observation it was captured from.
    pub fn from_state(
        state: &CompositorState,
        observation: &Observation,
    ) -> Result<Self, CoordinateError> {
        validate_observation(observation)?;
        if observation.active_window.as_ref().is_some_and(|before| {
            state
                .active_window
                .as_ref()
                .is_none_or(|now| now.address != before.address || now.class != before.class)
        }) {
            return Err(CoordinateError::StaleTarget(
                "focused window or class changed since observation".to_owned(),
            ));
        }
        if observation.target.kind == TargetKind::Window
            && state
                .active_window
                .as_ref()
                .map(|window| window.address.as_str())
                != observation.target.address.as_deref()
        {
            return Err(CoordinateError::StaleTarget(
                "target window no longer has focus".to_owned(),
            ));
        }
        let resolved = state
            .resolve_target(&observation.target)
            .map_err(|error| match error {
                ContextError::UnknownWindow { address } => {
                    CoordinateError::StaleTarget(format!("window {address} is gone"))
                }
                ContextError::UnknownMonitor { name } => {
                    CoordinateError::StaleTarget(format!("monitor {name} is gone"))
                }
                ContextError::DisabledMonitor { name } => {
                    CoordinateError::StaleTarget(format!("monitor {name} is disabled"))
                }
                ContextError::StaleTarget(reason) => {
                    CoordinateError::StaleTarget(format!("target no longer valid: {reason}"))
                }
                other => {
                    CoordinateError::InvalidObservation(format!("cannot resolve target: {other}"))
                }
            })?;
        validate_live_geometry(&resolved.logical, &resolved.transform)?;
        if !geometry_matches(&observation.logical_geometry, &resolved.logical) {
            return Err(CoordinateError::StaleTarget(
                "target geometry changed since observation".to_owned(),
            ));
        }
        if observation.transform != resolved.transform {
            return Err(CoordinateError::StaleTarget(
                "target transform changed since observation".to_owned(),
            ));
        }
        if observation.target.kind == TargetKind::Monitor
            && observation.target.connector.as_deref() != Some(resolved.monitor.as_str())
        {
            return Err(CoordinateError::StaleTarget(
                "monitor identity changed since observation".to_owned(),
            ));
        }
        let layout = state.layout_bounds()?;
        Ok(Self {
            observation: observation.clone(),
            logical_geometry: resolved.logical,
            transform: resolved.transform,
            monitor: resolved.monitor,
            layout,
        })
    }

    pub fn target(&self) -> &Target {
        &self.observation.target
    }

    /// True when `observation` is identical to the observation this target was
    /// resolved from.
    pub fn matches_observation(&self, observation: &Observation) -> bool {
        observations_match(observation, &self.observation)
    }
}

/// Typed coordinate mapping errors.
#[derive(Debug, Clone, PartialEq)]
pub enum CoordinateError {
    InvalidTarget(String),
    InvalidObservation(String),
    NonFinite(String),
    OutOfRange { x: f64, y: f64 },
    StaleTarget(String),
    LayoutUnavailable(String),
}

impl CoordinateError {
    pub fn code(&self) -> &'static str {
        match self {
            Self::InvalidTarget(_) => "invalid_target",
            Self::InvalidObservation(_) => "invalid_observation",
            Self::NonFinite(_) => "non_finite_coordinate",
            Self::OutOfRange { .. } => "coordinate_out_of_range",
            Self::StaleTarget(_) => "stale_target",
            Self::LayoutUnavailable(_) => "layout_unavailable",
        }
    }
}

impl std::fmt::Display for CoordinateError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Self::InvalidTarget(reason) => write!(f, "invalid target: {reason}"),
            Self::InvalidObservation(reason) => write!(f, "invalid observation: {reason}"),
            Self::NonFinite(field) => write!(f, "non-finite coordinate {field}"),
            Self::OutOfRange { x, y } => {
                write!(f, "normalized coordinates ({x}, {y}) are outside 0..=1")
            }
            Self::StaleTarget(reason) => write!(f, "stale target: {reason}"),
            Self::LayoutUnavailable(reason) => write!(f, "layout unavailable: {reason}"),
        }
    }
}

impl std::error::Error for CoordinateError {}

/// Map a normalized point in an observation target to compositor layout
/// coordinates, rejecting stale or changed targets.
pub fn map_normalized(
    observation: &Observation,
    x: f64,
    y: f64,
    current_geometry: &CurrentTarget,
) -> Result<CompositorPoint, CoordinateError> {
    validate_observation(observation)?;
    if !x.is_finite() {
        return Err(CoordinateError::NonFinite("x".to_owned()));
    }
    if !y.is_finite() {
        return Err(CoordinateError::NonFinite("y".to_owned()));
    }
    if !(0.0..=1.0).contains(&x) || !(0.0..=1.0).contains(&y) {
        return Err(CoordinateError::OutOfRange { x, y });
    }

    if !observations_match(observation, &current_geometry.observation) {
        return Err(CoordinateError::StaleTarget(
            "resolved target does not match the observation".to_owned(),
        ));
    }
    validate_live_geometry(
        &current_geometry.logical_geometry,
        &current_geometry.transform,
    )?;
    if current_geometry.transform != observation.transform {
        return Err(CoordinateError::StaleTarget(
            "target transform changed since observation".to_owned(),
        ));
    }
    if !geometry_matches(
        &observation.logical_geometry,
        &current_geometry.logical_geometry,
    ) {
        return Err(CoordinateError::StaleTarget(
            "target geometry changed since observation".to_owned(),
        ));
    }
    if observation.target.kind == TargetKind::Monitor
        && observation.target.connector.as_deref() != Some(current_geometry.monitor.as_str())
    {
        return Err(CoordinateError::StaleTarget(
            "monitor identity changed since observation".to_owned(),
        ));
    }

    let logical = current_geometry.logical_geometry;
    let mapped = CompositorPoint {
        x: logical.x + x * logical.width,
        y: logical.y + y * logical.height,
    };
    if !mapped.x.is_finite() || !mapped.y.is_finite() {
        return Err(CoordinateError::NonFinite("mapped point".to_owned()));
    }
    Ok(mapped)
}

impl CompositorState {
    /// Bounding box of all enabled outputs in logical layout coordinates.
    pub fn layout_bounds(&self) -> Result<LayoutBounds, CoordinateError> {
        let mut iter = self.monitors.iter().filter(|monitor| !monitor.disabled);
        let first = iter
            .next()
            .ok_or_else(|| CoordinateError::LayoutUnavailable("no enabled monitors".to_owned()))?;
        let first = checked_monitor_geometry(first)?;
        let mut min_x = first.x;
        let mut min_y = first.y;
        let mut max_x = first.x + first.width;
        let mut max_y = first.y + first.height;
        for monitor in iter {
            let geometry = checked_monitor_geometry(monitor)?;
            min_x = min_x.min(geometry.x);
            min_y = min_y.min(geometry.y);
            max_x = max_x.max(geometry.x + geometry.width);
            max_y = max_y.max(geometry.y + geometry.height);
        }
        let width = max_x - min_x;
        let height = max_y - min_y;
        if !width.is_finite() || !height.is_finite() || width <= 0.0 || height <= 0.0 {
            return Err(CoordinateError::LayoutUnavailable(
                "monitor layout has no positive extent".to_owned(),
            ));
        }
        Ok(LayoutBounds::new(min_x, min_y, width, height))
    }
}

fn checked_monitor_geometry(monitor: &MonitorInfo) -> Result<LogicalGeometry, CoordinateError> {
    let geometry = monitor.logical_geometry();
    validate_live_geometry(&geometry, &monitor.transform)?;
    Ok(geometry)
}

fn validate_observation(observation: &Observation) -> Result<(), CoordinateError> {
    observation
        .target
        .validate()
        .map_err(|error| CoordinateError::InvalidTarget(error.to_string()))?;
    if observation.target.observation_seq != observation.seq {
        return Err(CoordinateError::StaleTarget(format!(
            "observation sequence {} does not match target sequence {}",
            observation.seq, observation.target.observation_seq
        )));
    }
    validate_live_geometry(&observation.logical_geometry, &observation.transform)?;
    if observation.pixel_geometry.width == 0 || observation.pixel_geometry.height == 0 {
        return Err(CoordinateError::InvalidObservation(
            "pixel geometry must be positive".to_owned(),
        ));
    }
    Ok(())
}

fn validate_live_geometry(
    geometry: &LogicalGeometry,
    _transform: &Transform,
) -> Result<(), CoordinateError> {
    if !geometry.x.is_finite()
        || !geometry.y.is_finite()
        || !geometry.width.is_finite()
        || !geometry.height.is_finite()
        || !geometry.scale.is_finite()
    {
        return Err(CoordinateError::InvalidObservation(
            "target geometry contains a non-finite value".to_owned(),
        ));
    }
    if geometry.width <= 0.0 || geometry.height <= 0.0 || geometry.scale <= 0.0 {
        return Err(CoordinateError::InvalidObservation(
            "target geometry must have positive size and scale".to_owned(),
        ));
    }
    Ok(())
}

fn observations_match(left: &Observation, right: &Observation) -> bool {
    left.seq == right.seq
        && left.target == right.target
        && left.transform == right.transform
        && left.pixel_geometry == right.pixel_geometry
        && geometry_matches(&left.logical_geometry, &right.logical_geometry)
}

fn geometry_matches(left: &LogicalGeometry, right: &LogicalGeometry) -> bool {
    (left.x - right.x).abs() <= GEOMETRY_EPSILON
        && (left.y - right.y).abs() <= GEOMETRY_EPSILON
        && (left.width - right.width).abs() <= GEOMETRY_EPSILON
        && (left.height - right.height).abs() <= GEOMETRY_EPSILON
        && (left.scale - right.scale).abs() <= GEOMETRY_EPSILON
}
