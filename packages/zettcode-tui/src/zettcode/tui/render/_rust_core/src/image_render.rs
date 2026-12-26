//! Pure-Rust terminal image decoder, Chafa-style 4x6 (24-subpixel) Sextant + Diagonal +
//! Quadrant renderer, and Retina PNG preparer for native terminal graphics protocols
//! (Kitty / iTerm2).
//!
//! Features:
//! - Strict byte (10 MiB), dimension (8192 px), and total pixel-buffer (64 MiB) guards
//!   checked *before* full decoding, plus race-safe bounded file reading.
//! - Byte-capped decoded-image LRU cache in Rust so terminal resizes and sidebar drags never
//!   re-read or re-decode source files.
//! - Chafa-style 4x6 (24-subpixel/cell) optimal perceptual 2-color quantizer over:
//!   - Unicode 13.0 2x3 Sextants (`U+1FB00..U+1FB3B`) — 60 patterns + half/full blocks,
//!   - Unicode 13.0 Smooth Block Diagonals (`U+1FB3C..U+1FB51`) — 22 diagonal wedges
//!     (covering all 44 orientations via fg/bg symmetry),
//!   - Universal 2x2 Quadrants (`▘▝▀▖▌▞▛`) & Eighth-bars (`▁▃▅▇▎▊`),
//!     with exact O(1)-per-mask perceptual variance minimization, Lanczos3 resampling, and
//!     mild unsharp masking.
//! - Fast Retina PNG preparation (`prepare_terminal_image_png`) for zero-blur native
//!   pixel rendering via Kitty Graphics Protocol and iTerm2 OSC 1337.

use image::codecs::jpeg::JpegEncoder;
use image::codecs::png::{CompressionType, FilterType as PngFilterType, PngEncoder};
use image::imageops::FilterType;
use image::{ColorType, DynamicImage, ImageEncoder, ImageReader, Limits, RgbaImage};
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
const MAX_NATIVE_PX_W: u32 = 1280;
const MAX_NATIVE_PX_H: u32 = 960;
/// Pass through already-encoded small PNGs up to 400 KiB without re-encoding.
const PASSTHROUGH_PNG_MAX_BYTES: usize = 400_000;
/// JPEG quality used for opaque iTerm2 OSC 1337 images (visually crisp, ~20-40x smaller than PNG).
const ITERM_JPEG_QUALITY: u8 = 88;
/// Number of decoded RGBA images kept in the Rust LRU cache across resizes.
const DECODED_CACHE_LIMIT: usize = 16;
/// Maximum total decoded RGBA bytes kept in the Rust LRU cache (64 MiB).
const DECODED_CACHE_MAX_BYTES: usize = 64 * 1024 * 1024;

/// One rendered terminal row: sequence of RLE spans `(text, fg_hex, bg_hex_or_none)`.
pub type HalfBlockRow = Vec<(String, String, Option<String>)>;

/// Encoded native terminal image payload: `(orig_w, orig_h, cols, rows, dst_w, dst_h, bytes)`.
pub type NativePayload = (u32, u32, u32, u32, u32, u32, Vec<u8>);
type PyNativePayload<'py> = (u32, u32, u32, u32, u32, u32, Bound<'py, PyBytes>);

type Rgb = (u8, u8, u8);
type CellGlyph = (char, Rgb, Option<Rgb>);

/// Universal 2x2 Quadrant glyphs (masks 1..=7; bit 0=TL, 1=TR, 2=BL, 3=BR).
const QUAD_SHAPES: [(char, u8, u8); 7] = [
    ('▘', 0b0001, 6),
    ('▝', 0b0010, 6),
    ('▀', 0b0011, 12),
    ('▖', 0b0100, 6),
    ('▌', 0b0101, 12),
    ('▞', 0b0110, 12),
    ('▛', 0b0111, 18),
];

/// Unicode 13.0 Smooth Block Diagonals (`U+1FB3C..U+1FB51`) on a 4x6 (24-bit, row-major) grid.
/// Foreground/background symmetry automatically covers `U+1FB52..U+1FB67`.
const DIAGONAL_SHAPES: [(char, u32, u8); 22] = [
    ('\u{1FB3C}', 0x100000, 1),  // LL: lower-mid-left -> lower-centre
    ('\u{1FB3D}', 0x710000, 4),  // LL: lower-mid-left -> lower-right
    ('\u{1FB3E}', 0x311000, 4),  // LL: upper-mid-left -> lower-centre
    ('\u{1FB3F}', 0x731000, 6),  // LL: upper-mid-left -> lower-right
    ('\u{1FB40}', 0x311100, 5),  // LL: upper-left -> lower-centre
    ('\u{1FB41}', 0xFFFFEC, 21), // LR: upper-mid-left -> upper-centre
    ('\u{1FB42}', 0xFFFFE8, 20), // LR: upper-mid-left -> upper-right
    ('\u{1FB43}', 0xFFFEEC, 20), // LR: lower-mid-left -> upper-centre
    ('\u{1FB44}', 0xFFEC80, 14), // LR: lower-mid-left -> upper-right
    ('\u{1FB45}', 0xFEEECC, 17), // LR: lower-left -> upper-centre
    ('\u{1FB46}', 0xFFE800, 12), // LR: lower-mid-left -> upper-mid-right
    ('\u{1FB47}', 0x800000, 1),  // LR: lower-centre -> lower-mid-right
    ('\u{1FB48}', 0xE80000, 4),  // LR: lower-left -> lower-mid-right
    ('\u{1FB49}', 0xC88000, 4),  // LR: lower-centre -> upper-mid-right
    ('\u{1FB4A}', 0xEC8000, 6),  // LR: lower-left -> upper-mid-right
    ('\u{1FB4B}', 0xC88800, 5),  // LR: lower-centre -> upper-right
    ('\u{1FB4C}', 0xFFFF73, 21), // LL: upper-centre -> upper-mid-right
    ('\u{1FB4D}', 0xFFFF71, 20), // LL: upper-left -> upper-mid-right
    ('\u{1FB4E}', 0xFFF773, 20), // LL: upper-centre -> lower-mid-right
    ('\u{1FB4F}', 0xFF7310, 14), // LL: upper-left -> lower-mid-right
    ('\u{1FB50}', 0xF77733, 17), // LL: upper-centre -> lower-right
    ('\u{1FB51}', 0xFF7100, 12), // LL: upper-mid-left -> lower-mid-right
];

/// Map a 6-bit row-major sextant mask (`bit 0=TL, 1=TR, 2=ML, 3=MR, 4=BL, 5=BR`) to its Unicode char.
#[inline]
const fn sextant_char(mask: u8) -> char {
    match mask {
        0 => ' ',
        21 => '▌',
        42 => '▐',
        63 => '█',
        m => {
            let mut cp = 0x1FB00u32 + (m as u32) - 1;
            if m > 21 {
                cp -= 1;
            }
            if m > 42 {
                cp -= 1;
            }
            match char::from_u32(cp) {
                Some(c) => c,
                None => '█',
            }
        }
    }
}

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
fn parse_bg_rgb(bg_hex: Option<&str>) -> Rgb {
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
fn composite_rgba(px: [u8; 4], bg: Rgb) -> Rgb {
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
fn rgb_hex(rgb: Rgb) -> String {
    format!("#{:02x}{:02x}{:02x}", rgb.0, rgb.1, rgb.2)
}

/// Perceptual weighted variance-reduction score for a 2-color partition `(fg_sum, fg_cnt)`
/// vs `(tot - fg_sum, 24 - fg_cnt)`. Maximizing this is algebraically identical to
/// minimizing `sum(2*dr^2 + 4*dg^2 + 3*db^2)` across all 24 subpixels.
#[inline]
fn partition_score(fr: u32, fg: u32, fb: u32, fc: u32, tr: u32, tg: u32, tb: u32) -> f64 {
    let br = tr - fr;
    let bg = tg - fg;
    let bb = tb - fb;
    let bc = 24 - fc;
    let f_dot = (2 * (fr as u64) * (fr as u64)
        + 4 * (fg as u64) * (fg as u64)
        + 3 * (fb as u64) * (fb as u64)) as f64;
    let b_dot = (2 * (br as u64) * (br as u64)
        + 4 * (bg as u64) * (bg as u64)
        + 3 * (bb as u64) * (bb as u64)) as f64;
    f_dot / (fc as f64) + b_dot / (bc as f64)
}

#[inline]
fn avg_rgb(r: u32, g: u32, b: u32, cnt: u32) -> Rgb {
    (
        ((r + cnt / 2) / cnt) as u8,
        ((g + cnt / 2) / cnt) as u8,
        ((b + cnt / 2) / cnt) as u8,
    )
}

/// Choose the optimal Chafa-style glyph `(char, fg, bg_opt)` for a 4x6 (24-subpixel) cell.
#[inline]
fn best_chafa_cell(p: &[Rgb; 24], use_sextants: bool) -> CellGlyph {
    // Fast path 1: all 24 subpixels identical -> solid block with no background needed.
    let first = p[0];
    if p.iter().all(|&c| c == first) {
        return ('█', first, None);
    }

    // Fast path 2: exact top/bottom 2-band -> '▀' with 0 error.
    let bot0 = p[12];
    if p[..12].iter().all(|&c| c == first) && p[12..].iter().all(|&c| c == bot0) {
        return ('▀', first, Some(bot0));
    }

    // Fast path 3: exact left/right 2-band -> '▌' with 0 error.
    let right0 = p[2];
    let mut exact_lr = true;
    for y in 0..6 {
        let base = y * 4;
        if p[base] != first
            || p[base + 1] != first
            || p[base + 2] != right0
            || p[base + 3] != right0
        {
            exact_lr = false;
            break;
        }
    }
    if exact_lr {
        return ('▌', first, Some(right0));
    }

    // Precompute row sums (6), col sums (4), quadrant sums (4), sextant sums (6), and total sum.
    let mut row_s = [(0u32, 0u32, 0u32); 6];
    let mut col_s = [(0u32, 0u32, 0u32); 4];
    let mut quad_s = [(0u32, 0u32, 0u32); 4];
    let mut sext_s = [(0u32, 0u32, 0u32); 6];
    let (mut tr, mut tg, mut tb) = (0u32, 0u32, 0u32);

    for y in 0..6 {
        let qy = y / 3;
        let sy = y / 2;
        for x in 0..4 {
            let c = p[y * 4 + x];
            let (r, g, b) = (c.0 as u32, c.1 as u32, c.2 as u32);
            tr += r;
            tg += g;
            tb += b;
            row_s[y].0 += r;
            row_s[y].1 += g;
            row_s[y].2 += b;
            col_s[x].0 += r;
            col_s[x].1 += g;
            col_s[x].2 += b;
            let qi = qy * 2 + (x / 2);
            quad_s[qi].0 += r;
            quad_s[qi].1 += g;
            quad_s[qi].2 += b;
            let si = sy * 2 + (x / 2);
            sext_s[si].0 += r;
            sext_s[si].1 += g;
            sext_s[si].2 += b;
        }
    }

    let mut best_char = '▀';
    let mut best_score = -1.0f64;
    let mut best_fg_sum = (0u32, 0u32, 0u32);
    let mut best_fc = 12u32;

    macro_rules! consider {
        ($ch:expr, $fr:expr, $fg:expr, $fb:expr, $fc:expr) => {{
            let score = partition_score($fr, $fg, $fb, $fc, tr, tg, tb);
            if score > best_score {
                best_score = score;
                best_char = $ch;
                best_fg_sum = ($fr, $fg, $fb);
                best_fc = $fc;
            }
        }};
    }

    // 1. Universal 2x2 Quadrants (7 unique masks).
    for &(ch, qmask, fc) in &QUAD_SHAPES {
        let (mut fr, mut fg, mut fb) = (0u32, 0u32, 0u32);
        for (bit, &qs) in quad_s.iter().enumerate() {
            if (qmask & (1 << bit)) != 0 {
                fr += qs.0;
                fg += qs.1;
                fb += qs.2;
            }
        }
        consider!(ch, fr, fg, fb, fc as u32);
    }

    // 2. Universal horizontal & vertical eighth-bars aligned to 4x6 grid.
    // Bottom 1/6 ('▁'), 2/6 ('▃'), 4/6 ('▅'), 5/6 ('▇')
    {
        let (r5, g5, b5) = row_s[5];
        consider!('▁', r5, g5, b5, 4);
        let (r45, g45, b45) = (r5 + row_s[4].0, g5 + row_s[4].1, b5 + row_s[4].2);
        consider!('▃', r45, g45, b45, 8);
        let (r25, g25, b25) = (
            r45 + row_s[3].0 + row_s[2].0,
            g45 + row_s[3].1 + row_s[2].1,
            b45 + row_s[3].2 + row_s[2].2,
        );
        consider!('▅', r25, g25, b25, 16);
        let (r15, g15, b15) = (r25 + row_s[1].0, g25 + row_s[1].1, b25 + row_s[1].2);
        consider!('▇', r15, g15, b15, 20);
        // Left 1/4 ('▎') and Left 3/4 ('▊')
        let (c0r, c0g, c0b) = col_s[0];
        consider!('▎', c0r, c0g, c0b, 6);
        let (c02r, c02g, c02b) = (
            c0r + col_s[1].0 + col_s[2].0,
            c0g + col_s[1].1 + col_s[2].1,
            c0b + col_s[1].2 + col_s[2].2,
        );
        consider!('▊', c02r, c02g, c02b, 18);
    }

    // 3. Unicode 13.0 2x3 Sextants (masks 1..=31; fg/bg swap covers 32..=62; skip 21='▌' already tested).
    if use_sextants {
        for mask in 1u8..=31u8 {
            if mask == 21 {
                continue;
            }
            let (mut fr, mut fg, mut fb) = (0u32, 0u32, 0u32);
            let mut m = mask;
            while m != 0 {
                let bit = m.trailing_zeros() as usize;
                fr += sext_s[bit].0;
                fg += sext_s[bit].1;
                fb += sext_s[bit].2;
                m &= m - 1;
            }
            let fc = mask.count_ones() * 4;
            consider!(sextant_char(mask), fr, fg, fb, fc);
        }

        // 4. Unicode 13.0 Smooth Block Diagonals (22 wedges covering all 44 diagonal edges).
        for &(ch, dmask, fc) in &DIAGONAL_SHAPES {
            let (mut fr, mut fg, mut fb) = (0u32, 0u32, 0u32);
            let mut m = dmask;
            while m != 0 {
                let idx = m.trailing_zeros() as usize;
                let c = p[idx];
                fr += c.0 as u32;
                fg += c.1 as u32;
                fb += c.2 as u32;
                m &= m - 1;
            }
            consider!(ch, fr, fg, fb, fc as u32);
        }
    }

    let fg_avg = avg_rgb(best_fg_sum.0, best_fg_sum.1, best_fg_sum.2, best_fc);
    let bg_avg = avg_rgb(
        tr - best_fg_sum.0,
        tg - best_fg_sum.1,
        tb - best_fg_sum.2,
        24 - best_fc,
    );
    if fg_avg == bg_avg {
        ('█', fg_avg, None)
    } else {
        (best_char, fg_avg, Some(bg_avg))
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

/// Render a decoded `RgbaImage` using Chafa-style 4x6 (24-subpixel) Sextant + Diagonal + Quadrant fitting.
fn render_rgba_chafa(
    rgba: &RgbaImage,
    max_cols: u32,
    max_rows: u32,
    bg_hex: Option<&str>,
    use_sextants: bool,
) -> (u32, u32, Vec<HalfBlockRow>) {
    let orig_w = rgba.width();
    let orig_h = rgba.height();
    let (cell_cols, cell_rows) = fit_cell_grid(orig_w, orig_h, max_cols, max_rows);

    let target_w = cell_cols * 4;
    let target_h = cell_rows * 6;

    // Two-stage downscale for very large images (>6x) keeps resizing sub-10ms while ending with crisp Lanczos3.
    let sampled: RgbaImage = if orig_w == target_w && orig_h == target_h {
        rgba.clone()
    } else if orig_w <= cell_cols && orig_h <= cell_rows * 2 {
        // Small pixel-art / synthetic test images: keep crisp nearest sampling so solid bands never bleed.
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
        // Mild unsharp mask enhances facial features and UI edges when downscaling photos/screenshots.
        if ratio > 1.4 && target_w >= 48 && target_h >= 36 {
            image::imageops::unsharpen(&base, 0.5, 3)
        } else {
            base
        }
    };

    let bg = parse_bg_rgb(bg_hex);
    let mut rendered: Vec<HalfBlockRow> = Vec::with_capacity(cell_rows as usize);

    for cell_y in 0..cell_rows {
        let y_base = cell_y * 6;
        let mut spans: HalfBlockRow = Vec::new();
        let mut run_text = String::new();
        let mut run_fg: Option<Rgb> = None;
        let mut run_bg: Option<Option<Rgb>> = None;

        for cell_x in 0..cell_cols {
            let x_base = cell_x * 4;
            let mut p = [(0u8, 0u8, 0u8); 24];
            for dy in 0..6 {
                let py = y_base + dy;
                let row_off = (dy * 4) as usize;
                for dx in 0..4 {
                    p[row_off + dx as usize] =
                        composite_rgba(sampled.get_pixel(x_base + dx, py).0, bg);
                }
            }
            let (ch, fg_rgb, bg_rgb) = best_chafa_cell(&p, use_sextants);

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

/// Return whether `rgba` contains any non-opaque pixel (`alpha < 255`).
fn has_transparency(rgba: &RgbaImage) -> bool {
    rgba.as_raw().chunks_exact(4).any(|px| px[3] < 255)
}

/// Encode `img` compactly as JPEG (when `prefer_jpeg` and opaque) or PNG.
fn encode_compact_payload(img: &RgbaImage, prefer_jpeg: bool) -> Result<Vec<u8>, String> {
    let opaque = !has_transparency(img);
    if prefer_jpeg && opaque {
        let rgb = DynamicImage::ImageRgba8(img.clone()).to_rgb8();
        let mut out = Vec::new();
        let mut enc = JpegEncoder::new_with_quality(&mut out, ITERM_JPEG_QUALITY);
        enc.encode(
            rgb.as_raw(),
            rgb.width(),
            rgb.height(),
            ColorType::Rgb8.into(),
        )
        .map_err(|e| format!("failed to encode JPEG for terminal graphics: {e}"))?;
        return Ok(out);
    }

    let mut png_bytes = Vec::new();
    let encoder = PngEncoder::new_with_quality(
        &mut png_bytes,
        CompressionType::Default,
        PngFilterType::Adaptive,
    );
    if opaque {
        let rgb = DynamicImage::ImageRgba8(img.clone()).to_rgb8();
        encoder
            .write_image(
                rgb.as_raw(),
                rgb.width(),
                rgb.height(),
                ColorType::Rgb8.into(),
            )
            .map_err(|e| format!("failed to encode RGB PNG for terminal graphics: {e}"))?;
    } else {
        encoder
            .write_image(
                img.as_raw(),
                img.width(),
                img.height(),
                ColorType::Rgba8.into(),
            )
            .map_err(|e| format!("failed to encode RGBA PNG for terminal graphics: {e}"))?;
    }
    Ok(png_bytes)
}

/// Prepare a crisp Retina-scaled payload for native Kitty (PNG) or iTerm2 (compact JPEG/PNG).
/// Returns `(orig_w, orig_h, cell_cols, cell_rows, dst_w, dst_h, payload_bytes)`.
pub fn encode_native_terminal_png(
    data: Option<&[u8]>,
    rgba: &RgbaImage,
    max_cols: u32,
    max_rows: u32,
    prefer_jpeg: bool,
) -> Result<NativePayload, String> {
    let orig_w = rgba.width();
    let orig_h = rgba.height();
    let (cell_cols, cell_rows) = fit_cell_grid(orig_w, orig_h, max_cols, max_rows);

    let px_cap_w = (cell_cols * 16).min(MAX_NATIVE_PX_W);
    let px_cap_h = (cell_rows * 32).min(MAX_NATIVE_PX_H);

    // Zero-cost passthrough when source bytes are already a compact PNG within the Retina cap
    // and the caller wants PNG (Kitty) or source is tiny.
    if let Some(raw) = data {
        let is_png = raw.starts_with(b"\x89PNG\r\n\x1a\n");
        let is_jpeg = raw.len() >= 3 && raw[0] == 0xFF && raw[1] == 0xD8 && raw[2] == 0xFF;
        if orig_w <= px_cap_w
            && orig_h <= px_cap_h
            && raw.len() <= PASSTHROUGH_PNG_MAX_BYTES
            && ((!prefer_jpeg && is_png)
                || (prefer_jpeg && (is_jpeg || raw.len() <= 32_768 && is_png)))
        {
            return Ok((
                orig_w,
                orig_h,
                cell_cols,
                cell_rows,
                orig_w,
                orig_h,
                raw.to_vec(),
            ));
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

    let payload = encode_compact_payload(&out_img, prefer_jpeg)?;
    Ok((orig_w, orig_h, cell_cols, cell_rows, dst_w, dst_h, payload))
}

/// Crop a native terminal image payload vertically to rows `[row_start, row_start + row_count)` of `total_rows`.
pub fn crop_native_terminal_rows(
    payload: &[u8],
    row_start: u32,
    row_count: u32,
    total_rows: u32,
    prefer_jpeg: bool,
) -> Result<Vec<u8>, String> {
    if total_rows == 0 || row_count == 0 || row_start >= total_rows {
        return Err("invalid row crop range".to_string());
    }
    let key = hash_bytes_128(payload);
    let rgba = decode_rgba_strict(payload, key)?;
    let w = rgba.width();
    let h = rgba.height();
    let end_row = (row_start.saturating_add(row_count)).min(total_rows);
    let y0 = ((h as u64 * row_start as u64) / total_rows as u64) as u32;
    let y1 = (((h as u64 * end_row as u64) / total_rows as u64) as u32)
        .max(y0.saturating_add(1))
        .min(h);
    let y0 = y0.min(h.saturating_sub(1));
    let crop_h = (y1.saturating_sub(y0)).max(1);
    let cropped = image::imageops::crop_imm(rgba.as_ref(), 0, y0, w, crop_h).to_image();
    encode_compact_payload(&cropped, prefer_jpeg)
}

/// Core pure-Rust decoder and Chafa symbol encoder (usable directly in `cargo test` without Python).
#[cfg(test)]
pub fn decode_and_render_halfblocks(
    data: &[u8],
    max_cols: u32,
    max_rows: u32,
    bg_hex: Option<&str>,
) -> Result<(u32, u32, Vec<HalfBlockRow>), String> {
    decode_and_render_chafa(data, max_cols, max_rows, bg_hex, true)
}

/// Core pure-Rust decoder with explicit `use_sextants` control.
pub fn decode_and_render_chafa(
    data: &[u8],
    max_cols: u32,
    max_rows: u32,
    bg_hex: Option<&str>,
    use_sextants: bool,
) -> Result<(u32, u32, Vec<HalfBlockRow>), String> {
    let key = hash_bytes_128(data);
    let rgba = decode_rgba_strict(data, key)?;
    Ok(render_rgba_chafa(
        &rgba,
        max_cols,
        max_rows,
        bg_hex,
        use_sextants,
    ))
}

/// Decode raw PNG/JPEG/GIF/WebP bytes and render them as adaptive truecolor Chafa symbol rows.
#[pyfunction]
#[pyo3(signature = (data, max_cols, max_rows, bg_hex=None, sextants=true))]
pub fn render_image_halfblocks(
    data: &[u8],
    max_cols: u32,
    max_rows: u32,
    bg_hex: Option<&str>,
    sextants: bool,
) -> PyResult<(u32, u32, Vec<HalfBlockRow>)> {
    decode_and_render_chafa(data, max_cols, max_rows, bg_hex, sextants)
        .map_err(PyValueError::new_err)
}

/// Read an image file from disk (bounded read + Rust decoded cache) and render Chafa symbol rows.
#[pyfunction]
#[pyo3(signature = (path, max_cols, max_rows, bg_hex=None, sextants=true))]
pub fn render_image_file_halfblocks(
    path: &str,
    max_cols: u32,
    max_rows: u32,
    bg_hex: Option<&str>,
    sextants: bool,
) -> PyResult<(u32, u32, Vec<HalfBlockRow>)> {
    let (key, _size) = stat_file_key(path).map_err(PyValueError::new_err)?;
    if let Some(cached) = cache_get_decoded(key) {
        return Ok(render_rgba_chafa(
            &cached, max_cols, max_rows, bg_hex, sextants,
        ));
    }
    let (data, read_key) = read_bounded_file(path).map_err(PyValueError::new_err)?;
    let rgba = decode_rgba_strict(&data, read_key).map_err(PyValueError::new_err)?;
    Ok(render_rgba_chafa(
        &rgba, max_cols, max_rows, bg_hex, sextants,
    ))
}

/// Prepare Retina native bytes from raw image bytes for Kitty (PNG) / iTerm2 (JPEG or PNG).
#[pyfunction]
#[pyo3(signature = (data, max_cols, max_rows, prefer_jpeg=false))]
pub fn prepare_terminal_image_png<'py>(
    py: Python<'py>,
    data: &[u8],
    max_cols: u32,
    max_rows: u32,
    prefer_jpeg: bool,
) -> PyResult<PyNativePayload<'py>> {
    let key = hash_bytes_128(data);
    let rgba = decode_rgba_strict(data, key).map_err(PyValueError::new_err)?;
    let (ow, oh, cols, rows, dst_w, dst_h, payload) =
        encode_native_terminal_png(Some(data), &rgba, max_cols, max_rows, prefer_jpeg)
            .map_err(PyValueError::new_err)?;
    Ok((ow, oh, cols, rows, dst_w, dst_h, PyBytes::new(py, &payload)))
}

/// Prepare Retina native bytes from an image file on disk for Kitty (PNG) / iTerm2 (JPEG or PNG).
#[pyfunction]
#[pyo3(signature = (path, max_cols, max_rows, prefer_jpeg=false))]
pub fn prepare_terminal_image_file_png<'py>(
    py: Python<'py>,
    path: &str,
    max_cols: u32,
    max_rows: u32,
    prefer_jpeg: bool,
) -> PyResult<PyNativePayload<'py>> {
    let (key, _size) = stat_file_key(path).map_err(PyValueError::new_err)?;
    if let Some(cached) = cache_get_decoded(key) {
        let (ow, oh, cols, rows, dst_w, dst_h, payload) =
            encode_native_terminal_png(None, &cached, max_cols, max_rows, prefer_jpeg)
                .map_err(PyValueError::new_err)?;
        return Ok((ow, oh, cols, rows, dst_w, dst_h, PyBytes::new(py, &payload)));
    }
    let (data, read_key) = read_bounded_file(path).map_err(PyValueError::new_err)?;
    let rgba = decode_rgba_strict(&data, read_key).map_err(PyValueError::new_err)?;
    let (ow, oh, cols, rows, dst_w, dst_h, payload) =
        encode_native_terminal_png(Some(&data), &rgba, max_cols, max_rows, prefer_jpeg)
            .map_err(PyValueError::new_err)?;
    Ok((ow, oh, cols, rows, dst_w, dst_h, PyBytes::new(py, &payload)))
}

/// Crop a native image payload vertically to a visible cell-row slice for flicker-free partial scroll.
#[pyfunction]
#[pyo3(signature = (payload, row_start, row_count, total_rows, prefer_jpeg=true))]
pub fn crop_terminal_image_rows<'py>(
    py: Python<'py>,
    payload: &[u8],
    row_start: u32,
    row_count: u32,
    total_rows: u32,
    prefer_jpeg: bool,
) -> PyResult<Bound<'py, PyBytes>> {
    let cropped = crop_native_terminal_rows(payload, row_start, row_count, total_rows, prefer_jpeg)
        .map_err(PyValueError::new_err)?;
    Ok(PyBytes::new(py, &cropped))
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
    fn renders_vertical_edge_with_subcell_precision() {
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
        assert!(
            all_chars.contains('▌') || all_chars.contains('▎') || all_chars.contains('▊'),
            "expected vertical subcell glyph in {all_chars:?}"
        );
    }

    #[test]
    fn renders_sextants_and_diagonals_on_curved_shapes_and_respects_sextants_flag() {
        // Draw a crisp circle on a 120x120 canvas so diagonal and sextant cells appear.
        let png = make_png(120, 120, |x, y| {
            let dx = x as i32 - 60;
            let dy = y as i32 - 60;
            if dx * dx + dy * dy <= 42 * 42 {
                [245, 210, 60, 255]
            } else {
                [20, 30, 55, 255]
            }
        });
        let (_, _, rows_sext) =
            decode_and_render_chafa(&png, 30, 15, Some("#141e37"), true).unwrap();
        let chars_sext: String = rows_sext
            .iter()
            .flat_map(|r| r.iter().map(|s| s.0.as_str()))
            .collect();
        assert!(
            chars_sext
                .chars()
                .any(|c| ('\u{1FB00}'..='\u{1FB6B}').contains(&c)),
            "expected Unicode 13.0 sextant/diagonal glyphs on circle edge, got {chars_sext:?}"
        );

        let (_, _, rows_quad) =
            decode_and_render_chafa(&png, 30, 15, Some("#141e37"), false).unwrap();
        let chars_quad: String = rows_quad
            .iter()
            .flat_map(|r| r.iter().map(|s| s.0.as_str()))
            .collect();
        assert!(
            !chars_quad
                .chars()
                .any(|c| ('\u{1FB00}'..='\u{1FB6B}').contains(&c)),
            "sextants=false must stay strictly in universal Block Elements"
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
        let (ow, oh, cols, rows, dst_w, dst_h, out_png) =
            encode_native_terminal_png(Some(&png), &rgba, 40, 15, false).unwrap();
        assert_eq!((ow, oh), (240, 120));
        assert_eq!((cols, rows), (40, 10));
        assert_eq!((dst_w, dst_h), (240, 120));
        assert!(out_png.starts_with(b"\x89PNG\r\n\x1a\n"));

        // Opaque image with prefer_jpeg=true produces compact JPEG, and vertical row cropping works.
        let (_, _, _, _, _, _, out_jpg) =
            encode_native_terminal_png(None, &rgba, 40, 15, true).unwrap();
        assert!(out_jpg.starts_with(&[0xFF, 0xD8, 0xFF]));
        let cropped = crop_native_terminal_rows(&out_jpg, 2, 5, 10, true).unwrap();
        assert!(cropped.starts_with(&[0xFF, 0xD8, 0xFF]));
    }

    #[test]
    fn rejects_empty_and_oversized_payloads() {
        assert!(decode_and_render_halfblocks(&[], 20, 10, None).is_err());
        let huge = vec![0u8; MAX_IMAGE_INPUT_BYTES + 1];
        assert!(decode_and_render_halfblocks(&huge, 20, 10, None).is_err());
    }
}
