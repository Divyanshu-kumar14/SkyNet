//! Frame registry tests: mandatory sealing, per-reader leases, and delayed readers.
//!
//! These tests deliberately operate on the returned descriptor the way a reader
//! would. A published frame must be immutable before it is visible, must stay
//! readable while a lease is outstanding, and must never be overwritten while a
//! reader still holds the previous slot.

use std::ffi::c_void;
use std::os::fd::OwnedFd;

use rustix::fs::{
    MemfdFlags, SealFlags, fcntl_add_seals, fcntl_get_seals, ftruncate, memfd_create,
};
use rustix::io::pwrite;
use rustix::mm::{MapFlags, ProtFlags, mmap, munmap};
use serde_json::Value;
use skynet_protocol::{Target, TargetKind};
use skynetd::frames::{BgraFrame, FrameError, FrameRegistry, MANDATORY_SEALS, seal_immutable};

const WIDTH: u32 = 4;
const HEIGHT: u32 = 3;
const STRIDE: u32 = WIDTH * 4;
const LEN: usize = (STRIDE * HEIGHT) as usize;
const TIMESTAMP: f64 = 1_766_000_000.123;

fn target() -> Target {
    Target {
        kind: TargetKind::Window,
        address: Some("0xabc".to_owned()),
        connector: None,
        observation_seq: 7,
    }
}

fn pixels(seed: u8) -> Vec<u8> {
    (0..LEN)
        .map(|offset| seed.wrapping_add(offset as u8))
        .collect()
}

fn frame(seed: u8) -> BgraFrame {
    BgraFrame {
        data: pixels(seed),
        target: target(),
        width: WIDTH,
        height: HEIGHT,
        stride: STRIDE,
        timestamp: TIMESTAMP,
    }
}

fn read_mapping(fd: &OwnedFd) -> Vec<u8> {
    // SAFETY: the fd is a sealed memfd with at least LEN bytes and the mapping is
    // PROT_READ only. The mapping is unmapped before returning.
    unsafe {
        let ptr = mmap(
            std::ptr::null_mut::<c_void>(),
            LEN,
            ProtFlags::READ,
            MapFlags::SHARED,
            fd,
            0,
        )
        .expect("read-only mapping of a published frame must succeed");
        let bytes = std::slice::from_raw_parts(ptr.cast::<u8>(), LEN).to_vec();
        munmap(ptr, LEN).expect("unmap");
        bytes
    }
}

#[test]
fn publish_applies_every_mandatory_seal_before_exposing_the_descriptor() {
    let mut registry = FrameRegistry::new();
    let lease = registry.publish(frame(0x10)).expect("publish");
    let fd = &lease.frame().fd;

    let seals = fcntl_get_seals(fd).expect("F_GET_SEALS");
    assert_eq!(
        seals, MANDATORY_SEALS,
        "published frame must carry exactly the mandatory seals"
    );
    assert!(
        seals.contains(SealFlags::WRITE | SealFlags::SHRINK | SealFlags::GROW | SealFlags::SEAL),
        "a mandatory seal is missing: {seals:?}"
    );
    assert!(
        !seals.contains(SealFlags::FUTURE_WRITE),
        "sealing must not silently rely on F_SEAL_FUTURE_WRITE"
    );
    assert_eq!(
        read_mapping(fd),
        pixels(0x10),
        "published bytes must match the captured frame"
    );

    let frame = lease.frame();
    assert_eq!(frame.width, WIDTH);
    assert_eq!(frame.height, HEIGHT);
    assert_eq!(frame.stride, STRIDE);
    assert_eq!(frame.target, target());
    assert_eq!(frame.timestamp, TIMESTAMP);
    assert_eq!(frame.format.as_str(), "BGRA");
}

#[test]
fn sealed_frame_rejects_writes_resizes_and_writable_mappings() {
    let mut registry = FrameRegistry::new();
    let lease = registry.publish(frame(0x40)).expect("publish");
    let fd = &lease.frame().fd;

    assert!(
        pwrite(fd, b"x", 0).is_err(),
        "sealed frame accepted a write"
    );
    assert!(ftruncate(fd, 0).is_err(), "sealed frame accepted a shrink");
    assert!(
        ftruncate(fd, (LEN + 4096) as u64).is_err(),
        "sealed frame accepted growth"
    );

    // SAFETY: we only probe whether a writable shared mapping is granted.
    let writable = unsafe {
        mmap(
            std::ptr::null_mut::<c_void>(),
            LEN,
            ProtFlags::WRITE,
            MapFlags::SHARED,
            fd,
            0,
        )
    };
    assert!(
        writable.is_err(),
        "writable shared mapping of a sealed frame succeeded"
    );
    assert!(
        fcntl_add_seals(fd, SealFlags::FUTURE_WRITE).is_err(),
        "a new seal was added after F_SEAL_SEAL"
    );
    assert_eq!(read_mapping(fd), pixels(0x40));
}

#[test]
fn sealing_fails_closed_on_a_memfd_that_cannot_accept_seals() {
    let fd = memfd_create("skynet-unsealable", MemfdFlags::CLOEXEC).expect("memfd_create");
    ftruncate(&fd, LEN as u64).expect("ftruncate");
    let before = fcntl_get_seals(&fd).expect("F_GET_SEALS");

    let error = seal_immutable(&fd).expect_err("sealing an unsealable memfd must fail");
    assert!(
        matches!(error, FrameError::Sealing(_)),
        "sealing failure must be typed, got {error:?}"
    );
    let after = fcntl_get_seals(&fd).expect("F_GET_SEALS");
    assert_eq!(after, before, "a failed seal must not change seals");
    assert!(
        !after.contains(SealFlags::WRITE),
        "a failed seal must never leave the frame writable: {after:?}"
    );
}

#[test]
fn adoption_rejects_each_missing_seal_and_wrong_lengths_before_publication() {
    let mut registry = FrameRegistry::new();
    let adopt = |registry: &mut FrameRegistry, seals, length| {
        let fd = memfd_create(
            "adopt-frame",
            MemfdFlags::ALLOW_SEALING | MemfdFlags::CLOEXEC,
        )
        .unwrap();
        ftruncate(&fd, length).unwrap();
        fcntl_add_seals(&fd, seals).unwrap();
        registry.adopt_sealed_fd(fd, target(), WIDTH, HEIGHT, STRIDE, TIMESTAMP)
    };
    for missing in [
        SealFlags::SEAL,
        SealFlags::WRITE,
        SealFlags::GROW,
        SealFlags::SHRINK,
    ] {
        assert!(matches!(
            adopt(&mut registry, MANDATORY_SEALS - missing, LEN as u64),
            Err(FrameError::MissingSeals(_))
        ));
    }
    for length in [LEN - 1, LEN + 1] {
        assert!(matches!(
            adopt(&mut registry, MANDATORY_SEALS, length as u64),
            Err(FrameError::MappingMismatch)
        ));
    }
    assert_eq!(registry.live_descriptor_count(), 0);
    assert_eq!(registry.slot_count(), 0);
    assert_eq!(
        adopt(&mut registry, MANDATORY_SEALS, LEN as u64)
            .unwrap()
            .seq(),
        1
    );
}

#[test]
fn duplicate_or_foreign_lease_release_is_rejected() {
    let mut registry = FrameRegistry::new();
    let first = registry.publish(frame(0x11)).expect("first publish");
    let second = registry.publish(frame(0x22)).expect("second publish");

    assert!(
        registry.release(first.seq(), second.lease()).is_err(),
        "releasing a foreign lease must fail"
    );
    assert!(
        registry.release(first.seq(), first.lease()).is_ok(),
        "releasing an outstanding lease must succeed"
    );
    assert!(
        registry.release(first.seq(), first.lease()).is_err(),
        "releasing the same lease twice must fail"
    );
    assert!(
        registry.release(9_999, second.lease()).is_err(),
        "releasing an unknown sequence must fail"
    );
    assert!(
        registry.release(second.seq(), second.lease()).is_ok(),
        "the unrelated outstanding lease must remain valid"
    );
}

#[test]
fn delayed_reader_keeps_old_bytes_while_new_frames_use_new_slots() {
    let mut registry = FrameRegistry::new();

    let first = registry.publish(frame(0x01)).expect("first publish");
    let first_bytes = read_mapping(&first.frame().fd);
    let second = registry.publish(frame(0x02)).expect("second publish");
    let second_bytes = read_mapping(&second.frame().fd);
    assert_eq!(
        registry.slot_count(),
        2,
        "a leased slot must not be replaced"
    );

    let third = registry.publish(frame(0x03)).expect("third publish");
    assert_eq!(
        registry.slot_count(),
        3,
        "a third frame needs a third slot while both leases are held"
    );

    // The delayed first reader still sees exactly its original bytes.
    assert_eq!(read_mapping(&first.frame().fd), first_bytes);
    assert_eq!(read_mapping(&second.frame().fd), second_bytes);

    registry
        .release(second.seq(), second.lease())
        .expect("release second");
    let fourth = registry.publish(frame(0x04)).expect("fourth publish");
    assert_eq!(
        registry.slot_count(),
        3,
        "the released slot must be reused instead of allocating a fourth"
    );

    // Reusing the released slot must never disturb the outstanding first reader.
    assert_eq!(read_mapping(&first.frame().fd), first_bytes);
    assert_eq!(read_mapping(&third.frame().fd), pixels(0x03));
    assert_eq!(read_mapping(&fourth.frame().fd), pixels(0x04));
}

#[test]
fn a_released_slot_is_reused() {
    let mut registry = FrameRegistry::new();
    let first = registry.publish(frame(0x31)).expect("first publish");
    assert_eq!(registry.slot_count(), 1);
    let stale_seq = first.seq();
    let stale_lease = first.lease();
    registry
        .release(first.seq(), first.lease())
        .expect("release first");

    let second = registry.publish(frame(0x32)).expect("second publish");
    assert_eq!(registry.slot_count(), 1, "a released slot should be reused");
    assert_eq!(read_mapping(&second.frame().fd), pixels(0x32));
    assert!(
        registry.release(stale_seq, stale_lease).is_err(),
        "a late release for the previous (seq, lease) must not affect the reused slot"
    );
}

#[test]
fn invalid_frames_fail_before_anything_is_published() {
    let mut registry = FrameRegistry::new();

    let mut short = frame(0x50);
    short.data.truncate(LEN - 1);
    assert!(matches!(
        registry.publish(short),
        Err(FrameError::InvalidFrame(_))
    ));

    let mut zero_width = frame(0x50);
    zero_width.width = 0;
    assert!(matches!(
        registry.publish(zero_width),
        Err(FrameError::InvalidFrame(_))
    ));

    let mut narrow_stride = frame(0x50);
    narrow_stride.stride = WIDTH * 4 - 4;
    assert!(matches!(
        registry.publish(narrow_stride),
        Err(FrameError::InvalidFrame(_))
    ));

    let mut bad_timestamp = frame(0x50);
    bad_timestamp.timestamp = f64::NAN;
    assert!(matches!(
        registry.publish(bad_timestamp),
        Err(FrameError::InvalidFrame(_))
    ));

    let mut bad_target = frame(0x50);
    bad_target.target.address = None;
    assert!(matches!(
        registry.publish(bad_target),
        Err(FrameError::InvalidTarget(_))
    ));

    assert_eq!(
        registry.slot_count(),
        0,
        "failed publications must not allocate a slot"
    );
    let good = registry.publish(frame(0x51)).expect("valid publish");
    assert_eq!(registry.slot_count(), 1);
    assert_eq!(read_mapping(&good.frame().fd), pixels(0x51));
}

#[test]
fn fresh_registry_starts_at_sequence_one() {
    let mut registry = FrameRegistry::default();
    let lease = registry.publish(frame(0x01)).expect("publish");
    assert_eq!(lease.seq(), 1, "sequence numbers start at one");
    assert_eq!(
        lease.lease().to_string(),
        "lease-1",
        "the default registry must not allocate lease-0"
    );
}

#[test]
fn frame_schema_documents_the_wire_metadata() {
    let path =
        std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../../proto/v1/frame.schema.json");
    let raw = std::fs::read_to_string(&path)
        .unwrap_or_else(|error| panic!("{} is missing: {error}", path.display()));
    let schema: Value = serde_json::from_str(&raw)
        .unwrap_or_else(|error| panic!("frame schema is invalid: {error}"));

    assert_eq!(
        schema["$schema"],
        "https://json-schema.org/draft/2020-12/schema"
    );
    assert_eq!(schema["$id"], "urn:skynet:proto:v1:frame");
    let fixture: Value =
        serde_json::from_str(include_str!("../../../proto/fixtures/valid-frame.json")).unwrap();
    let lease = FrameRegistry::new().publish(frame(0x10)).unwrap();
    let published = lease.frame();
    assert_eq!(
        fixture,
        serde_json::json!({
            "fd_index": 0,
            "seq": published.seq,
            "lease": published.lease.to_string(),
            "target": published.target,
            "width": published.width,
            "height": published.height,
            "stride": published.stride,
            "format": "BGRA",
            "ts": published.timestamp,
        })
    );
    assert_eq!(schema["properties"]["format"]["const"], "BGRA");
    for field in [
        "fd_index", "seq", "lease", "target", "width", "height", "stride", "format", "ts",
    ] {
        assert!(
            schema["required"]
                .as_array()
                .expect("required array")
                .iter()
                .any(|value| value == field),
            "frame schema is missing required field {field}"
        );
    }
}
