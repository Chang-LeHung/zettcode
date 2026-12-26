//! Pure-Rust terminal image decoder and truecolor half-block (`▀` / `█`) renderer.
//!
//! Decodes PNG, JPEG, GIF, and WebP images under strict byte and memory limits,
//! downscales them to fit the terminal's cell grid while preserving aspect ratio
//! (2 vertical pixels per terminal cell), composites alpha over the active theme
//! background, and run-length encodes identical adjacent cells into compact styled spans.

use image::imageops::FilterType;
use image::{ImageReader, Limits};
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use std::io::Cursor;
use std::path::Path;

/// Maximum raw encoded file size accepted before decoding (10 MiB).
pub const MAX_IMAGE_INPUT_BYTES: usize = 10 * 1024 * 1024;
/// Maximum decoded pixel dimension along either axis (prevents decompression bombs).
const MAX_DECODE_DIM: u32 = 8192;
/// Maximum decoded pixel buffer allocation allowed during decode (64 MiB).
const MAX_DECODE_ALLOC: u64 = 64 * 1024 * 1024;
/// Hard ceiling on output terminal grid dimensions.
const MAX_RENDER_COLS: u32 = 160;
const MAX_RENDER_ROWS: u32 = 60;

/// One rendered terminal row: sequence of RLE spans `(text, fg_hex, bg_hex_or_none)`.
pub type HalfBlockRow = Vec<(String, String, Option<String>)>;

/// Parse a `#rrggbb` hex colour string into `(r, g, b)`, defaulting to dark charcoal.
fn parse_bg_rgb(bg_hex: Option<&str>) -> (u8, u8, u8) {
    if let Some(raw) = bg_hex {
        let hex = raw.trim().trim_start_matches('#');
        if hex.len() == 6 {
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

/// Core pure-Rust decoder and half-block encoder (usable directly in `cargo test` without Python).
pub fn decode_and_render_halfblocks(
    data: &[u8],
    max_cols: u32,
    max_rows: u32,
    bg_hex: Option<&str>,
) -> Result<(u32, u32, Vec<HalfBlockRow>), String> {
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

    let cols = max_cols.clamp(1, MAX_RENDER_COLS);
    let rows = max_rows.clamp(1, MAX_RENDER_ROWS);

    let mut reader = ImageReader::new(Cursor::new(data))
        .with_guessed_format()
        .map_err(|e| format!("failed to read image header: {e}"))?;

    let mut limits = Limits::default();
    limits.max_image_width = Some(MAX_DECODE_DIM);
    limits.max_image_height = Some(MAX_DECODE_DIM);
    limits.max_alloc = Some(MAX_DECODE_ALLOC);
    reader.limits(limits);

    let img = reader
        .decode()
        .map_err(|e| format!("failed to decode image: {e}"))?;

    let orig_w = img.width();
    let orig_h = img.height();
    if orig_w == 0 || orig_h == 0 {
        return Err("image has zero dimension".to_string());
    }

    let max_px_w = cols as f64;
    let max_px_h = (rows * 2) as f64;
    let scale = (max_px_w / orig_w as f64)
        .min(max_px_h / orig_h as f64)
        .min(1.0);
    let dst_w = ((orig_w as f64 * scale).round() as u32).clamp(1, cols);
    let dst_h = ((orig_h as f64 * scale).round() as u32).clamp(1, rows * 2);

    let resized = if dst_w == orig_w && dst_h == orig_h {
        img.to_rgba8()
    } else {
        // Use fast Triangle filter for heavy downscales (>4x) and crisp Lanczos3 for moderate/small scales.
        let ratio = (orig_w as f64 / dst_w as f64).max(orig_h as f64 / dst_h as f64);
        let filter = if ratio > 4.0 {
            FilterType::Triangle
        } else {
            FilterType::Lanczos3
        };
        img.resize_exact(dst_w, dst_h, filter).to_rgba8()
    };

    let bg = parse_bg_rgb(bg_hex);
    let out_rows = dst_h.div_ceil(2);
    let mut rendered: Vec<HalfBlockRow> = Vec::with_capacity(out_rows as usize);

    for cell_y in 0..out_rows {
        let top_y = cell_y * 2;
        let bot_y = top_y + 1;
        let mut spans: HalfBlockRow = Vec::new();
        let mut run_text = String::new();
        let mut run_fg: Option<(u8, u8, u8)> = None;
        let mut run_bg: Option<Option<(u8, u8, u8)>> = None;

        for x in 0..dst_w {
            let top = composite_rgba(resized.get_pixel(x, top_y).0, bg);
            let bot = if bot_y < dst_h {
                composite_rgba(resized.get_pixel(x, bot_y).0, bg)
            } else {
                bg
            };
            let (ch, fg_rgb, bg_rgb) = if top == bot {
                ('█', top, None)
            } else {
                ('▀', top, Some(bot))
            };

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

    Ok((orig_w, orig_h, rendered))
}

/// Decode raw PNG/JPEG/GIF/WebP bytes and render them as adaptive truecolor half-block rows.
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

/// Read an image file from disk (enforcing the 10 MiB cap before reading) and render half-block rows.
#[pyfunction]
#[pyo3(signature = (path, max_cols, max_rows, bg_hex=None))]
pub fn render_image_file_halfblocks(
    path: &str,
    max_cols: u32,
    max_rows: u32,
    bg_hex: Option<&str>,
) -> PyResult<(u32, u32, Vec<HalfBlockRow>)> {
    let file_path = Path::new(path);
    let meta = std::fs::metadata(file_path)
        .map_err(|e| PyValueError::new_err(format!("cannot stat image file: {e}")))?;
    if !meta.is_file() {
        return Err(PyValueError::new_err("image path is not a regular file"));
    }
    if meta.len() as usize > MAX_IMAGE_INPUT_BYTES {
        return Err(PyValueError::new_err(format!(
            "image exceeds {} byte limit ({} bytes)",
            MAX_IMAGE_INPUT_BYTES,
            meta.len()
        )));
    }
    let data = std::fs::read(file_path)
        .map_err(|e| PyValueError::new_err(format!("cannot read image file: {e}")))?;
    decode_and_render_halfblocks(&data, max_cols, max_rows, bg_hex).map_err(PyValueError::new_err)
}

#[cfg(test)]
mod tests {
    use super::*;
    use image::{ImageFormat, Rgba, RgbaImage};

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
        // 4x2 image: top row red, bottom row blue -> 1 terminal row of 4x '▀' merged into 1 span!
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
    fn downscales_large_image_to_fit_terminal_bounds_preserving_aspect() {
        // 200x100 image fitted into 40x15 terminal cells (40x30 px) -> 40x20 px -> 10 rows of 40 cols.
        let png = make_png(200, 100, |_x, _y| [16, 128, 64, 255]);
        let (ow, oh, rows) = decode_and_render_halfblocks(&png, 40, 15, Some("#101010")).unwrap();
        assert_eq!((ow, oh), (200, 100));
        assert_eq!(rows.len(), 10);
        // Solid colour collapses each row to one full-block RLE span of width 40.
        assert_eq!(rows[0].len(), 1);
        assert_eq!(rows[0][0].0.chars().count(), 40);
        assert_eq!(rows[0][0].0.chars().next(), Some('█'));
        assert_eq!(rows[0][0].2, None);
    }

    #[test]
    fn composites_transparent_pixels_over_theme_background() {
        let png = make_png(2, 2, |_x, _y| [0, 0, 0, 0]);
        let (_ow, _oh, rows) = decode_and_render_halfblocks(&png, 10, 10, Some("#123456")).unwrap();
        assert_eq!(rows.len(), 1);
        assert_eq!(rows[0][0].1, "#123456");
    }

    #[test]
    fn rejects_empty_and_oversized_payloads() {
        assert!(decode_and_render_halfblocks(&[], 20, 10, None).is_err());
        let huge = vec![0u8; MAX_IMAGE_INPUT_BYTES + 1];
        assert!(decode_and_render_halfblocks(&huge, 20, 10, None).is_err());
    }
}
