//! Pure-Rust terminal image decoder, Chafa-style 2x2 Unicode quadrant renderer,
//! and Retina PNG preparer for native terminal graphics protocols (Kitty / iTerm2).
//!
//! Features:
//! - Strict byte (10 MiB), dimension (8192 px), and total pixel-buffer (64 MiB) guards
//!   checked *before* full decoding, plus race-safe bounded file reading.
//! - Bounded decoded-image LRU cache in Rust so terminal resizes and sidebar drags never
//!   re-read or re-decode source files.
//! - Chafa-style 2x2 Unicode Quadrant (`▘▝▀▖▌▞▛▗▚▐▜▄▙▟█`) optimal perceptual 2-color
//!   quantizer (redmean perceptual RGB error + Lanczos3 resampling + mild unsharp mask),
//!   doubling horizontal resolution over 1x2 half-blocks while remaining 100% compatible
//!   with every monospace font.
//! - Fast Retina PNG preparation (`prepare_terminal_image_png`) for zero-blur native
//!   pixel rendering via Kitty Graphics Protocol and iTerm2 OSC 1337.

use image::codecs::png::{CompressionType, FilterType as PngFilterType, PngEncoder};
use image::imageops::FilterType;
use image::{ColorType, ImageEncoder, ImageReader, Limits, RgbaImage};
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::PyBytes;
use std::collections::VecDeque;
use std::fs::File;
use std::io::{Cursor, Read};
use std::path::Path;
use std::sync::{Arc, Mutex, OnceLock};
use std::time::UNIX_EPOCH;

/// Maximum raw encoded file size accepted before decoding (10 MiB).
pub const MAX_IMAGE_INPUT_BYTES: usize = 10 * 1024 * 1024;
/// Maximum decoded pixel dimension along either axis (prevents decompression bombs).
const MAX_DECODE_DIM: u32 = 8192;
/// Maximum decoded RGBA pixel buffer allocation allowed during decode (64 MiB).
const MAX_DECODE_ALLOC: u64 = 64 * 1024 * 1024;
/// Hard ceiling on output terminal grid dimensions.
const MAX_RENDER_COLS: u32 = 160;
const MAX_RENDER_ROWS: u32 = 60;
/// Maximum Retina pixel dimensions encoded for native terminal graphics protocols.
const MAX_NATIVE_PX_W: u32 = 1600;
const MAX_NATIVE_PX_H: u32 = 1200;
/// Pass through already-encoded small PNGs up to 1.5 MiB without re-encoding.
const PASSTHROUGH_PNG_MAX_BYTES: usize = 1_500_000;
/// Number of decoded RGBA images kept in the Rust LRU cache across resizes.
const DECODED_CACHE_LIMIT: usize = 16;
/// Maximum total decoded RGBA bytes kept in the Rust LRU cache (64 MiB).
const DECODED_CACHE_MAX_BYTES: usize = 64 * 1024 * 1024;

/// One rendered terminal row: sequence of RLE spans `(text, fg_hex, bg_hex_or_none)`.
pub type HalfBlockRow = Vec<(String, String, Option<String>)>;

/// Universal Unicode Block Elements for 2x2 quadrants (bit 0=TL, 1=TR, 2=BL, 3=BR).
const QUAD_CHARS: [char; 16] = [
    ' ', '▘', '▝', '▀', '▖', '▌', '▞', '▛', '▗', '▚', '▐', '▜', '▄', '▙', '▟', '█',
];

type DecodedCacheEntry = (u128, Arc<RgbaImage>, usize);

struct DecodedCache {
    entries: VecDeque<DecodedCacheEntry>,
    total_bytes: usize,
}

fn decoded_cache() -> &'static Mutex<DecodedCache> {
    static CACHE: OnceLock<Mutex<DecodedCache>> = OnceLock::new();
    CACHE.get_or_init(|| {
        Mutex::new(DecodedCache {
            entries: VecDeque::with_capacity(DECODED_CACHE_LIMIT),
            total_bytes: 0,
        })
    })
}

/// Fast 128-bit FNV-1a-style fingerprint for raw byte payloads (zero extra crate deps).
fn hash_bytes_128(data: &[u8]) -> u128 {
    let mut h1: u64 = 0xcbf29ce484222325;
    let mut h2: u64 = 0x84222325cbf29ce4;
    for (idx, &b) in data.iter().enumerate() {
        h1 ^= b as u64;
        h1 = h1.wrapping_mul(0x100000001b3);
        h2 ^= (b as u64).wrapping_add(idx as u64);
        h2 = h2.wrapping_mul(0x9e3779b185ebca87);
    }
    ((h1 as u128) << 64) | (h2 as u128) ^ (data.len() as u128)
}

fn hash_file_key(path: &str, size: u64, mtime_ns: u128) -> u128 {
    let mut h = hash_bytes_128(path.as_bytes());
    h ^= (size as u128).wrapping_mul(0x9e3779b97f4a7c15);
    h = h.rotate_left(37) ^ mtime_ns.wrapping_mul(0xbf58476d1ce4e5b9);
    h
}

fn cache_get_decoded(key: u128) -> Option<Arc<RgbaImage>> {
    let mut guard = decoded_cache().lock().ok()?;
    if let Some(pos) = guard.entries.iter().position(|(k, _, _)| *k == key) {
        let entry = guard.entries.remove(pos)?;
        let img = Arc::clone(&entry.1);
        guard.entries.push_back(entry);
        return Some(img);
    }
    None
}

fn cache_put_decoded(key: u128, img: Arc<RgbaImage>) {
    let bytes = img.as_raw().len();
    if bytes > DECODED_CACHE_MAX_BYTES {
        return;
    }
    if let Ok(mut guard) = decoded_cache().lock() {
        if let Some(pos) = guard.entries.iter().position(|(k, _, _)| *k == key) {
            if let Some((_, _, old_bytes)) = guard.entries.remove(pos) {
                guard.total_bytes = guard.total_bytes.saturating_sub(old_bytes);
            }
        }
        guard.entries.push_back((key, img, bytes));
        guard.total_bytes = guard.total_bytes.saturating_add(bytes);
        while guard.entries.len() > DECODED_CACHE_LIMIT
            || guard.total_bytes > DECODED_CACHE_MAX_BYTES
        {
            if let Some((_, _, evicted_bytes)) = guard.entries.pop_front() {
                guard.total_bytes = guard.total_bytes.saturating_sub(evicted_bytes);
            } else {
                break;
            }
        }
    }
}

/// Parse a `#rrggbb` hex colour string into `(r, g, b)`, defaulting to dark charcoal.
/// Always ASCII-safe and panic-free on arbitrary UTF-8 input.
fn parse_bg_rgb(bg_hex: Option<&str>) -> (u8, u8, u8) {
    if let Some(raw) = bg_hex {
        let hex = raw.trim().trim_start_matches('#');
        if hex.len() == 6 && hex.is_ascii() {
            if let (Ok(r), Ok(g), Ok(b)) = (
                u8::from_str_radix(&hex[0..2], 16),
                u8::from_str_radix(&hex[2..4], 16),
                u8::from_str_radix(&hex[4..6], 16),
            ) {
                return (r, g, b);
            }
        }
    }
    (0x23, 0x2a, 0x2e)
}

#[inline]
fn composite_rgba(px: [u8; 4], bg: (u8, u8, u8)) -> (u8, u8, u8) {
    let a = px[3] as u32;
    if a == 255 {
        return (px[0], px[1], px[2]);
    }
    if a == 0 {
        return bg;
    }
    let inv = 255 - a;
    let r = ((px[0] as u32 * a + bg.0 as u32 * inv + 127) / 255) as u8;
    let g = ((px[1] as u32 * a + bg.1 as u32 * inv + 127) / 255) as u8;
    let b = ((px[2] as u32 * a + bg.2 as u32 * inv + 127) / 255) as u8;
    (r, g, b)
}

#[inline]
fn rgb_hex(rgb: (u8, u8, u8)) -> String {
    format!("#{:02x}{:02x}{:02x}", rgb.0, rgb.1, rgb.2)
}

/// Fast perceptual squared color error (redmean weighted RGB).
#[inline]
fn perceptual_sq_err(a: (u8, u8, u8), b: (u8, u8, u8)) -> u64 {
    let dr = a.0 as i64 - b.0 as i64;
    let dg = a.1 as i64 - b.1 as i64;
    let db = a.2 as i64 - b.2 as i64;
    let rbar = (a.0 as i64 + b.0 as i64) / 2;
    let wr = 512 + rbar;
    let wg = 1024;
    let wb = 767 - rbar;
    (wr * dr * dr + wg * dg * dg + wb * db * db) as u64
}

type Rgb = (u8, u8, u8);
type QuadCell = (char, Rgb, Option<Rgb>);

/// Choose the optimal Unicode 2x2 quadrant glyph `(char, fg, bg_opt)` minimizing perceptual error.
#[inline]
fn best_quadrant_cell(p: [Rgb; 4]) -> QuadCell {
    // Fast path: all 4 subpixels identical -> solid block with no background needed.
    if p[0] == p[1] && p[1] == p[2] && p[2] == p[3] {
        return ('█', p[0], None);
    }
    // Fast path: top pair uniform and bottom pair uniform -> exact half-block '▀' with 0 error.
    if p[0] == p[1] && p[2] == p[3] {
        return ('▀', p[0], Some(p[2]));
    }
    // Fast path: left pair uniform and right pair uniform -> exact vertical half-block '▌' with 0 error.
    if p[0] == p[2] && p[1] == p[3] {
        return ('▌', p[0], Some(p[1]));
    }

    // Evaluate all 7 non-trivial unique 2-color partitions (masks 1..=7; masks 8..=14 are fg/bg swaps).
    let mut best_mask: usize = 3;
    let mut best_fg = p[0];
    let mut best_bg = p[2];
    let mut best_err = u64::MAX;

    for mask in 1usize..=7usize {
        let (mut fr, mut fg, mut fb, mut fc) = (0u32, 0u32, 0u32, 0u32);
        let (mut br, mut bg, mut bb, mut bc) = (0u32, 0u32, 0u32, 0u32);
        for (bit, &col) in p.iter().enumerate() {
            if (mask & (1 << bit)) != 0 {
                fr += col.0 as u32;
                fg += col.1 as u32;
                fb += col.2 as u32;
                fc += 1;
            } else {
                br += col.0 as u32;
                bg += col.1 as u32;
                bb += col.2 as u32;
                bc += 1;
            }
        }
        let fg_avg = (
            ((fr + fc / 2) / fc) as u8,
            ((fg + fc / 2) / fc) as u8,
            ((fb + fc / 2) / fc) as u8,
        );
        let bg_avg = (
            ((br + bc / 2) / bc) as u8,
            ((bg + bc / 2) / bc) as u8,
            ((bb + bc / 2) / bc) as u8,
        );
        let mut err = 0u64;
        for (bit, &col) in p.iter().enumerate() {
            let target = if (mask & (1 << bit)) != 0 {
                fg_avg
            } else {
                bg_avg
            };
            err += perceptual_sq_err(col, target);
        }
        if err < best_err {
            best_err = err;
            best_mask = mask;
            best_fg = fg_avg;
            best_bg = bg_avg;
            if err == 0 {
                break;
            }
        }
    }

    if best_fg == best_bg {
        ('█', best_fg, None)
    } else {
        (QUAD_CHARS[best_mask], best_fg, Some(best_bg))
    }
}

/// Read at most `MAX_IMAGE_INPUT_BYTES` bytes from a regular file, refusing oversized or swapped files.
fn read_bounded_file(path: &str) -> Result<(Vec<u8>, u128), String> {
    let file_path = Path::new(path);
    let file = File::open(file_path).map_err(|e| format!("cannot open image file: {e}"))?;
    let meta = file
        .metadata()
        .map_err(|e| format!("cannot stat image file: {e}"))?;
    if !meta.is_file() {
        return Err("image path is not a regular file".to_string());
    }
    let reported_len = meta.len();
    if reported_len == 0 {
        return Err("image file is empty".to_string());
    }
    if reported_len as usize > MAX_IMAGE_INPUT_BYTES {
        return Err(format!(
            "image exceeds {} byte limit ({} bytes)",
            MAX_IMAGE_INPUT_BYTES, reported_len
        ));
    }
    let mtime_ns = meta
        .modified()
        .ok()
        .and_then(|t| t.duration_since(UNIX_EPOCH).ok())
        .map(|d| d.as_nanos())
        .unwrap_or(0);
    let key = hash_file_key(path, reported_len, mtime_ns);
    if cache_get_decoded(key).is_some() {
        // Still return the key; callers that only need decoded pixels can reuse cache without reading.
        let mut buf = Vec::with_capacity(reported_len as usize);
        file.take(MAX_IMAGE_INPUT_BYTES as u64 + 1)
            .read_to_end(&mut buf)
            .map_err(|e| format!("cannot read image file: {e}"))?;
        if buf.len() > MAX_IMAGE_INPUT_BYTES {
            return Err(format!(
                "image exceeds {} byte limit",
                MAX_IMAGE_INPUT_BYTES
            ));
        }
        return Ok((buf, key));
    }
    let mut buf = Vec::with_capacity(reported_len.min(MAX_IMAGE_INPUT_BYTES as u64) as usize);
    file.take(MAX_IMAGE_INPUT_BYTES as u64 + 1)
        .read_to_end(&mut buf)
        .map_err(|e| format!("cannot read image file: {e}"))?;
    if buf.is_empty() {
        return Err("image file is empty".to_string());
    }
    if buf.len() > MAX_IMAGE_INPUT_BYTES {
        return Err(format!(
            "image exceeds {} byte limit",
            MAX_IMAGE_INPUT_BYTES
        ));
    }
    Ok((buf, key))
}

/// Inspect file metadata and return `(key, size)` for fast cache lookup before reading disk.
fn stat_file_key(path: &str) -> Result<(u128, u64), String> {
    let file_path = Path::new(path);
    let meta = std::fs::metadata(file_path).map_err(|e| format!("cannot stat image file: {e}"))?;
    if !meta.is_file() {
        return Err("image path is not a regular file".to_string());
    }
    let size = meta.len();
    if size == 0 {
        return Err("image file is empty".to_string());
    }
    if size as usize > MAX_IMAGE_INPUT_BYTES {
        return Err(format!(
            "image exceeds {} byte limit ({} bytes)",
            MAX_IMAGE_INPUT_BYTES, size
        ));
    }
    let mtime_ns = meta
        .modified()
        .ok()
        .and_then(|t| t.duration_since(UNIX_EPOCH).ok())
        .map(|d| d.as_nanos())
        .unwrap_or(0);
    Ok((hash_file_key(path, size, mtime_ns), size))
}

/// Strictly check dimensions & total RGBA allocation BEFORE decoding, and cache the decoded `RgbaImage`.
fn decode_rgba_strict(data: &[u8], cache_key: u128) -> Result<Arc<RgbaImage>, String> {
    if let Some(cached) = cache_get_decoded(cache_key) {
        return Ok(cached);
    }
    if data.is_empty() {
        return Err("image payload is empty".to_string());
    }
    if data.len() > MAX_IMAGE_INPUT_BYTES {
        return Err(format!(
            "image exceeds {} byte limit ({} bytes)",
            MAX_IMAGE_INPUT_BYTES,
            data.len()
        ));
    }

    // Header-only probe first so decompression bombs (e.g. WebP/GIF) are rejected before allocation.
    let probe = ImageReader::new(Cursor::new(data))
        .with_guessed_format()
        .map_err(|e| format!("failed to read image header: {e}"))?;
    let (orig_w, orig_h) = probe
        .into_dimensions()
        .map_err(|e| format!("failed to inspect image dimensions: {e}"))?;
    if orig_w == 0 || orig_h == 0 {
        return Err("image has zero dimension".to_string());
    }
    if orig_w > MAX_DECODE_DIM || orig_h > MAX_DECODE_DIM {
        return Err(format!(
            "image dimensions {}x{} exceed {} px limit",
            orig_w, orig_h, MAX_DECODE_DIM
        ));
    }
    let rgba_bytes = (orig_w as u64)
        .saturating_mul(orig_h as u64)
        .saturating_mul(4);
    if rgba_bytes > MAX_DECODE_ALLOC {
        return Err(format!(
            "decoded image buffer ({} bytes) exceeds {} byte limit",
            rgba_bytes, MAX_DECODE_ALLOC
        ));
    }

    let mut reader = ImageReader::new(Cursor::new(data))
        .with_guessed_format()
        .map_err(|e| format!("failed to read image header: {e}"))?;
    let mut limits = Limits::default();
    limits.max_image_width = Some(MAX_DECODE_DIM);
    limits.max_image_height = Some(MAX_DECODE_DIM);
    limits.max_alloc = Some(MAX_DECODE_ALLOC);
    reader.limits(limits);

    let decoded = reader
        .decode()
        .map_err(|e| format!("failed to decode image: {e}"))?
        .to_rgba8();
    let arc = Arc::new(decoded);
    cache_put_decoded(cache_key, Arc::clone(&arc));
    Ok(arc)
}

/// Compute aspect-preserving `(cell_cols, cell_rows)` for a `(orig_w, orig_h)` image
/// assuming standard 1:2 terminal character cell geometry.
fn fit_cell_grid(orig_w: u32, orig_h: u32, max_cols: u32, max_rows: u32) -> (u32, u32) {
    let cols = max_cols.clamp(1, MAX_RENDER_COLS);
    let rows = max_rows.clamp(1, MAX_RENDER_ROWS);
    let max_px_w = cols as f64;
    let max_px_h = (rows * 2) as f64;
    let scale = (max_px_w / orig_w as f64)
        .min(max_px_h / orig_h as f64)
        .min(1.0);
    let cell_cols = ((orig_w as f64 * scale).round() as u32).clamp(1, cols);
    let px_h = ((orig_h as f64 * scale).round() as u32).clamp(1, rows * 2);
    let cell_rows = px_h.div_ceil(2).clamp(1, rows);
    (cell_cols, cell_rows)
}

/// Render a decoded `RgbaImage` using Chafa-style 2x2 Unicode quadrants with perceptual 2-color fitting.
fn render_rgba_quadrants(
    rgba: &RgbaImage,
    max_cols: u32,
    max_rows: u32,
    bg_hex: Option<&str>,
) -> (u32, u32, Vec<HalfBlockRow>) {
    let orig_w = rgba.width();
    let orig_h = rgba.height();
    let (cell_cols, cell_rows) = fit_cell_grid(orig_w, orig_h, max_cols, max_rows);

    let target_w = cell_cols * 2;
    let target_h = cell_rows * 2;

    // Two-stage downscale for very large images (>6x) keeps resizing sub-10ms while ending with crisp Lanczos3.
    let sampled: RgbaImage = if orig_w == target_w && orig_h == target_h {
        rgba.clone()
    } else if orig_w <= cell_cols && orig_h <= cell_rows * 2 {
        // Exact pixel-art / small synthetic images: keep crisp nearest sampling so solid bands never bleed.
        image::imageops::resize(rgba, target_w, target_h, FilterType::Nearest)
    } else {
        let ratio = (orig_w as f64 / target_w as f64).max(orig_h as f64 / target_h as f64);
        let base = if ratio > 6.0 {
            let mid_w = (target_w * 2).min(orig_w);
            let mid_h = (target_h * 2).min(orig_h);
            let pre = image::imageops::resize(rgba, mid_w, mid_h, FilterType::Triangle);
            image::imageops::resize(&pre, target_w, target_h, FilterType::Lanczos3)
        } else {
            image::imageops::resize(rgba, target_w, target_h, FilterType::Lanczos3)
        };
        // Mild unsharp mask enhances text/UI contrast when downscaling screenshots.
        if ratio > 1.5 && target_w >= 24 && target_h >= 12 {
            image::imageops::unsharpen(&base, 0.45, 4)
        } else {
            base
        }
    };

    let bg = parse_bg_rgb(bg_hex);
    let mut rendered: Vec<HalfBlockRow> = Vec::with_capacity(cell_rows as usize);

    for cell_y in 0..cell_rows {
        let y0 = cell_y * 2;
        let y1 = (y0 + 1).min(target_h - 1);
        let mut spans: HalfBlockRow = Vec::new();
        let mut run_text = String::new();
        let mut run_fg: Option<(u8, u8, u8)> = None;
        let mut run_bg: Option<Option<(u8, u8, u8)>> = None;

        for cell_x in 0..cell_cols {
            let x0 = cell_x * 2;
            let x1 = (x0 + 1).min(target_w - 1);
            let p = [
                composite_rgba(sampled.get_pixel(x0, y0).0, bg),
                composite_rgba(sampled.get_pixel(x1, y0).0, bg),
                composite_rgba(sampled.get_pixel(x0, y1).0, bg),
                composite_rgba(sampled.get_pixel(x1, y1).0, bg),
            ];
            let (ch, fg_rgb, bg_rgb) = best_quadrant_cell(p);

            if run_fg == Some(fg_rgb) && run_bg == Some(bg_rgb) {
                run_text.push(ch);
            } else {
                if let (Some(prev_fg), Some(prev_bg)) = (run_fg, run_bg) {
                    spans.push((run_text, rgb_hex(prev_fg), prev_bg.map(rgb_hex)));
                    run_text = String::new();
                }
                run_text.push(ch);
                run_fg = Some(fg_rgb);
                run_bg = Some(bg_rgb);
            }
        }
        if let (Some(prev_fg), Some(prev_bg)) = (run_fg, run_bg) {
            spans.push((run_text, rgb_hex(prev_fg), prev_bg.map(rgb_hex)));
        }
        rendered.push(spans);
    }

    (orig_w, orig_h, rendered)
}

/// Prepare a crisp Retina-scaled PNG for native Kitty / iTerm2 terminal graphics protocols.
pub fn encode_native_terminal_png(
    data: Option<&[u8]>,
    rgba: &RgbaImage,
    max_cols: u32,
    max_rows: u32,
) -> Result<(u32, u32, u32, u32, Vec<u8>), String> {
    let orig_w = rgba.width();
    let orig_h = rgba.height();
    let (cell_cols, cell_rows) = fit_cell_grid(orig_w, orig_h, max_cols, max_rows);

    let px_cap_w = (cell_cols * 20).min(MAX_NATIVE_PX_W);
    let px_cap_h = (cell_rows * 40).min(MAX_NATIVE_PX_H);

    // Zero-cost passthrough when source bytes are already a compact PNG within the Retina cap.
    if let Some(raw) = data {
        if raw.len() <= PASSTHROUGH_PNG_MAX_BYTES
            && raw.starts_with(b"\x89PNG\r\n\x1a\n")
            && orig_w <= px_cap_w
            && orig_h <= px_cap_h
        {
            return Ok((orig_w, orig_h, cell_cols, cell_rows, raw.to_vec()));
        }
    }

    let scale = (px_cap_w as f64 / orig_w as f64)
        .min(px_cap_h as f64 / orig_h as f64)
        .min(1.0);
    let dst_w = ((orig_w as f64 * scale).round() as u32).clamp(1, px_cap_w);
    let dst_h = ((orig_h as f64 * scale).round() as u32).clamp(1, px_cap_h);

    let out_img: std::borrow::Cow<'_, RgbaImage> = if dst_w == orig_w && dst_h == orig_h {
        std::borrow::Cow::Borrowed(rgba)
    } else {
        std::borrow::Cow::Owned(image::imageops::resize(
            rgba,
            dst_w,
            dst_h,
            FilterType::Lanczos3,
        ))
    };

    let mut png_bytes = Vec::new();
    let encoder = PngEncoder::new_with_quality(
        &mut png_bytes,
        CompressionType::Fast,
        PngFilterType::Adaptive,
    );
    encoder
        .write_image(
            out_img.as_raw(),
            out_img.width(),
            out_img.height(),
            ColorType::Rgba8.into(),
        )
        .map_err(|e| format!("failed to encode PNG for terminal graphics: {e}"))?;
    Ok((orig_w, orig_h, cell_cols, cell_rows, png_bytes))
}

/// Core pure-Rust decoder and 2x2 quadrant encoder (usable directly in `cargo test` without Python).
pub fn decode_and_render_halfblocks(
    data: &[u8],
    max_cols: u32,
    max_rows: u32,
    bg_hex: Option<&str>,
) -> Result<(u32, u32, Vec<HalfBlockRow>), String> {
    let key = hash_bytes_128(data);
    let rgba = decode_rgba_strict(data, key)?;
    Ok(render_rgba_quadrants(&rgba, max_cols, max_rows, bg_hex))
}

/// Decode raw PNG/JPEG/GIF/WebP bytes and render them as adaptive truecolor 2x2 quadrant rows.
#[pyfunction]
#[pyo3(signature = (data, max_cols, max_rows, bg_hex=None))]
pub fn render_image_halfblocks(
    data: &[u8],
    max_cols: u32,
    max_rows: u32,
    bg_hex: Option<&str>,
) -> PyResult<(u32, u32, Vec<HalfBlockRow>)> {
    decode_and_render_halfblocks(data, max_cols, max_rows, bg_hex).map_err(PyValueError::new_err)
}

/// Read an image file from disk (bounded read + Rust decoded cache) and render 2x2 quadrant rows.
#[pyfunction]
#[pyo3(signature = (path, max_cols, max_rows, bg_hex=None))]
pub fn render_image_file_halfblocks(
    path: &str,
    max_cols: u32,
    max_rows: u32,
    bg_hex: Option<&str>,
) -> PyResult<(u32, u32, Vec<HalfBlockRow>)> {
    let (key, _size) = stat_file_key(path).map_err(PyValueError::new_err)?;
    if let Some(cached) = cache_get_decoded(key) {
        return Ok(render_rgba_quadrants(&cached, max_cols, max_rows, bg_hex));
    }
    let (data, read_key) = read_bounded_file(path).map_err(PyValueError::new_err)?;
    let rgba = decode_rgba_strict(&data, read_key).map_err(PyValueError::new_err)?;
    Ok(render_rgba_quadrants(&rgba, max_cols, max_rows, bg_hex))
}

/// Prepare Retina PNG bytes from raw image bytes for native Kitty / iTerm2 display.
#[pyfunction]
#[pyo3(signature = (data, max_cols, max_rows))]
pub fn prepare_terminal_image_png<'py>(
    py: Python<'py>,
    data: &[u8],
    max_cols: u32,
    max_rows: u32,
) -> PyResult<(u32, u32, u32, u32, Bound<'py, PyBytes>)> {
    let key = hash_bytes_128(data);
    let rgba = decode_rgba_strict(data, key).map_err(PyValueError::new_err)?;
    let (ow, oh, cols, rows, png) =
        encode_native_terminal_png(Some(data), &rgba, max_cols, max_rows)
            .map_err(PyValueError::new_err)?;
    Ok((ow, oh, cols, rows, PyBytes::new(py, &png)))
}

/// Prepare Retina PNG bytes from an image file on disk for native Kitty / iTerm2 display.
#[pyfunction]
#[pyo3(signature = (path, max_cols, max_rows))]
pub fn prepare_terminal_image_file_png<'py>(
    py: Python<'py>,
    path: &str,
    max_cols: u32,
    max_rows: u32,
) -> PyResult<(u32, u32, u32, u32, Bound<'py, PyBytes>)> {
    let (key, _size) = stat_file_key(path).map_err(PyValueError::new_err)?;
    if let Some(cached) = cache_get_decoded(key) {
        let (ow, oh, cols, rows, png) =
            encode_native_terminal_png(None, &cached, max_cols, max_rows)
                .map_err(PyValueError::new_err)?;
        return Ok((ow, oh, cols, rows, PyBytes::new(py, &png)));
    }
    let (data, read_key) = read_bounded_file(path).map_err(PyValueError::new_err)?;
    let rgba = decode_rgba_strict(&data, read_key).map_err(PyValueError::new_err)?;
    let (ow, oh, cols, rows, png) =
        encode_native_terminal_png(Some(&data), &rgba, max_cols, max_rows)
            .map_err(PyValueError::new_err)?;
    Ok((ow, oh, cols, rows, PyBytes::new(py, &png)))
}

#[cfg(test)]
mod tests {
    use super::*;
    use image::{ImageFormat, Rgba};

    fn make_png(w: u32, h: u32, pixel_fn: impl Fn(u32, u32) -> [u8; 4]) -> Vec<u8> {
        let mut img = RgbaImage::new(w, h);
        for y in 0..h {
            for x in 0..w {
                img.put_pixel(x, y, Rgba(pixel_fn(x, y)));
            }
        }
        let mut out = Cursor::new(Vec::new());
        img.write_to(&mut out, ImageFormat::Png).unwrap();
        out.into_inner()
    }

    #[test]
    fn renders_two_band_png_as_halfblock_rle_spans() {
        let png = make_png(4, 2, |_x, y| {
            if y == 0 {
                [255, 0, 0, 255]
            } else {
                [0, 0, 255, 255]
            }
        });
        let (ow, oh, rows) = decode_and_render_halfblocks(&png, 40, 20, Some("#000000")).unwrap();
        assert_eq!((ow, oh), (4, 2));
        assert_eq!(rows.len(), 1);
        assert_eq!(rows[0].len(), 1);
        assert_eq!(rows[0][0].0, "▀▀▀▀");
        assert_eq!(rows[0][0].1, "#ff0000");
        assert_eq!(rows[0][0].2.as_deref(), Some("#0000ff"));
    }

    #[test]
    fn renders_vertical_edge_with_2x2_quadrant_left_half_block() {
        // 80x40 image: left half white, right half black -> vertical boundary picks crisp '▌' or solid blocks.
        let png = make_png(80, 40, |x, _y| {
            if x < 41 {
                [255, 255, 255, 255]
            } else {
                [0, 0, 0, 255]
            }
        });
        let (_, _, rows) = decode_and_render_halfblocks(&png, 40, 20, Some("#000000")).unwrap();
        let all_chars: String = rows
            .iter()
            .flat_map(|r| r.iter().map(|s| s.0.as_str()))
            .collect();
        // Sub-cell horizontal precision emits vertical half-block '▌' along the odd pixel boundary!
        assert!(
            all_chars.contains('▌'),
            "expected vertical quadrant glyph in {all_chars:?}"
        );
    }

    #[test]
    fn downscales_large_image_to_fit_terminal_bounds_preserving_aspect() {
        let png = make_png(200, 100, |_x, _y| [16, 128, 64, 255]);
        let (ow, oh, rows) = decode_and_render_halfblocks(&png, 40, 15, Some("#101010")).unwrap();
        assert_eq!((ow, oh), (200, 100));
        assert_eq!(rows.len(), 10);
        assert_eq!(rows[0].len(), 1);
        assert_eq!(rows[0][0].0.chars().count(), 40);
        assert_eq!(rows[0][0].0.chars().next(), Some('█'));
        assert_eq!(rows[0][0].2, None);
    }

    #[test]
    fn composites_transparent_pixels_over_theme_background() {
        let png = make_png(2, 2, |_x, _y| [255, 0, 0, 0]);
        let (_, _, rows) = decode_and_render_halfblocks(&png, 20, 10, Some("#123456")).unwrap();
        assert_eq!(rows.len(), 1);
        assert_eq!(rows[0][0].1, "#123456");
    }

    #[test]
    fn parse_bg_rgb_never_panics_on_non_ascii_six_byte_strings() {
        // Two 3-byte CJK chars = 6 UTF-8 bytes; must fall back cleanly instead of slicing mid-char.
        assert_eq!(parse_bg_rgb(Some("中文")), (0x23, 0x2a, 0x2e));
        assert_eq!(parse_bg_rgb(Some("#中文")), (0x23, 0x2a, 0x2e));
        assert_eq!(parse_bg_rgb(Some("#12ab34")), (0x12, 0xab, 0x34));
    }

    #[test]
    fn encodes_native_terminal_png_within_retina_bounds() {
        let png = make_png(240, 120, |x, y| {
            [(x % 256) as u8, (y % 256) as u8, 120, 255]
        });
        let key = hash_bytes_128(&png);
        let rgba = decode_rgba_strict(&png, key).unwrap();
        let (ow, oh, cols, rows, out_png) =
            encode_native_terminal_png(Some(&png), &rgba, 40, 15).unwrap();
        assert_eq!((ow, oh), (240, 120));
        assert_eq!((cols, rows), (40, 10));
        assert!(out_png.starts_with(b"\x89PNG\r\n\x1a\n"));
    }

    #[test]
    fn rejects_empty_and_oversized_payloads() {
        assert!(decode_and_render_halfblocks(&[], 20, 10, None).is_err());
        let huge = vec![0u8; MAX_IMAGE_INPUT_BYTES + 1];
        assert!(decode_and_render_halfblocks(&huge, 20, 10, None).is_err());
    }
}
