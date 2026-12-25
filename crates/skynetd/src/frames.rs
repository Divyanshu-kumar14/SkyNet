//! Immutable frame publication.
//!
//! A frame becomes visible only after its `memfd` carries
//! `F_SEAL_WRITE | F_SEAL_SHRINK | F_SEAL_GROW | F_SEAL_SEAL` and a read-only
//! mapping of the sealed bytes has succeeded. Publication hands readers a
//! duplicated descriptor plus a lease; the daemon keeps the original descriptor
//! so a slot can be reused after `release`, but never while a reader still holds
//! its lease.
//!
//! Wire metadata names the descriptor `fd_index` and the timestamp `ts`; see
//! `proto/v1/frame.schema.json`.

use std::ffi::c_void;
use std::fmt;
use std::io;
use std::os::fd::{AsFd, BorrowedFd, OwnedFd};

use rustix::fs::{
    MemfdFlags, SealFlags, copy_file_range, fcntl_add_seals, fcntl_get_seals, ftruncate,
    memfd_create,
};
use rustix::io::{Errno, pwrite};
use rustix::mm::{MapFlags, ProtFlags, mmap, munmap};
use skynet_protocol::Target;

/// The seals every published frame must carry before its descriptor is exposed.
pub const MANDATORY_SEALS: SealFlags = SealFlags::WRITE
    .union(SealFlags::SHRINK)
    .union(SealFlags::GROW)
    .union(SealFlags::SEAL);

/// Pixel layout of a published frame. Only BGRA is defined in protocol v1.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum PixelFormat {
    Bgra,
}

impl PixelFormat {
    /// Protocol name used in frame metadata.
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Bgra => "BGRA",
        }
    }
}

/// A captured frame that has not been sealed yet.
#[derive(Debug, Clone, PartialEq)]
pub struct BgraFrame {
    /// Tightly packed BGRA pixels, exactly `stride * height` bytes.
    pub data: Vec<u8>,
    /// Identity of the observation target.
    pub target: Target,
    pub width: u32,
    pub height: u32,
    pub stride: u32,
    /// Seconds since the Unix epoch.
    pub timestamp: f64,
}

/// A per-reader lease over one published frame.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub struct LeaseId(u64);

impl LeaseId {
    /// Numeric lease value. The wire representation is `lease-{value}`.
    pub const fn get(self) -> u64 {
        self.0
    }
}

impl fmt::Display for LeaseId {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(formatter, "lease-{}", self.0)
    }
}

/// An immutable frame descriptor with its metadata.
///
/// On the wire the descriptor is named by its position in the `SCM_RIGHTS`
/// array (`fd_index`) and `lease` is rendered as `lease-{n}`.
#[derive(Debug)]
pub struct Frame {
    /// A duplicated descriptor for the sealed `memfd`. The daemon keeps its own
    /// descriptor so leases stay independent.
    pub fd: OwnedFd,
    pub seq: u64,
    pub lease: LeaseId,
    pub target: Target,
    pub width: u32,
    pub height: u32,
    pub stride: u32,
    pub format: PixelFormat,
    pub timestamp: f64,
}

/// The handle returned by [`FrameRegistry::publish`].
#[derive(Debug)]
pub struct FrameLease {
    frame: Frame,
}

impl FrameLease {
    pub const fn frame(&self) -> &Frame {
        &self.frame
    }

    pub const fn seq(&self) -> u64 {
        self.frame.seq
    }

    pub const fn lease(&self) -> LeaseId {
        self.frame.lease
    }

    pub fn into_frame(self) -> Frame {
        self.frame
    }
}

/// Tracks sealed slots and the leases that keep them from being replaced.
#[derive(Debug)]
pub struct FrameRegistry {
    slots: Vec<Slot>,
    next_seq: u64,
    next_lease: u64,
    limit: u64,
}

impl Default for FrameRegistry {
    fn default() -> Self {
        Self::new()
    }
}

#[derive(Debug)]
struct Slot {
    /// Kept open while a lease is outstanding; closed when the lease is
    /// released so disconnect/release does not leak sealed descriptors.
    fd: Option<OwnedFd>,
    seq: u64,
    lease: Option<LeaseId>,
}

impl FrameRegistry {
    pub fn new() -> Self {
        Self {
            slots: Vec::new(),
            next_seq: 1,
            next_lease: 1,
            limit: u64::MAX,
        }
    }

    pub(crate) fn for_epoch(epoch: u32) -> Self {
        let base = u64::from(epoch) << 32;
        Self {
            next_seq: base + 1,
            next_lease: base + 1,
            limit: base | u64::from(u32::MAX),
            ..Self::new()
        }
    }

    /// Seal a captured frame and publish it under a new lease.
    ///
    /// Nothing becomes visible until sealing, seal verification, and a read-only
    /// mapping of the captured bytes have all succeeded. On failure the
    /// unpublished descriptor is closed and no slot is consumed.
    pub fn publish(&mut self, frame: BgraFrame) -> Result<FrameLease, FrameError> {
        self.publish_with(frame, default_alloc)
    }

    /// Publish tightly packed BGRA pixels borrowed from a capture mapping.
    ///
    /// This avoids an extra intermediate frame copy while using the exact same
    /// validation, sealing, slot and lease path as [`Self::publish`].
    #[allow(clippy::too_many_arguments)]
    pub fn publish_slice(
        &mut self,
        data: &[u8],
        target: Target,
        width: u32,
        height: u32,
        stride: u32,
        timestamp: f64,
    ) -> Result<FrameLease, FrameError> {
        self.publish_raw(
            data,
            target,
            width,
            height,
            stride,
            timestamp,
            default_alloc,
        )
    }

    /// Seal and publish a memfd that already holds tightly packed BGRA pixels.
    ///
    /// Used for the zero-copy capture path: the compositor filled the `wl_shm`
    /// memfd and the capture backend normalized it in place. Sealing still
    /// happens here, before the descriptor becomes visible.
    #[allow(clippy::too_many_arguments)]
    pub fn publish_owned_fd(
        &mut self,
        fd: OwnedFd,
        byte_len: usize,
        target: Target,
        width: u32,
        height: u32,
        stride: u32,
        timestamp: f64,
    ) -> Result<FrameLease, FrameError> {
        target
            .validate()
            .map_err(|error| FrameError::InvalidTarget(error.to_string()))?;
        let length = validate_frame_parts(byte_len, width, height, stride, timestamp)?;
        seal_immutable(&fd)?;
        verify_mapping_readable(&fd, length)?;
        self.finish_publish(fd, target, width, height, stride, timestamp)
    }

    /// Publish pixels by copying directly from an existing memfd/shm file.
    ///
    /// `expected` is the capture mapping used to verify the sealed frame's
    /// read-only mapping. Kernel `copy_file_range` avoids a userspace bounce
    /// buffer; unsupported kernels fall back to `pwrite`.
    #[allow(clippy::too_many_arguments)]
    pub fn publish_from_fd(
        &mut self,
        source: BorrowedFd<'_>,
        expected: &[u8],
        target: Target,
        width: u32,
        height: u32,
        stride: u32,
        timestamp: f64,
    ) -> Result<FrameLease, FrameError> {
        target
            .validate()
            .map_err(|error| FrameError::InvalidTarget(error.to_string()))?;
        let length = validate_frame_parts(expected.len(), width, height, stride, timestamp)?;
        let fd = default_alloc().map_err(FrameError::Allocate)?;
        ftruncate(&fd, length as u64).map_err(|error| FrameError::Write(error.into()))?;
        if let Err(error) = copy_range(source, &fd, length) {
            if error.raw_os_error() == Some(rustix::io::Errno::NOSYS.raw_os_error())
                || error.raw_os_error() == Some(rustix::io::Errno::XDEV.raw_os_error())
                || error.raw_os_error() == Some(rustix::io::Errno::INVAL.raw_os_error())
            {
                write_all(&fd, expected)?;
            } else {
                return Err(FrameError::Write(error));
            }
        }
        seal_immutable(&fd)?;
        verify_read_only_mapping(&fd, length, expected)?;
        self.finish_publish(fd, target, width, height, stride, timestamp)
    }

    /// Adopt an already-sealed memfd produced by another registry.
    ///
    /// The descriptor must already carry every mandatory seal and expose a
    /// readable mapping of exactly `stride * height` bytes. Sealing is never
    /// skipped or relaxed on this path.
    #[allow(clippy::too_many_arguments)]
    pub fn adopt_sealed_fd(
        &mut self,
        fd: OwnedFd,
        target: Target,
        width: u32,
        height: u32,
        stride: u32,
        timestamp: f64,
    ) -> Result<FrameLease, FrameError> {
        target
            .validate()
            .map_err(|error| FrameError::InvalidTarget(error.to_string()))?;
        let expected = u64::from(stride)
            .checked_mul(u64::from(height))
            .ok_or(FrameError::InvalidFrame("frame size overflows"))?;
        let length = usize::try_from(expected)
            .map_err(|_| FrameError::InvalidFrame("frame size overflows"))?;
        validate_frame_parts(length, width, height, stride, timestamp)?;
        let seals = fcntl_get_seals(&fd).map_err(|error| FrameError::Sealing(error.into()))?;
        if !seals.contains(MANDATORY_SEALS) {
            return Err(FrameError::MissingSeals(seals));
        }
        verify_mapping_readable(&fd, length)?;
        self.finish_publish(fd, target, width, height, stride, timestamp)
    }

    /// Publication body with an injectable allocator so tests can force a
    /// post-allocation failure and verify that cleanup closes the descriptor.
    fn publish_with<F>(&mut self, frame: BgraFrame, allocate: F) -> Result<FrameLease, FrameError>
    where
        F: FnOnce() -> io::Result<OwnedFd>,
    {
        self.publish_raw(
            &frame.data,
            frame.target,
            frame.width,
            frame.height,
            frame.stride,
            frame.timestamp,
            allocate,
        )
    }

    #[allow(clippy::too_many_arguments)]
    fn publish_raw<F>(
        &mut self,
        data: &[u8],
        target: Target,
        width: u32,
        height: u32,
        stride: u32,
        timestamp: f64,
        allocate: F,
    ) -> Result<FrameLease, FrameError>
    where
        F: FnOnce() -> io::Result<OwnedFd>,
    {
        target
            .validate()
            .map_err(|error| FrameError::InvalidTarget(error.to_string()))?;
        let length = validate_frame_parts(data.len(), width, height, stride, timestamp)?;
        let fd = allocate().map_err(FrameError::Allocate)?;
        ftruncate(&fd, length as u64).map_err(|error| FrameError::Write(error.into()))?;
        write_all(&fd, data)?;
        seal_immutable(&fd)?;
        verify_read_only_mapping(&fd, length, data)?;
        self.finish_publish(fd, target, width, height, stride, timestamp)
    }

    fn finish_publish(
        &mut self,
        fd: OwnedFd,
        target: Target,
        width: u32,
        height: u32,
        stride: u32,
        timestamp: f64,
    ) -> Result<FrameLease, FrameError> {
        // The frame is now immutable. Only create the reader-visible descriptor
        // after every safety step above has succeeded.
        let reader_fd = fd.try_clone().map_err(FrameError::CloneDescriptor)?;

        let seq = self.next_seq;
        let lease = LeaseId(self.next_lease);
        if seq >= self.limit || self.next_lease >= self.limit {
            return Err(FrameError::InvalidFrame("frame identifiers exhausted"));
        }
        self.next_seq += 1;
        self.next_lease += 1;

        let slot = Slot {
            fd: Some(fd),
            seq,
            lease: Some(lease),
        };
        match self.slots.iter().position(|slot| slot.lease.is_none()) {
            Some(index) => self.slots[index] = slot,
            None => self.slots.push(slot),
        }

        Ok(FrameLease {
            frame: Frame {
                fd: reader_fd,
                seq,
                lease,
                target,
                width,
                height,
                stride,
                format: PixelFormat::Bgra,
                timestamp,
            },
        })
    }

    /// Acknowledge that a reader has finished with `lease` on frame `seq`.
    ///
    /// The slot becomes reusable only after this succeeds. Releasing an unknown,
    /// foreign, or already-released lease is rejected.
    pub fn release(&mut self, seq: u64, lease: LeaseId) -> Result<(), FrameError> {
        let Some(slot) = self.slots.iter_mut().find(|slot| slot.seq == seq) else {
            return Err(FrameError::UnknownFrame(seq));
        };
        if slot.lease != Some(lease) {
            return Err(FrameError::UnknownLease { seq, lease });
        }
        slot.lease = None;
        slot.fd = None;
        Ok(())
    }

    /// Number of allocated slots, including released slots waiting for reuse.
    pub fn slot_count(&self) -> usize {
        self.slots.len()
    }

    /// Sequence number that the next published frame will receive.
    pub fn next_seq(&self) -> u64 {
        self.next_seq
    }

    /// Sequence number of the most recently published frame, or 0 if none.
    pub fn latest_seq(&self) -> u64 {
        if self.slots.is_empty() {
            0
        } else {
            self.next_seq - 1
        }
    }

    /// Number of still-open sealed slot descriptors. Used by disconnect and
    /// sender-crash tests to prove descriptor cleanup.
    pub fn live_descriptor_count(&self) -> usize {
        self.slots.iter().filter(|slot| slot.fd.is_some()).count()
    }
}

/// Apply and verify the mandatory seals. Fails closed; there is no optional
/// seal fallback.
pub fn seal_immutable<Fd: AsFd>(fd: Fd) -> Result<(), FrameError> {
    let fd = fd.as_fd();
    fcntl_add_seals(fd, MANDATORY_SEALS).map_err(|error| FrameError::Sealing(error.into()))?;
    let applied = fcntl_get_seals(fd).map_err(|error| FrameError::Sealing(error.into()))?;
    if !applied.contains(MANDATORY_SEALS) {
        return Err(FrameError::MissingSeals(applied));
    }
    Ok(())
}

fn default_alloc() -> io::Result<OwnedFd> {
    memfd_create(
        "skynet-frame",
        MemfdFlags::CLOEXEC | MemfdFlags::ALLOW_SEALING,
    )
    .map_err(io::Error::from)
}

fn validate_frame_parts(
    data_len: usize,
    width: u32,
    height: u32,
    stride: u32,
    timestamp: f64,
) -> Result<usize, FrameError> {
    if width == 0 {
        return Err(FrameError::InvalidFrame("width must be positive"));
    }
    if height == 0 {
        return Err(FrameError::InvalidFrame("height must be positive"));
    }
    if !timestamp.is_finite() || timestamp < 0.0 {
        return Err(FrameError::InvalidFrame(
            "timestamp must be finite and non-negative",
        ));
    }
    let minimum_stride = u64::from(width) * 4;
    if u64::from(stride) < minimum_stride {
        return Err(FrameError::InvalidFrame(
            "stride is smaller than four bytes per pixel",
        ));
    }
    let expected = u64::from(stride)
        .checked_mul(u64::from(height))
        .ok_or(FrameError::InvalidFrame("frame size overflows"))?;
    let expected =
        usize::try_from(expected).map_err(|_| FrameError::InvalidFrame("frame size overflows"))?;
    if data_len != expected {
        return Err(FrameError::InvalidFrame(
            "data length does not match stride * height",
        ));
    }
    Ok(expected)
}

fn copy_range(source: BorrowedFd<'_>, destination: &OwnedFd, length: usize) -> io::Result<()> {
    let mut offset = 0_u64;
    let length = length as u64;
    while offset < length {
        let mut input_offset = offset;
        let mut output_offset = offset;
        let remaining = usize::try_from(length - offset)
            .map_err(|_| io::Error::from(io::ErrorKind::InvalidInput))?;
        let copied = copy_file_range(
            source,
            Some(&mut input_offset),
            destination,
            Some(&mut output_offset),
            remaining,
        )
        .map_err(io::Error::from)?;
        if copied == 0 {
            return Err(io::ErrorKind::WriteZero.into());
        }
        offset += copied as u64;
    }
    Ok(())
}

fn write_all(fd: &OwnedFd, data: &[u8]) -> Result<(), FrameError> {
    let mut offset = 0;
    while offset < data.len() {
        match pwrite(fd, &data[offset..], offset as u64) {
            Ok(0) => {
                return Err(FrameError::Write(io::ErrorKind::WriteZero.into()));
            }
            Ok(written) => offset += written,
            Err(Errno::INTR) => continue,
            Err(error) => return Err(FrameError::Write(error.into())),
        }
    }
    Ok(())
}

fn verify_mapping_readable(fd: &OwnedFd, length: usize) -> Result<(), FrameError> {
    let stat = rustix::fs::fstat(fd).map_err(|error| FrameError::Mapping(error.into()))?;
    let expected_len = i64::try_from(length).map_err(|_| FrameError::MappingMismatch)?;
    if stat.st_size != expected_len {
        return Err(FrameError::MappingMismatch);
    }
    if length == 0 {
        return Ok(());
    }
    // Touch both ends so the mapping is proven readable.
    with_read_only_mapping(fd, length, |bytes| {
        std::hint::black_box((bytes[0], bytes[length - 1]));
    })
    .map_err(FrameError::Mapping)
}

fn verify_read_only_mapping(
    fd: &OwnedFd,
    length: usize,
    expected: &[u8],
) -> Result<(), FrameError> {
    let matches = with_read_only_mapping(fd, length, |mapped| mapped == expected)
        .map_err(FrameError::Mapping)?;
    if !matches {
        return Err(FrameError::MappingMismatch);
    }
    Ok(())
}

/// Map the first `length` bytes of `fd` read-only, pass them to `read`, then unmap.
///
/// Refuses to map past the end of the file, which would fault on access.
pub fn with_read_only_mapping<T>(
    fd: impl AsFd,
    length: usize,
    read: impl FnOnce(&[u8]) -> T,
) -> io::Result<T> {
    let fd = fd.as_fd();
    let size = rustix::fs::fstat(fd)?.st_size;
    if u64::try_from(size).map_or(true, |size| size < length as u64) {
        return Err(io::Error::new(
            io::ErrorKind::UnexpectedEof,
            "mapping is longer than the file",
        ));
    }
    if length == 0 {
        return Ok(read(&[]));
    }
    // SAFETY: the file holds at least `length` bytes (checked above). The
    // mapping is read-only and shared, the slice does not outlive `read`, and
    // the mapping is unmapped before returning.
    unsafe {
        let pointer = mmap(
            std::ptr::null_mut::<c_void>(),
            length,
            ProtFlags::READ,
            MapFlags::SHARED,
            fd,
            0,
        )?;
        let result = read(std::slice::from_raw_parts(pointer.cast::<u8>(), length));
        munmap(pointer, length)?;
        Ok(result)
    }
}

/// Errors from frame publication and lease handling.
#[derive(Debug)]
pub enum FrameError {
    InvalidFrame(&'static str),
    InvalidTarget(String),
    Allocate(io::Error),
    Write(io::Error),
    Sealing(io::Error),
    MissingSeals(SealFlags),
    Mapping(io::Error),
    MappingMismatch,
    CloneDescriptor(io::Error),
    UnknownFrame(u64),
    UnknownLease { seq: u64, lease: LeaseId },
}

impl fmt::Display for FrameError {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::InvalidFrame(reason) => write!(formatter, "invalid frame: {reason}"),
            Self::InvalidTarget(reason) => write!(formatter, "invalid frame target: {reason}"),
            Self::Allocate(error) => write!(formatter, "cannot allocate a frame memfd: {error}"),
            Self::Write(error) => write!(formatter, "cannot write frame pixels: {error}"),
            Self::Sealing(error) => write!(formatter, "cannot seal frame memfd: {error}"),
            Self::MissingSeals(applied) => {
                write!(
                    formatter,
                    "mandatory seals are missing (applied: {applied:?})"
                )
            }
            Self::Mapping(error) => write!(formatter, "cannot map sealed frame: {error}"),
            Self::MappingMismatch => {
                write!(formatter, "read-only mapping does not match captured bytes")
            }
            Self::CloneDescriptor(error) => {
                write!(formatter, "cannot duplicate the sealed descriptor: {error}")
            }
            Self::UnknownFrame(seq) => write!(formatter, "no published frame with seq {seq}"),
            Self::UnknownLease { seq, lease } => {
                write!(formatter, "frame {seq} has no outstanding lease {lease}")
            }
        }
    }
}

impl std::error::Error for FrameError {
    fn source(&self) -> Option<&(dyn std::error::Error + 'static)> {
        match self {
            Self::Allocate(error)
            | Self::Write(error)
            | Self::Sealing(error)
            | Self::Mapping(error)
            | Self::CloneDescriptor(error) => Some(error),
            Self::InvalidFrame(_)
            | Self::InvalidTarget(_)
            | Self::MissingSeals(_)
            | Self::MappingMismatch
            | Self::UnknownFrame(_)
            | Self::UnknownLease { .. } => None,
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use skynet_protocol::TargetKind;

    fn frame() -> BgraFrame {
        BgraFrame {
            data: vec![0x2a; 4 * 3 * 4],
            target: Target {
                kind: TargetKind::Window,
                address: Some("0xabc".to_owned()),
                connector: None,
                observation_seq: 1,
            },
            width: 4,
            height: 3,
            stride: 16,
            timestamp: 1.0,
        }
    }

    fn descriptors_named(name: &str) -> usize {
        std::fs::read_dir("/proc/self/fd")
            .expect("procfs is available")
            .filter_map(Result::ok)
            .filter(|entry| {
                std::fs::read_link(entry.path())
                    .map(|target| target.to_string_lossy().contains(name))
                    .unwrap_or(false)
            })
            .count()
    }

    #[test]
    fn exhausted_identifiers_cannot_reuse_a_live_lease() {
        let mut registry = FrameRegistry::new();
        registry.next_seq = u64::MAX - 1;
        registry.next_lease = u64::MAX - 1;
        let live = registry.publish(frame()).unwrap();
        assert!(matches!(
            registry.publish(frame()),
            Err(FrameError::InvalidFrame(_))
        ));
        assert_eq!(registry.live_descriptor_count(), 1);
        registry.release(live.seq(), live.lease()).unwrap();
    }

    #[test]
    fn sealing_failure_closes_the_unpublished_descriptor_and_keeps_the_slot_free() {
        let name = "skynet-test-unsealable";
        let mut registry = FrameRegistry::new();
        let error = registry
            .publish_with(frame(), || {
                memfd_create(name, MemfdFlags::CLOEXEC).map_err(io::Error::from)
            })
            .expect_err("an unsealable memfd must fail publication");

        assert!(
            matches!(error, FrameError::Sealing(_)),
            "unexpected error: {error:?}"
        );
        assert_eq!(
            registry.slot_count(),
            0,
            "a failed publication must not consume a slot"
        );
        assert_eq!(
            descriptors_named(name),
            0,
            "the unpublished descriptor must be closed"
        );
    }

    #[test]
    fn publish_from_fd_rejects_mid_buffer_mismatch_before_publishing() {
        let expected = vec![0x2a; 4 * 3 * 4];
        let mut source_bytes = expected.clone();
        source_bytes[17] = 0xff;
        let source = default_alloc().expect("memfd");
        ftruncate(&source, source_bytes.len() as u64).expect("ftruncate");
        write_all(&source, &source_bytes).expect("write source");

        let mut registry = FrameRegistry::new();
        let error = registry
            .publish_from_fd(
                source.as_fd(),
                &expected,
                Target {
                    kind: TargetKind::Window,
                    address: Some("0xabc".to_owned()),
                    connector: None,
                    observation_seq: 1,
                },
                4,
                3,
                16,
                1.0,
            )
            .expect_err("mid-buffer mismatch must fail closed");
        assert!(matches!(error, FrameError::MappingMismatch));
        assert_eq!(registry.slot_count(), 0);
    }
}
