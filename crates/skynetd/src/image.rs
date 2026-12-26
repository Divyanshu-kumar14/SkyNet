//! In-memory BGRA image operations used by capture and observation preprocessing.
//!
//! All functions operate on tightly packed raw pixels and never write files or
//! encode PNGs; encoding belongs only at an explicit external boundary.

use std::fmt;

/// Maximum pixels accepted by one operation (bounds allocation attempts).
pub const MAX_IMAGE_PIXELS: u64 = 64_000_000;
/// Maximum bytes accepted for one tightly packed BGRA buffer.
pub const MAX_IMAGE_BYTES: usize = 256 * 1024 * 1024;

/// Errors from in-memory image geometry operations.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ImageError {
    InvalidRequest(String),
    InvalidBuffer(String),
    Overflow(String),
}

impl ImageError {
    pub fn code(&self) -> &'static str {
        match self {
            Self::InvalidRequest(_) => "invalid_request",
            Self::InvalidBuffer(_) => "invalid_buffer",
            Self::Overflow(_) => "overflow",
        }
    }
}

impl fmt::Display for ImageError {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::InvalidRequest(message) => write!(formatter, "invalid image request: {message}"),
            Self::InvalidBuffer(message) => write!(formatter, "invalid image buffer: {message}"),
            Self::Overflow(message) => write!(formatter, "image size overflow: {message}"),
        }
    }
}

impl std::error::Error for ImageError {}

fn checked_dimensions(width: u32, height: u32, label: &str) -> Result<(usize, usize), ImageError> {
    if width == 0 || height == 0 {
        return Err(ImageError::InvalidRequest(format!(
            "{label} dimensions must be positive (got {width}x{height})"
        )));
    }
    let pixels = u64::from(width)
        .checked_mul(u64::from(height))
        .ok_or_else(|| ImageError::Overflow(format!("{label} pixel count overflows")))?;
    if pixels > MAX_IMAGE_PIXELS {
        return Err(ImageError::InvalidRequest(format!(
            "{label} pixel count {pixels} exceeds {MAX_IMAGE_PIXELS}"
        )));
    }
    let byte_len = pixels
        .checked_mul(4)
        .and_then(|bytes| usize::try_from(bytes).ok())
        .ok_or_else(|| ImageError::Overflow(format!("{label} byte length overflows")))?;
    if byte_len > MAX_IMAGE_BYTES {
        return Err(ImageError::InvalidRequest(format!(
            "{label} byte length {byte_len} exceeds {MAX_IMAGE_BYTES}"
        )));
    }
    Ok((
        usize::try_from(width).map_err(|_| ImageError::Overflow("width overflows".to_owned()))?,
        usize::try_from(height).map_err(|_| ImageError::Overflow("height overflows".to_owned()))?,
    ))
}

fn checked_bgra_len(
    src: &[u8],
    width: u32,
    height: u32,
    label: &str,
) -> Result<(usize, usize, usize), ImageError> {
    let (width_usize, height_usize) = checked_dimensions(width, height, label)?;
    let expected = width_usize
        .checked_mul(height_usize)
        .and_then(|pixels| pixels.checked_mul(4))
        .ok_or_else(|| ImageError::Overflow(format!("{label} size overflows")))?;
    if src.len() != expected {
        return Err(ImageError::InvalidBuffer(format!(
            "buffer has {} bytes but {width}x{height} BGRA needs {expected}",
            src.len()
        )));
    }
    Ok((width_usize, height_usize, expected))
}

/// Compute published dimensions after enforcing `max_width` without upscaling.
pub fn fit_dimensions(
    width: u32,
    height: u32,
    max_width: Option<u32>,
) -> Result<(u32, u32), ImageError> {
    checked_dimensions(width, height, "source")?;
    let Some(max_width) = max_width else {
        return Ok((width, height));
    };
    if max_width == 0 {
        return Err(ImageError::InvalidRequest(
            "max_width must be positive".to_owned(),
        ));
    }
    if width <= max_width {
        return Ok((width, height));
    }
    let scaled =
        (u64::from(height) * u64::from(max_width) + u64::from(width) / 2) / u64::from(width);
    let scaled = u32::try_from(scaled).unwrap_or(u32::MAX).max(1);
    Ok((max_width, scaled))
}

/// Resize tightly packed BGRA pixels with nearest-neighbor sampling in memory.
///
/// Nearest-neighbor keeps the transform O(dst pixels) and preserves exact
/// source colors for flat UI regions.
pub fn resize_bgra(
    src: &[u8],
    src_width: u32,
    src_height: u32,
    dst_width: u32,
    dst_height: u32,
) -> Result<Vec<u8>, ImageError> {
    let (src_w, src_h, _) = checked_bgra_len(src, src_width, src_height, "source")?;
    let (dst_w, dst_h) = checked_dimensions(dst_width, dst_height, "destination")?;
    if (dst_w, dst_h) == (src_w, src_h) {
        return Ok(src.to_vec());
    }
    Ok(sample_bgra(
        src,
        [src_w, src_h],
        src_w * 4,
        [dst_w, dst_h],
        false,
        false,
    ))
}

/// Sample validated SHM geometry directly, including padded and inverted rows.
pub(crate) fn sample_bgra(
    src: &[u8],
    [src_w, src_h]: [usize; 2],
    stride: usize,
    [dst_w, dst_h]: [usize; 2],
    y_invert: bool,
    opaque: bool,
) -> Vec<u8> {
    let columns: Vec<_> = (0..dst_w).map(|x| x * src_w / dst_w).collect();
    let mut out = vec![0; dst_w * dst_h * 4];
    for (y, destination) in out.chunks_exact_mut(dst_w * 4).enumerate() {
        let sy = y * src_h / dst_h;
        let row = if y_invert { src_h - 1 - sy } else { sy } * stride;
        let pixels = src[row..row + src_w * 4].as_chunks::<4>().0;
        for (pixel, &column) in destination.as_chunks_mut::<4>().0.iter_mut().zip(&columns) {
            *pixel = pixels[column];
            if opaque {
                pixel[3] = 0xff;
            }
        }
    }
    out
}

/// Downscale tightly packed BGRA pixels; upscaling is rejected.
pub fn downscale_bgra(
    src: &[u8],
    src_width: u32,
    src_height: u32,
    dst_width: u32,
    dst_height: u32,
) -> Result<Vec<u8>, ImageError> {
    if src_width == 0 || src_height == 0 || dst_width == 0 || dst_height == 0 {
        return Err(ImageError::InvalidRequest(format!(
            "downscale dimensions must be positive (got {src_width}x{src_height} -> {dst_width}x{dst_height})"
        )));
    }
    if dst_width > src_width || dst_height > src_height {
        return Err(ImageError::InvalidRequest(format!(
            "downscale cannot upscale {src_width}x{src_height} -> {dst_width}x{dst_height}"
        )));
    }
    resize_bgra(src, src_width, src_height, dst_width, dst_height)
}

/// Crop a tightly packed BGRA buffer to `(x, y, width, height)` in memory.
pub fn crop_bgra(
    src: &[u8],
    src_width: u32,
    src_height: u32,
    x: u32,
    y: u32,
    width: u32,
    height: u32,
) -> Result<Vec<u8>, ImageError> {
    let (src_w, src_h, _) = checked_bgra_len(src, src_width, src_height, "source")?;
    let (crop_w, crop_h) = checked_dimensions(width, height, "crop")?;
    let crop_x = usize::try_from(x).map_err(|_| ImageError::Overflow("x overflows".to_owned()))?;
    let crop_y = usize::try_from(y).map_err(|_| ImageError::Overflow("y overflows".to_owned()))?;
    let end_x = crop_x
        .checked_add(crop_w)
        .ok_or_else(|| ImageError::Overflow("crop x extent overflows".to_owned()))?;
    let end_y = crop_y
        .checked_add(crop_h)
        .ok_or_else(|| ImageError::Overflow("crop y extent overflows".to_owned()))?;
    if end_x > src_w || end_y > src_h {
        return Err(ImageError::InvalidRequest(format!(
            "crop ({x},{y},{width},{height}) exceeds source {src_width}x{src_height}"
        )));
    }
    let src_row_bytes = src_w
        .checked_mul(4)
        .ok_or_else(|| ImageError::Overflow("source stride overflows".to_owned()))?;
    let crop_row_bytes = crop_w
        .checked_mul(4)
        .ok_or_else(|| ImageError::Overflow("crop stride overflows".to_owned()))?;
    let mut out = vec![0_u8; crop_row_bytes * crop_h];
    for row in 0..crop_h {
        let src_start = (crop_y + row) * src_row_bytes + crop_x * 4;
        let src_end = src_start + crop_row_bytes;
        let dst_start = row * crop_row_bytes;
        out[dst_start..dst_start + crop_row_bytes].copy_from_slice(&src[src_start..src_end]);
    }
    Ok(out)
}

/// Fraction of pixels whose grayscale difference exceeds `threshold` (0..=255).
pub fn changed_fraction_bgra(
    before: &[u8],
    after: &[u8],
    width: u32,
    height: u32,
    threshold: u8,
) -> Result<f64, ImageError> {
    let (w, h, expected) = checked_bgra_len(before, width, height, "before")?;
    if after.len() != expected {
        return Err(ImageError::InvalidBuffer(format!(
            "after buffer has {} bytes but {width}x{height} BGRA needs {expected}",
            after.len()
        )));
    }
    let mut changed = 0_u64;
    for index in 0..w * h {
        let offset = index * 4;
        let before_luma = (u16::from(before[offset])
            + u16::from(before[offset + 1])
            + u16::from(before[offset + 2]))
            / 3;
        let after_luma = (u16::from(after[offset])
            + u16::from(after[offset + 1])
            + u16::from(after[offset + 2]))
            / 3;
        let delta = before_luma.abs_diff(after_luma);
        if delta > u16::from(threshold) {
            changed += 1;
        }
    }
    Ok(changed as f64 / (w * h) as f64)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn solid(width: u32, height: u32, bgra: [u8; 4]) -> Vec<u8> {
        bgra.iter()
            .copied()
            .cycle()
            .take((width * height * 4) as usize)
            .collect()
    }

    #[test]
    fn fit_dimensions_bounds_without_upscaling() {
        assert_eq!(
            fit_dimensions(1920, 1080, Some(1280)).expect("fit"),
            (1280, 720)
        );
        assert_eq!(
            fit_dimensions(1024, 768, Some(1280)).expect("native"),
            (1024, 768)
        );
        assert_eq!(fit_dimensions(800, 600, None).expect("native"), (800, 600));
        assert!(fit_dimensions(0, 100, Some(1280)).is_err());
        assert!(fit_dimensions(100, 100, Some(0)).is_err());
        assert!(fit_dimensions(u32::MAX, u32::MAX, None).is_err());
    }

    #[test]
    fn resize_bgra_scales_both_directions_and_preserves_color() {
        let src = solid(3, 2, [10, 20, 30, 255]);
        let down = resize_bgra(&src, 3, 2, 1, 1).expect("downscale");
        assert_eq!(down, vec![10, 20, 30, 255]);
        let up = resize_bgra(&src, 3, 2, 6, 4).expect("upscale");
        assert_eq!(up.len(), 6 * 4 * 4);
        assert!(
            up.as_chunks::<4>()
                .0
                .iter()
                .all(|pixel| *pixel == [10, 20, 30, 255])
        );
    }

    #[test]
    fn sample_bgra_handles_padding_inversion_and_opaque_alpha() {
        let source = [
            1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 99, 99, 99, 99, 13, 14, 15, 16, 17, 18, 19, 20,
            21, 22, 23, 24, 99, 99, 99, 99,
        ];
        assert_eq!(
            sample_bgra(&source, [3, 2], 16, [2, 1], true, true),
            [13, 14, 15, 255, 17, 18, 19, 255]
        );
    }

    #[test]
    fn downscale_bgra_rejects_upscale_zero_and_short_buffers() {
        let src = solid(4, 4, [1, 2, 3, 255]);
        assert!(downscale_bgra(&src, 4, 4, 5, 4).is_err());
        assert!(downscale_bgra(&src, 4, 4, 0, 2).is_err());
        assert!(downscale_bgra(&src[..8], 4, 4, 2, 2).is_err());
    }

    #[test]
    fn crop_bgra_copies_rows_without_stride_drift() {
        let mut src = vec![0_u8; 3 * 2 * 4];
        for index in 0..6_u8 {
            let offset = usize::from(index) * 4;
            src[offset..offset + 4].copy_from_slice(&[index, index, index, 255]);
        }
        let cropped = crop_bgra(&src, 3, 2, 1, 1, 2, 1).expect("crop");
        assert_eq!(cropped.len(), 2 * 4);
        assert_eq!(cropped[0..4], [4, 4, 4, 255]);
        assert_eq!(cropped[4..8], [5, 5, 5, 255]);
        assert!(crop_bgra(&src, 3, 2, 2, 0, 2, 1).is_err());
        assert!(crop_bgra(&src, 3, 2, 0, 0, 0, 1).is_err());
        assert!(crop_bgra(&src[..8], 3, 2, 0, 0, 1, 1).is_err());
    }

    #[test]
    fn changed_fraction_detects_modified_pixels() {
        let before = solid(2, 2, [0, 0, 0, 255]);
        let mut after = before.clone();
        after[0..4].copy_from_slice(&[255, 255, 255, 255]);
        let fraction = changed_fraction_bgra(&before, &after, 2, 2, 8).expect("diff");
        assert!((fraction - 0.25).abs() < 1e-9);
        assert_eq!(
            changed_fraction_bgra(&before, &after[..4], 2, 2, 8).map_err(|e| e.code()),
            Err("invalid_buffer")
        );
    }
}
