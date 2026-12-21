//! Optional accessibility enrichment with strict timeouts and trust boundaries.

pub mod atspi;

pub use atspi::{
    AtspiClient, AtspiError, AtspiProvider, AtspiWindow, DEFAULT_ATSPI_CACHE_TTL,
    DEFAULT_ATSPI_DEADLINE, MAX_ATSPI_DEPTH, MAX_ATSPI_NODES, NodeBounds, UiNode, ZbusAtspiClient,
    clip_bounds, sanitize_node,
};
