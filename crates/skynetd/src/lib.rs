//! SkyNet session daemon.
//!
//! Provides the immutable frame registry and the read-only Wayland capability
//! probe. Daemon startup must pass the native-input capability gate before it
//! accepts frames or actions.

pub mod accessibility;
pub mod adapters;
pub mod capture;
pub mod confirmation;
pub mod context;
pub mod coordinates;
pub mod frames;
pub mod hardening;
pub mod image;
pub mod input;
pub mod journal;
pub mod metrics;
pub mod policy;
pub mod server;
pub mod service;
pub mod session;
pub mod session_guard;
pub mod stop;
pub mod watchdog;
pub mod wayland;
