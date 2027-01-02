mod image_render;

use pyo3::prelude::*;
use std::collections::HashMap;
use std::fmt::Write as _;
use std::sync::{OnceLock, RwLock};

// Cell layout in u64:
//   bit 63:      continuation flag
//   bits 32..63: style_id (31 bits)
//   bits 0..32:  glyph_id (32 bits)
// Zero (0u64) is (" ", DEFAULT_STYLE, continuation=false).
const CONT_BIT: u64 = 1u64 << 63;
const STYLE_SHIFT: u32 = 32;
const STYLE_MASK: u64 = 0x7fff_ffff;
const GLYPH_MASK: u64 = 0xffff_ffff;

const GLYPH_SPACE: u32 = 0;
const GLYPH_EMPTY: u32 = 1;
const GLYPH_REPLACEMENT: u32 = 2;
const GLYPH_ASCII_OFFSET: u32 = 3; // '!' (0x21) ..= '~' (0x7e)

const FLAG_BOLD: u8 = 1 << 0;
const FLAG_DIM: u8 = 1 << 1;
const FLAG_ITALIC: u8 = 1 << 2;
const FLAG_STRIKE: u8 = 1 << 3;
const FLAG_REVERSE: u8 = 1 << 4;
const FLAG_UNDERLINE: u8 = 1 << 5;

const DEPTH_MONO: u32 = 1;
const DEPTH_ANSI16: u32 = 16;
const DEPTH_ANSI256: u32 = 256;
const DEPTH_TRUECOLOR: u32 = 1 << 24;

const ANSI16_RGB: [(i32, i32, i32); 16] = [
    (0, 0, 0),
    (205, 0, 0),
    (0, 205, 0),
    (205, 205, 0),
    (0, 0, 238),
    (205, 0, 205),
    (0, 205, 205),
    (229, 229, 229),
    (127, 127, 127),
    (255, 0, 0),
    (0, 255, 0),
    (255, 255, 0),
    (92, 92, 255),
    (255, 0, 255),
    (0, 255, 255),
    (255, 255, 255),
];

const CUBE_STEPS: [i32; 6] = [0, 95, 135, 175, 215, 255];

#[inline(always)]
fn pack_cell(glyph_id: u32, style_id: u32, continuation: bool) -> u64 {
    let cont = if continuation { CONT_BIT } else { 0 };
    cont | (((style_id as u64) & STYLE_MASK) << STYLE_SHIFT) | (glyph_id as u64)
}

#[inline(always)]
fn cell_glyph_id(cell: u64) -> u32 {
    (cell & GLYPH_MASK) as u32
}

#[inline(always)]
fn cell_style_id(cell: u64) -> u32 {
    ((cell >> STYLE_SHIFT) & STYLE_MASK) as u32
}

#[inline(always)]
fn cell_is_cont(cell: u64) -> bool {
    (cell & CONT_BIT) != 0
}

#[inline(always)]
fn ascii_glyph_id(b: u8) -> u32 {
    if b == b' ' {
        GLYPH_SPACE
    } else {
        GLYPH_ASCII_OFFSET + (b - b'!') as u32
    }
}

fn parse_hex(value: &str) -> Option<(u8, u8, u8)> {
    let digits = value.strip_prefix('#').unwrap_or(value);
    if digits.len() != 6 || !digits.is_ascii() {
        return None;
    }
    let r = u8::from_str_radix(&digits[0..2], 16).ok()?;
    let g = u8::from_str_radix(&digits[2..4], 16).ok()?;
    let b = u8::from_str_radix(&digits[4..6], 16).ok()?;
    Some((r, g, b))
}

fn rgb_to_ansi16(r: u8, g: u8, b: u8) -> usize {
    let (ri, gi, bi) = (r as i32, g as i32, b as i32);
    let mut best_idx = 0usize;
    let mut best_dist = i32::MAX;
    for (idx, &(cr, cg, cb)) in ANSI16_RGB.iter().enumerate() {
        let d = (cr - ri) * (cr - ri) + (cg - gi) * (cg - gi) + (cb - bi) * (cb - bi);
        if d < best_dist {
            best_dist = d;
            best_idx = idx;
        }
    }
    best_idx
}

fn rgb_to_ansi256(r: u8, g: u8, b: u8) -> usize {
    let (ri, gi, bi) = (r as i32, g as i32, b as i32);
    let mut best_idx = 0usize;
    let mut best_dist = i32::MAX;
    let mut idx = 0usize;
    for &cr in &CUBE_STEPS {
        for &cg in &CUBE_STEPS {
            for &cb in &CUBE_STEPS {
                let d = (cr - ri) * (cr - ri) + (cg - gi) * (cg - gi) + (cb - bi) * (cb - bi);
                if d < best_dist {
                    best_dist = d;
                    best_idx = idx;
                }
                idx += 1;
            }
        }
    }
    for step in 0..24 {
        let level = 8 + step * 10;
        let d =
            (level - ri) * (level - ri) + (level - gi) * (level - gi) + (level - bi) * (level - bi);
        if d < best_dist {
            best_dist = d;
            best_idx = idx;
        }
        idx += 1;
    }
    best_idx + 16
}

fn encode_color(rgb: (u8, u8, u8), depth: u32, foreground: bool, out: &mut String) {
    let base = if foreground { 38 } else { 48 };
    match depth {
        DEPTH_TRUECOLOR => {
            let _ = write!(out, ";{base};2;{};{};{}", rgb.0, rgb.1, rgb.2);
        }
        DEPTH_ANSI256 => {
            let idx = rgb_to_ansi256(rgb.0, rgb.1, rgb.2);
            let _ = write!(out, ";{base};5;{idx}");
        }
        DEPTH_ANSI16 => {
            let idx = rgb_to_ansi16(rgb.0, rgb.1, rgb.2);
            let code = if idx < 8 {
                (if foreground { 30 } else { 40 }) + idx
            } else {
                (if foreground { 90 } else { 100 }) + idx - 8
            };
            let _ = write!(out, ";{code}");
        }
        _ => {}
    }
}

fn encode_sgr(
    fg_rgb: Option<(u8, u8, u8)>,
    bg_rgb: Option<(u8, u8, u8)>,
    flags: u8,
    depth: u32,
) -> String {
    let mut out = String::with_capacity(32);
    out.push_str("\x1b[0");
    if (flags & FLAG_BOLD) != 0 {
        out.push_str(";1");
    }
    if (flags & FLAG_DIM) != 0 {
        out.push_str(";2");
    }
    if (flags & FLAG_ITALIC) != 0 {
        out.push_str(";3");
    }
    if (flags & FLAG_UNDERLINE) != 0 {
        out.push_str(";4");
    }
    if (flags & FLAG_STRIKE) != 0 {
        out.push_str(";9");
    }
    if (flags & FLAG_REVERSE) != 0 {
        out.push_str(";7");
    }
    if depth != DEPTH_MONO {
        if let Some(rgb) = fg_rgb {
            encode_color(rgb, depth, true, &mut out);
        }
        if let Some(rgb) = bg_rgb {
            encode_color(rgb, depth, false, &mut out);
        }
    }
    out.push('m');
    out
}

fn sanitize_osc8_url(url: &str) -> String {
    url.chars()
        .filter(|&c| (' '..='~').contains(&c) || (c as u32) >= 0xA0)
        .collect()
}

#[derive(Clone, Hash, PartialEq, Eq)]
struct StyleKey {
    fg: Option<String>,
    bg: Option<String>,
    flags: u8,
    link: Option<String>,
}

struct StyleEntry {
    key: StyleKey,
    safe_link: Option<String>,
    sgr_truecolor: String,
    sgr_ansi256: String,
    sgr_ansi16: String,
    sgr_mono: String,
}

impl StyleEntry {
    fn new(key: StyleKey) -> Self {
        let fg_rgb = key.fg.as_deref().and_then(parse_hex);
        let bg_rgb = key.bg.as_deref().and_then(parse_hex);
        let flags = key.flags;
        let safe_link = key
            .link
            .as_deref()
            .map(sanitize_osc8_url)
            .filter(|s| !s.is_empty());
        Self {
            key,
            safe_link,
            sgr_truecolor: encode_sgr(fg_rgb, bg_rgb, flags, DEPTH_TRUECOLOR),
            sgr_ansi256: encode_sgr(fg_rgb, bg_rgb, flags, DEPTH_ANSI256),
            sgr_ansi16: encode_sgr(fg_rgb, bg_rgb, flags, DEPTH_ANSI16),
            sgr_mono: encode_sgr(fg_rgb, bg_rgb, flags, DEPTH_MONO),
        }
    }

    #[inline(always)]
    fn sgr(&self, depth: u32) -> &str {
        match depth {
            DEPTH_TRUECOLOR => &self.sgr_truecolor,
            DEPTH_ANSI256 => &self.sgr_ansi256,
            DEPTH_ANSI16 => &self.sgr_ansi16,
            _ => &self.sgr_mono,
        }
    }
}

struct StyleTable {
    entries: Vec<StyleEntry>,
    index: HashMap<StyleKey, u32>,
    keep_bg: HashMap<(u32, u32), u32>,
    invert: HashMap<u32, u32>,
    blank: HashMap<u32, u32>,
}

impl StyleTable {
    fn new() -> Self {
        let default_key = StyleKey {
            fg: None,
            bg: None,
            flags: 0,
            link: None,
        };
        let mut index = HashMap::new();
        index.insert(default_key.clone(), 0);
        Self {
            entries: vec![StyleEntry::new(default_key)],
            index,
            keep_bg: HashMap::new(),
            invert: HashMap::new(),
            blank: HashMap::new(),
        }
    }

    fn intern(&mut self, key: StyleKey) -> u32 {
        if let Some(&id) = self.index.get(&key) {
            return id;
        }
        let id = self.entries.len() as u32;
        self.index.insert(key.clone(), id);
        self.entries.push(StyleEntry::new(key));
        id
    }

    fn keep_bg_id(&mut self, base_id: u32, existing_id: u32) -> u32 {
        if let Some(&cached) = self.keep_bg.get(&(base_id, existing_id)) {
            return cached;
        }
        let base_has_bg = self.entries[base_id as usize].key.bg.is_some();
        let existing_bg = self.entries[existing_id as usize].key.bg.clone();
        let resolved = if base_has_bg || existing_bg.is_none() {
            base_id
        } else {
            let base_key = &self.entries[base_id as usize].key;
            let new_key = StyleKey {
                fg: base_key.fg.clone(),
                bg: existing_bg,
                flags: base_key.flags,
                link: base_key.link.clone(),
            };
            self.intern(new_key)
        };
        self.keep_bg.insert((base_id, existing_id), resolved);
        resolved
    }

    fn invert_id(&mut self, style_id: u32) -> u32 {
        if let Some(&cached) = self.invert.get(&style_id) {
            return cached;
        }
        let cur = &self.entries[style_id as usize].key;
        let new_key = StyleKey {
            fg: cur.fg.clone(),
            bg: cur.bg.clone(),
            flags: cur.flags ^ FLAG_REVERSE,
            link: cur.link.clone(),
        };
        let resolved = self.intern(new_key);
        self.invert.insert(style_id, resolved);
        resolved
    }

    /// Return the style a blank cell left by clearing a wide glyph takes: only the
    /// background of `style_id` survives, every other attribute is dropped.
    fn blank_id(&mut self, style_id: u32) -> u32 {
        if let Some(&cached) = self.blank.get(&style_id) {
            return cached;
        }
        let background = self.entries[style_id as usize].key.bg.clone();
        let resolved = match background {
            None => 0,
            Some(background) => self.intern(StyleKey {
                fg: None,
                bg: Some(background),
                flags: 0,
                link: None,
            }),
        };
        self.blank.insert(style_id, resolved);
        resolved
    }
}

struct GlyphTable {
    glyphs: Vec<String>,
    index: HashMap<String, u32>,
}

impl GlyphTable {
    fn new() -> Self {
        let mut glyphs = Vec::with_capacity(128);
        let mut index = HashMap::with_capacity(128);
        glyphs.push(" ".to_string());
        index.insert(" ".to_string(), GLYPH_SPACE);
        glyphs.push(String::new());
        index.insert(String::new(), GLYPH_EMPTY);
        glyphs.push("\u{fffd}".to_string());
        index.insert("\u{fffd}".to_string(), GLYPH_REPLACEMENT);
        for b in b'!'..=b'~' {
            let s = (b as char).to_string();
            let id = glyphs.len() as u32;
            debug_assert_eq!(id, ascii_glyph_id(b));
            glyphs.push(s.clone());
            index.insert(s, id);
        }
        Self { glyphs, index }
    }

    fn intern(&mut self, s: &str) -> u32 {
        if s.len() == 1 {
            let b = s.as_bytes()[0];
            if (0x20..=0x7e).contains(&b) {
                return ascii_glyph_id(b);
            }
        } else if s.is_empty() {
            return GLYPH_EMPTY;
        }
        if let Some(&id) = self.index.get(s) {
            return id;
        }
        let id = self.glyphs.len() as u32;
        self.glyphs.push(s.to_string());
        self.index.insert(s.to_string(), id);
        id
    }

    fn intern_char(&mut self, c: char) -> u32 {
        let code = c as u32;
        if (0x20..=0x7e).contains(&code) {
            return ascii_glyph_id(code as u8);
        }
        let mut buf = [0u8; 4];
        let s = c.encode_utf8(&mut buf);
        if let Some(&id) = self.index.get(s) {
            return id;
        }
        let id = self.glyphs.len() as u32;
        self.glyphs.push(s.to_string());
        self.index.insert(s.to_string(), id);
        id
    }
}

static STYLES: OnceLock<RwLock<StyleTable>> = OnceLock::new();
static GLYPHS: OnceLock<RwLock<GlyphTable>> = OnceLock::new();
static WCWIDTH_FN: OnceLock<Py<PyAny>> = OnceLock::new();
static WIDTH_CACHE: OnceLock<RwLock<HashMap<u32, i8>>> = OnceLock::new();

fn styles() -> &'static RwLock<StyleTable> {
    STYLES.get_or_init(|| RwLock::new(StyleTable::new()))
}

fn glyphs() -> &'static RwLock<GlyphTable> {
    GLYPHS.get_or_init(|| RwLock::new(GlyphTable::new()))
}

fn width_cache() -> &'static RwLock<HashMap<u32, i8>> {
    WIDTH_CACHE.get_or_init(|| RwLock::new(HashMap::with_capacity(2048)))
}

/// Intern a glyph string, checking the shared read lock before taking an exclusive write lock.
#[inline]
fn intern_glyph(s: &str) -> u32 {
    if s.len() == 1 {
        let b = s.as_bytes()[0];
        if (0x20..=0x7e).contains(&b) {
            return ascii_glyph_id(b);
        }
    } else if s.is_empty() {
        return GLYPH_EMPTY;
    }
    {
        let gtbl = glyphs().read().unwrap();
        if let Some(&id) = gtbl.index.get(s) {
            return id;
        }
    }
    let mut gtbl = glyphs().write().unwrap();
    gtbl.intern(s)
}

/// Intern one character glyph, checking the shared read lock before taking an exclusive write lock.
#[inline]
fn intern_glyph_char(c: char) -> u32 {
    let code = c as u32;
    if (0x20..=0x7e).contains(&code) {
        return ascii_glyph_id(code as u8);
    }
    let mut buf = [0u8; 4];
    let s = c.encode_utf8(&mut buf);
    {
        let gtbl = glyphs().read().unwrap();
        if let Some(&id) = gtbl.index.get(s) {
            return id;
        }
    }
    let mut gtbl = glyphs().write().unwrap();
    gtbl.intern_char(c)
}

/// Clip a vertical copy span in `i128` so every `isize` argument matches Python's `Canvas.blit_rect`.
fn clip_vertical(
    dst_height: usize,
    src_height: usize,
    dst_y: isize,
    src_y: isize,
    height: Option<isize>,
) -> Option<(usize, usize, usize)> {
    let dst_limit = dst_height as i128;
    let src_limit = src_height as i128;
    let mut count = match height {
        Some(h) => h as i128,
        None => src_limit - src_y as i128,
    };
    if count <= 0 {
        return None;
    }
    let mut sy = src_y as i128;
    let mut dy = dst_y as i128;
    if sy < 0 {
        let cut = (-sy).min(count);
        dy += cut;
        sy += cut;
        count -= cut;
    }
    if dy < 0 {
        let cut = (-dy).min(count);
        sy += cut;
        dy += cut;
        count -= cut;
    }
    if count <= 0 || dy >= dst_limit || sy >= src_limit {
        return None;
    }
    let rows = count.min(dst_limit - dy).min(src_limit - sy) as usize;
    if rows == 0 {
        return None;
    }
    Some((dy as usize, sy as usize, rows))
}

#[pyfunction]
fn register_wcwidth(func: Py<PyAny>) {
    let _ = WCWIDTH_FN.set(func);
}

#[inline(always)]
fn char_width_and_replacement(py: Python<'_>, c: char) -> (bool, usize) {
    let code = c as u32;
    if (0x20..=0x7e).contains(&code) {
        return (false, 1);
    }
    if code == 0 {
        return (false, 0);
    }
    if code < 0x20 || code == 0x7f {
        return (true, 1);
    }
    {
        let cache = width_cache().read().unwrap();
        if let Some(&w) = cache.get(&code) {
            return if w < 0 {
                (true, 1)
            } else {
                (false, w as usize)
            };
        }
    }
    let w: i8 = match WCWIDTH_FN.get() {
        Some(func) => {
            let mut buf = [0u8; 4];
            let s: &str = c.encode_utf8(&mut buf);
            func.call1(py, (s,))
                .and_then(|res| res.extract::<i8>(py))
                .unwrap_or(1)
        }
        None => 1,
    };
    {
        let mut cache = width_cache().write().unwrap();
        cache.insert(code, w);
    }
    if w < 0 {
        (true, 1)
    } else {
        (false, w as usize)
    }
}

fn keep_background(base_id: u32, existing_id: u32) -> u32 {
    if existing_id == 0 {
        return base_id;
    }
    {
        let tbl = styles().read().unwrap();
        if tbl.entries[base_id as usize].key.bg.is_some() {
            return base_id;
        }
        if let Some(&cached) = tbl.keep_bg.get(&(base_id, existing_id)) {
            return cached;
        }
    }
    let mut tbl = styles().write().unwrap();
    tbl.keep_bg_id(base_id, existing_id)
}

/// Return the style id of a blank cell left behind when a wide glyph is cleared:
/// only the background of `style_id` survives.
fn blank_style_id(style_id: u32) -> u32 {
    if style_id == 0 {
        return 0;
    }
    {
        let tbl = styles().read().unwrap();
        let entry = &tbl.entries[style_id as usize];
        if entry.key.bg.is_none() {
            return 0;
        }
        if let Some(&cached) = tbl.blank.get(&style_id) {
            return cached;
        }
    }
    let mut tbl = styles().write().unwrap();
    tbl.blank_id(style_id)
}

/// Return the columns `glyph` occupies on screen, summed over its characters.
fn text_display_width(py: Python<'_>, glyph: &str) -> usize {
    let mut chars = glyph.chars();
    match (chars.next(), chars.next()) {
        (None, _) => 0,
        (Some(c), None) => {
            let (_, width) = char_width_and_replacement(py, c);
            width
        }
        _ => glyph
            .chars()
            .map(|c| {
                let (_, width) = char_width_and_replacement(py, c);
                width
            })
            .sum(),
    }
}

/// Return the columns a fill glyph occupies, never less than one cell.
fn fill_glyph_width(py: Python<'_>, character: &str) -> usize {
    let width = text_display_width(py, character);
    width.max(1)
}

#[pyfunction]
#[pyo3(signature = (foreground, background, bold, italic, dim, strike, reverse, underline=false, link=None))]
#[allow(clippy::too_many_arguments)]
fn register_style(
    foreground: Option<String>,
    background: Option<String>,
    bold: bool,
    italic: bool,
    dim: bool,
    strike: bool,
    reverse: bool,
    underline: bool,
    link: Option<String>,
) -> u32 {
    let mut flags = 0u8;
    if bold {
        flags |= FLAG_BOLD;
    }
    if dim {
        flags |= FLAG_DIM;
    }
    if italic {
        flags |= FLAG_ITALIC;
    }
    if strike {
        flags |= FLAG_STRIKE;
    }
    if reverse {
        flags |= FLAG_REVERSE;
    }
    if underline {
        flags |= FLAG_UNDERLINE;
    }
    let key = StyleKey {
        fg: foreground,
        bg: background,
        flags,
        link,
    };
    {
        let tbl = styles().read().unwrap();
        if let Some(&id) = tbl.index.get(&key) {
            return id;
        }
    }
    let mut tbl = styles().write().unwrap();
    tbl.intern(key)
}

#[pyclass]
struct RustCanvas {
    #[pyo3(get)]
    width: usize,
    #[pyo3(get)]
    height: usize,
    cells: Vec<u64>,
}

impl RustCanvas {
    /// Return the inclusive `(lead, end)` column span of the wide glyph touching `col`.
    ///
    /// `None` when the cell is an ordinary one-column cell. A continuation cell walks
    /// left to the cell that leads it; a leader with continuation cells to its right
    /// ends at the last of them. A stray run of continuation cells with no leader in
    /// front of it (which no Canvas write leaves) is still reported so it can be cleared.
    fn glyph_span_at(&self, row_start: usize, col: usize) -> Option<(usize, usize)> {
        let cell = self.cells[row_start + col];
        let lead = if cell_is_cont(cell) {
            let mut lead = col;
            while lead > 0 && cell_is_cont(self.cells[row_start + lead]) {
                lead -= 1;
            }
            lead
        } else if col + 1 < self.width && cell_is_cont(self.cells[row_start + col + 1]) {
            col
        } else {
            return None;
        };
        let mut end = col;
        while end + 1 < self.width && cell_is_cont(self.cells[row_start + end + 1]) {
            end += 1;
        }
        Some((lead, end))
    }

    /// Blank every cell of the wide glyph spanning `lead..=end`.
    fn clear_span(&mut self, row_start: usize, lead: usize, end: usize) {
        for col in lead..=end {
            let idx = row_start + col;
            let sid = cell_style_id(self.cells[idx]);
            self.cells[idx] = pack_cell(GLYPH_SPACE, blank_style_id(sid), false);
        }
    }

    /// Blank the whole wide glyph touching `col`, including a half outside a rectangle.
    fn clear_glyph_at(&mut self, row_start: usize, col: usize) {
        if let Some((lead, end)) = self.glyph_span_at(row_start, col) {
            self.clear_span(row_start, lead, end);
        }
    }

    /// Blank every wide glyph whose leading or continuation cell overlaps `[x, x + width)`.
    fn clear_overlapping_glyphs(&mut self, row_start: usize, x: usize, width: usize) {
        for col in x..x + width {
            if self.glyph_span_at(row_start, col).is_some() {
                self.clear_glyph_at(row_start, col);
            }
        }
    }

    /// Return whether the cell immediately left of `col` is a wide glyph whose span reaches `col`.
    fn wide_lead_covers(&self, py: Python<'_>, row_start: usize, col: usize) -> bool {
        if col == 0 {
            return false;
        }
        let mut lead = col - 1;
        while lead > 0 && cell_is_cont(self.cells[row_start + lead]) {
            lead -= 1;
        }
        let lead_cell = self.cells[row_start + lead];
        if cell_is_cont(lead_cell) {
            return false;
        }
        for chain_col in lead + 1..col {
            if !cell_is_cont(self.cells[row_start + chain_col]) {
                return false;
            }
        }
        let glyph = {
            let gid = cell_glyph_id(lead_cell);
            let gtbl = glyphs().read().unwrap();
            gtbl.glyphs[gid as usize].clone()
        };
        let width = text_display_width(py, &glyph);
        width > 1 && lead + width > col
    }

    fn set_char_with_width(
        &mut self,
        x: isize,
        y: isize,
        c: char,
        replaced: bool,
        width: usize,
        style_id: u32,
    ) -> usize {
        if y < 0 || (y as usize) >= self.height || x >= (self.width as isize) {
            return width;
        }
        let row_start = (y as usize) * self.width;
        if width == 0 {
            if x > 0 {
                let idx = row_start + (x as usize) - 1;
                let prev = self.cells[idx];
                let prev_gid = cell_glyph_id(prev);
                let mut combined = {
                    let gtbl = glyphs().read().unwrap();
                    gtbl.glyphs[prev_gid as usize].clone()
                };
                combined.push(c);
                let new_gid = intern_glyph(&combined);
                self.cells[idx] = pack_cell(new_gid, cell_style_id(prev), cell_is_cont(prev));
            }
            return 0;
        }
        if x < 0 || (x as usize) + width > self.width {
            return width;
        }
        let xu = x as usize;
        let existing_sid = cell_style_id(self.cells[row_start + xu]);
        let resolved_sid = keep_background(style_id, existing_sid);
        let gid = if replaced {
            GLYPH_REPLACEMENT
        } else {
            intern_glyph_char(c)
        };
        self.clear_overlapping_glyphs(row_start, xu, width);
        self.cells[row_start + xu] = pack_cell(gid, resolved_sid, false);
        if width > 1 {
            let cont_cell = pack_cell(GLYPH_EMPTY, resolved_sid, true);
            for offset in 1..width {
                self.cells[row_start + xu + offset] = cont_cell;
            }
        }
        width
    }

    fn set_char_internal(
        &mut self,
        py: Python<'_>,
        x: isize,
        y: isize,
        c: char,
        style_id: u32,
    ) -> usize {
        let (replaced, width) = char_width_and_replacement(py, c);
        self.set_char_with_width(x, y, c, replaced, width, style_id)
    }

    #[allow(clippy::too_many_arguments)]
    fn fill_internal(
        &mut self,
        py: Python<'_>,
        x: isize,
        y: isize,
        width: isize,
        height: isize,
        style_id: u32,
        character: &str,
    ) {
        if width <= 0 || height <= 0 {
            return;
        }
        let y0 = y.max(0) as usize;
        let y1 = (y + height).min(self.height as isize).max(0) as usize;
        let x0 = x.max(0) as usize;
        let x1 = (x + width).min(self.width as isize).max(0) as usize;
        if y0 >= y1 || x0 >= x1 {
            return;
        }
        let glyph_width = fill_glyph_width(py, character);
        let gid = if character == " " {
            GLYPH_SPACE
        } else {
            intern_glyph(character)
        };
        let packed = pack_cell(gid, style_id, false);
        let blank = pack_cell(GLYPH_SPACE, style_id, false);
        let cont_cell = pack_cell(GLYPH_EMPTY, style_id, true);
        for row in y0..y1 {
            let row_start = row * self.width;
            // A wide glyph cut by either edge of the rectangle is cleared whole,
            // including the half that lies outside the rectangle.
            if cell_is_cont(self.cells[row_start + x0]) {
                self.clear_glyph_at(row_start, x0);
            }
            if x1 < self.width && cell_is_cont(self.cells[row_start + x1]) {
                self.clear_glyph_at(row_start, x1);
            }
            if glyph_width <= 1 {
                let start = row_start + x0;
                let end = row_start + x1;
                self.cells[start..end].fill(packed);
                continue;
            }
            let mut col = x0;
            while col + glyph_width <= x1 {
                self.cells[row_start + col] = packed;
                for offset in 1..glyph_width {
                    self.cells[row_start + col + offset] = cont_cell;
                }
                col += glyph_width;
            }
            if col < x1 {
                let start = row_start + col;
                let end = row_start + x1;
                self.cells[start..end].fill(blank);
            }
        }
    }

    /// Copy one clipped span into row `dst_y`, keeping wide glyphs whole.
    ///
    /// `src_row` holds the source row's cells (its length is the source width) and
    /// `dst_y` is already inside this canvas. Clipping runs in `i128` so every
    /// `isize` argument lands on the same cells as the pure-Python `Canvas.blit_row`.
    fn blit_span(
        &mut self,
        src_row: &[u64],
        x: isize,
        dst_y: usize,
        source_x: isize,
        width: Option<isize>,
    ) {
        let dst_width = self.width;
        let src_width = src_row.len();
        let dst_limit = dst_width as i128;
        let src_limit = src_width as i128;
        let mut count = match width {
            Some(width) => width as i128,
            None => src_width as i128 - source_x as i128,
        };
        if count <= 0 {
            return;
        }
        let mut src_x = source_x as i128;
        let mut dst_x = x as i128;
        if src_x < 0 {
            let cut = (-src_x).min(count);
            dst_x += cut;
            src_x += cut;
            count -= cut;
        }
        if dst_x < 0 {
            let cut = (-dst_x).min(count);
            src_x += cut;
            dst_x += cut;
            count -= cut;
        }
        if count <= 0 || dst_x >= dst_limit || src_x >= src_limit {
            return;
        }
        let mut dst_u = dst_x as usize;
        let mut src_u = src_x as usize;
        let mut len = count.min(dst_limit - dst_x).min(src_limit - src_x) as usize;
        if len == 0 {
            return;
        }
        let dst_row_start = dst_y * dst_width;

        // A span that starts inside a wide glyph drops the glyph's trailing continuation cells.
        let mut lead = 0usize;
        while lead < len && cell_is_cont(src_row[src_u + lead]) {
            lead += 1;
        }
        if lead > 0 {
            if lead >= len {
                return;
            }
            src_u += lead;
            dst_u += lead;
            len -= lead;
        }
        // A span that stops inside a wide glyph drops its leader as well.
        let src_end = src_u + len;
        if src_end < src_width && cell_is_cont(src_row[src_end]) {
            let mut end = src_end;
            while end > src_u && cell_is_cont(src_row[end - 1]) {
                end -= 1;
            }
            len = end - src_u - 1;
            if len == 0 {
                return;
            }
        }
        let dst_end = dst_u + len;
        // Clear existing wide glyphs that the copy would cut in half at either edge.
        if cell_is_cont(self.cells[dst_row_start + dst_u]) {
            self.clear_glyph_at(dst_row_start, dst_u);
        }
        if dst_end < dst_width && cell_is_cont(self.cells[dst_row_start + dst_end]) {
            self.clear_glyph_at(dst_row_start, dst_end);
        }
        let dst_start = dst_row_start + dst_u;
        self.cells[dst_start..dst_start + len].copy_from_slice(&src_row[src_u..src_u + len]);
    }
}

#[pymethods]
impl RustCanvas {
    #[new]
    fn new(width: usize, height: usize) -> Self {
        Self {
            width,
            height,
            cells: vec![0u64; width.saturating_mul(height)],
        }
    }

    #[pyo3(signature = (style_id=0))]
    fn clear(&mut self, style_id: u32) {
        let packed = pack_cell(GLYPH_SPACE, style_id, false);
        self.cells.fill(packed);
    }

    fn copy_from(&mut self, other: &RustCanvas) -> PyResult<()> {
        if self.width != other.width || self.height != other.height {
            return Err(pyo3::exceptions::PyValueError::new_err(format!(
                "canvas size mismatch: {}x{} != {}x{}",
                self.width, self.height, other.width, other.height
            )));
        }
        self.cells.copy_from_slice(&other.cells);
        Ok(())
    }

    #[allow(clippy::too_many_arguments)]
    #[pyo3(signature = (source, dst_x, dst_y, src_x=0, src_y=0, width=None, height=None))]
    fn blit_rect(
        &mut self,
        source: &RustCanvas,
        dst_x: isize,
        dst_y: isize,
        src_x: isize,
        src_y: isize,
        width: Option<isize>,
        height: Option<isize>,
    ) {
        if let Some((dy, sy, rows)) =
            clip_vertical(self.height, source.height, dst_y, src_y, height)
        {
            let sw = source.width;
            for r in 0..rows {
                let src_start = (sy + r) * sw;
                let src_row = &source.cells[src_start..src_start + sw];
                self.blit_span(src_row, dst_x, dy + r, src_x, width);
            }
        }
    }

    #[allow(clippy::too_many_arguments)]
    #[pyo3(signature = (dst_x, dst_y, src_x=0, src_y=0, width=None, height=None))]
    fn blit_rect_self(
        &mut self,
        dst_x: isize,
        dst_y: isize,
        src_x: isize,
        src_y: isize,
        width: Option<isize>,
        height: Option<isize>,
    ) {
        if let Some((dy, sy, rows)) = clip_vertical(self.height, self.height, dst_y, src_y, height)
        {
            let w = self.width;
            if dy > sy {
                for r in (0..rows).rev() {
                    let src_start = (sy + r) * w;
                    let src_row = self.cells[src_start..src_start + w].to_vec();
                    self.blit_span(&src_row, dst_x, dy + r, src_x, width);
                }
            } else {
                for r in 0..rows {
                    let src_start = (sy + r) * w;
                    let src_row = self.cells[src_start..src_start + w].to_vec();
                    self.blit_span(&src_row, dst_x, dy + r, src_x, width);
                }
            }
        }
    }

    #[pyo3(signature = (source, x, y, source_x=0, source_y=0, width=None))]
    fn blit_row(
        &mut self,
        source: &RustCanvas,
        x: isize,
        y: isize,
        source_x: isize,
        source_y: isize,
        width: Option<isize>,
    ) {
        if y < 0 || (y as usize) >= self.height {
            return;
        }
        if source_y < 0 || (source_y as usize) >= source.height {
            return;
        }
        let src_start = (source_y as usize) * source.width;
        let src_row = &source.cells[src_start..src_start + source.width];
        self.blit_span(src_row, x, y as usize, source_x, width);
    }

    #[pyo3(signature = (x, y, source_x=0, source_y=0, width=None))]
    fn blit_row_self(
        &mut self,
        x: isize,
        y: isize,
        source_x: isize,
        source_y: isize,
        width: Option<isize>,
    ) {
        let dst_width = self.width;
        let dst_height = self.height;
        if y < 0 || (y as usize) >= dst_height {
            return;
        }
        if source_y < 0 || (source_y as usize) >= dst_height {
            return;
        }
        // Snapshot the source row so overlapping cells still read what they held before the copy.
        let src_start = (source_y as usize) * dst_width;
        let src_row = self.cells[src_start..src_start + dst_width].to_vec();
        self.blit_span(&src_row, x, y as usize, source_x, width);
    }

    #[allow(clippy::too_many_arguments)]
    #[pyo3(signature = (x, y, width, height, style_id, character=" "))]
    fn fill(
        &mut self,
        py: Python<'_>,
        x: isize,
        y: isize,
        width: isize,
        height: isize,
        style_id: u32,
        character: &str,
    ) {
        self.fill_internal(py, x, y, width, height, style_id, character);
    }

    fn set_cell(
        &mut self,
        py: Python<'_>,
        x: isize,
        y: isize,
        character: &str,
        style_id: u32,
    ) -> usize {
        let mut chars = character.chars();
        if let Some(c) = chars.next() {
            if chars.next().is_none() {
                return self.set_char_internal(py, x, y, c, style_id);
            }
        }
        // Empty string or multi-char string fallback
        if character.is_empty() {
            return 0;
        }
        // A multi-character glyph occupies its display width, like any other wide glyph.
        let width = text_display_width(py, character).max(1);
        if y < 0 || (y as usize) >= self.height || x >= (self.width as isize) {
            return width;
        }
        if x < 0 || (x as usize) + width > self.width {
            return width;
        }
        let row_start = (y as usize) * self.width;
        let xu = x as usize;
        let existing_sid = cell_style_id(self.cells[row_start + xu]);
        let resolved_sid = keep_background(style_id, existing_sid);
        let gid = intern_glyph(character);
        self.clear_overlapping_glyphs(row_start, xu, width);
        self.cells[row_start + xu] = pack_cell(gid, resolved_sid, false);
        if width > 1 {
            let cont_cell = pack_cell(GLYPH_EMPTY, resolved_sid, true);
            for offset in 1..width {
                self.cells[row_start + xu + offset] = cont_cell;
            }
        }
        width
    }

    #[allow(clippy::too_many_arguments)]
    #[pyo3(signature = (x, y, text, style_id, max_width=None, tab_size=4))]
    fn draw_text(
        &mut self,
        py: Python<'_>,
        x: isize,
        y: isize,
        text: &str,
        style_id: u32,
        max_width: Option<isize>,
        tab_size: usize,
    ) -> usize {
        let mut limit = (self.width as isize) - x;
        if let Some(mw) = max_width {
            if mw < limit {
                limit = mw;
            }
        }
        if limit <= 0 || text.is_empty() {
            return 0;
        }
        let limit_u = limit as usize;

        // Fast path: pure printable ASCII on a visible row with x >= 0.
        if y >= 0 && (y as usize) < self.height && x >= 0 && text.is_ascii() {
            let bytes = text.as_bytes();
            let mut simple = true;
            let mut count = bytes.len().min(limit_u);
            for (i, &b) in bytes.iter().take(limit_u).enumerate() {
                if b == b'\r' || b == b'\n' {
                    count = i;
                    break;
                }
                if !(0x20..=0x7e).contains(&b) {
                    simple = false;
                    break;
                }
            }
            if simple {
                if count == 0 {
                    return 0;
                }
                let row_base = (y as usize) * self.width;
                let xu = x as usize;
                // Every cell of the chunk is rewritten as a one-column cell, so only a
                // wide glyph cut by either edge of the chunk can be left half-written.
                if cell_is_cont(self.cells[row_base + xu]) {
                    self.clear_glyph_at(row_base, xu);
                }
                let after = xu + count;
                if after < self.width && cell_is_cont(self.cells[row_base + after]) {
                    self.clear_glyph_at(row_base, after);
                }
                let row_start = row_base + xu;
                // Check if base style already has a background (avoid keep_bg completely)
                let base_has_bg = {
                    let tbl = styles().read().unwrap();
                    tbl.entries[style_id as usize].key.bg.is_some()
                };
                if base_has_bg {
                    let style_bits = ((style_id as u64) & STYLE_MASK) << STYLE_SHIFT;
                    for (i, &b) in bytes[..count].iter().enumerate() {
                        self.cells[row_start + i] = style_bits | (ascii_glyph_id(b) as u64);
                    }
                } else {
                    let mut last_existing = u32::MAX;
                    let mut last_resolved = style_id;
                    for (i, &b) in bytes[..count].iter().enumerate() {
                        let existing_sid = cell_style_id(self.cells[row_start + i]);
                        let resolved = if existing_sid == last_existing {
                            last_resolved
                        } else {
                            let r = keep_background(style_id, existing_sid);
                            last_existing = existing_sid;
                            last_resolved = r;
                            r
                        };
                        self.cells[row_start + i] = pack_cell(ascii_glyph_id(b), resolved, false);
                    }
                }
                return count;
            }
        }

        // General path: handles Unicode, wide glyphs, combining marks, tabs, negative x, and out-of-bounds y.
        let mut used: usize = 0;
        let on_visible_row = y >= 0 && (y as usize) < self.height;
        let row_start = if on_visible_row {
            (y as usize) * self.width
        } else {
            0
        };
        let base_has_bg = if on_visible_row {
            let tbl = styles().read().unwrap();
            tbl.entries[style_id as usize].key.bg.is_some()
        } else {
            false
        };
        let mut last_existing = u32::MAX;
        let mut last_resolved = style_id;
        let mut last_char: Option<(char, bool, usize, u32)> = None;
        for c in text.chars() {
            if c == '\r' || c == '\n' {
                break;
            }
            if c == '\t' {
                let col = x + (used as isize);
                let tab = tab_size.max(1) as isize;
                let rem = col.rem_euclid(tab);
                let spaces = ((tab - rem) as usize).min(limit_u.saturating_sub(used));
                self.fill_internal(
                    py,
                    x + (used as isize),
                    y,
                    spaces as isize,
                    1,
                    style_id,
                    " ",
                );
                used += spaces;
                continue;
            }
            let (replaced, w, cached_gid) = match last_char {
                Some((lc, lr, lw, lgid)) if lc == c => (lr, lw, Some(lgid)),
                _ => {
                    let (r, width) = char_width_and_replacement(py, c);
                    (r, width, None)
                }
            };
            if used + w > limit_u {
                break;
            }
            let col = x + (used as isize);
            if on_visible_row && col >= 0 && w > 0 && (col as usize) + w <= self.width {
                let xu = col as usize;
                let resolved_sid = if base_has_bg {
                    style_id
                } else {
                    let existing_sid = cell_style_id(self.cells[row_start + xu]);
                    if existing_sid == last_existing {
                        last_resolved
                    } else {
                        let r = keep_background(style_id, existing_sid);
                        last_existing = existing_sid;
                        last_resolved = r;
                        r
                    }
                };
                let gid = match cached_gid {
                    Some(g) => g,
                    None => {
                        let g = if replaced {
                            GLYPH_REPLACEMENT
                        } else {
                            intern_glyph_char(c)
                        };
                        last_char = Some((c, replaced, w, g));
                        g
                    }
                };
                self.clear_overlapping_glyphs(row_start, xu, w);
                self.cells[row_start + xu] = pack_cell(gid, resolved_sid, false);
                if w > 1 {
                    let cont_cell = pack_cell(GLYPH_EMPTY, resolved_sid, true);
                    for offset in 1..w {
                        self.cells[row_start + xu + offset] = cont_cell;
                    }
                }
            } else {
                self.set_char_with_width(col, y, c, replaced, w, style_id);
            }
            used += w;
        }
        used
    }

    #[pyo3(signature = (x, y, spans, max_width=None))]
    fn draw_spans(
        &mut self,
        py: Python<'_>,
        x: isize,
        y: isize,
        spans: &Bound<'_, PyAny>,
        max_width: Option<isize>,
    ) -> PyResult<usize> {
        let mut limit = (self.width as isize) - x;
        if let Some(mw) = max_width {
            if mw < limit {
                limit = mw;
            }
        }
        if limit <= 0 {
            return Ok(0);
        }
        let limit_u = limit as usize;
        let on_visible_row = y >= 0 && (y as usize) < self.height;
        let row_base = if on_visible_row {
            (y as usize) * self.width
        } else {
            0
        };
        let mut used: usize = 0;
        let mut stbl_guard: Option<std::sync::RwLockReadGuard<'_, StyleTable>> = None;

        for item in spans.try_iter()? {
            if used >= limit_u {
                break;
            }
            let pair = item?;
            let tuple = pair.downcast::<pyo3::types::PyTuple>()?;
            let text_obj = tuple.get_item(0)?;
            let text_str = text_obj.downcast::<pyo3::types::PyString>()?;
            let text = text_str.to_str()?;
            if text.is_empty() {
                continue;
            }
            let style_id: u32 = tuple.get_item(1)?.extract()?;
            let cur_x = x + (used as isize);
            let rem = limit_u - used;

            if on_visible_row && cur_x >= 0 && text.is_ascii() {
                let bytes = text.as_bytes();
                let mut simple = true;
                let mut count = bytes.len().min(rem);
                for (i, &b) in bytes.iter().take(rem).enumerate() {
                    if b == b'\r' || b == b'\n' {
                        count = i;
                        break;
                    }
                    if !(0x20..=0x7e).contains(&b) {
                        simple = false;
                        break;
                    }
                }
                if simple {
                    if count == 0 {
                        continue;
                    }
                    let xu = cur_x as usize;
                    let left_cut = cell_is_cont(self.cells[row_base + xu]);
                    let after = xu + count;
                    let right_cut =
                        after < self.width && cell_is_cont(self.cells[row_base + after]);
                    if left_cut || right_cut {
                        stbl_guard = None;
                        if left_cut {
                            self.clear_glyph_at(row_base, xu);
                        }
                        if right_cut {
                            self.clear_glyph_at(row_base, after);
                        }
                    }
                    if stbl_guard.is_none() {
                        stbl_guard = Some(styles().read().unwrap());
                    }
                    let row_start = row_base + xu;
                    let base_has_bg = stbl_guard.as_ref().unwrap().entries[style_id as usize]
                        .key
                        .bg
                        .is_some();
                    if base_has_bg {
                        let style_bits = ((style_id as u64) & STYLE_MASK) << STYLE_SHIFT;
                        for (i, &b) in bytes[..count].iter().enumerate() {
                            self.cells[row_start + i] = style_bits | (ascii_glyph_id(b) as u64);
                        }
                    } else {
                        let mut last_existing = u32::MAX;
                        let mut last_resolved = style_id;
                        for (i, &b) in bytes[..count].iter().enumerate() {
                            let existing_sid = cell_style_id(self.cells[row_start + i]);
                            let resolved = if existing_sid == last_existing {
                                last_resolved
                            } else if existing_sid == 0 {
                                last_existing = 0;
                                last_resolved = style_id;
                                style_id
                            } else {
                                let cached = stbl_guard
                                    .as_ref()
                                    .unwrap()
                                    .keep_bg
                                    .get(&(style_id, existing_sid))
                                    .copied();
                                let r = match cached {
                                    Some(id) => id,
                                    None => {
                                        drop(stbl_guard.take());
                                        let computed = keep_background(style_id, existing_sid);
                                        stbl_guard = Some(styles().read().unwrap());
                                        computed
                                    }
                                };
                                last_existing = existing_sid;
                                last_resolved = r;
                                r
                            };
                            self.cells[row_start + i] =
                                pack_cell(ascii_glyph_id(b), resolved, false);
                        }
                    }
                    used += count;
                    continue;
                }
            }

            stbl_guard = None;
            used += self.draw_text(py, cur_x, y, text, style_id, Some(rem as isize), 4);
        }
        Ok(used)
    }

    fn invert_range(&mut self, x: isize, y: isize, width: isize) {
        if y < 0 || (y as usize) >= self.height || width <= 0 {
            return;
        }
        let x0 = x.max(0) as usize;
        let x1 = (x + width).min(self.width as isize).max(0) as usize;
        if x0 >= x1 {
            return;
        }
        let row_start = (y as usize) * self.width;
        let mut last_sid = u32::MAX;
        let mut last_inv = 0u32;
        let mut tbl_read = Some(styles().read().unwrap());
        for col in x0..x1 {
            let cell = self.cells[row_start + col];
            if cell_is_cont(cell) {
                continue;
            }
            let sid = cell_style_id(cell);
            let inv = if sid == last_sid {
                last_inv
            } else {
                let found = tbl_read
                    .as_ref()
                    .and_then(|tbl| tbl.invert.get(&sid).copied());
                let resolved = match found {
                    Some(id) => id,
                    None => {
                        drop(tbl_read.take());
                        let mut tbl = styles().write().unwrap();
                        let id = tbl.invert_id(sid);
                        drop(tbl);
                        tbl_read = Some(styles().read().unwrap());
                        id
                    }
                };
                last_sid = sid;
                last_inv = resolved;
                resolved
            };
            self.cells[row_start + col] = pack_cell(cell_glyph_id(cell), inv, false);
        }
    }

    fn row_text(&self, y: isize, left: isize, right: isize) -> String {
        if y < 0 || (y as usize) >= self.height {
            return String::new();
        }
        let x0 = left.max(0).min(self.width as isize) as usize;
        let x1 = right.max(0).min(self.width as isize) as usize;
        if x0 >= x1 {
            return String::new();
        }
        let row_start = (y as usize) * self.width;
        let gtbl = glyphs().read().unwrap();
        let mut out = String::with_capacity(x1 - x0);
        for col in x0..x1 {
            let cell = self.cells[row_start + col];
            out.push_str(&gtbl.glyphs[cell_glyph_id(cell) as usize]);
        }
        out
    }

    fn get_cell_raw(&self, x: usize, y: usize) -> Option<(String, u32, bool)> {
        if y >= self.height || x >= self.width {
            return None;
        }
        let cell = self.cells[y * self.width + x];
        let gtbl = glyphs().read().unwrap();
        Some((
            gtbl.glyphs[cell_glyph_id(cell) as usize].clone(),
            cell_style_id(cell),
            cell_is_cont(cell),
        ))
    }

    fn get_row_raw(&self, y: usize) -> Vec<(String, u32, bool)> {
        if y >= self.height {
            return Vec::new();
        }
        let row_start = y * self.width;
        let gtbl = glyphs().read().unwrap();
        let mut out = Vec::with_capacity(self.width);
        for col in 0..self.width {
            let cell = self.cells[row_start + col];
            out.push((
                gtbl.glyphs[cell_glyph_id(cell) as usize].clone(),
                cell_style_id(cell),
                cell_is_cont(cell),
            ));
        }
        out
    }

    /// Write one raw cell while keeping the row's wide-glyph invariant.
    ///
    /// `Canvas.restyle` drives this for style-only rewrites: rewriting an existing
    /// cell with the same glyph keeps its continuation span untouched. Writing a
    /// different glyph clears every wide glyph the write would split and gives a
    /// wide glyph its continuation cells; a continuation write keeps an existing
    /// continuation in place and only attaches to a wide leader that already covers
    /// the column.
    fn set_cell_raw(
        &mut self,
        py: Python<'_>,
        x: usize,
        y: usize,
        glyph: &str,
        style_id: u32,
        continuation: bool,
    ) {
        if y >= self.height || x >= self.width {
            return;
        }
        let row_start = y * self.width;
        let idx = row_start + x;
        let new_gid = intern_glyph(glyph);
        if continuation {
            if cell_is_cont(self.cells[idx]) {
                self.cells[idx] = pack_cell(new_gid, style_id, true);
                return;
            }
            if self.glyph_span_at(row_start, x).is_some() {
                self.clear_glyph_at(row_start, x);
            }
            let attached = self.wide_lead_covers(py, row_start, x);
            let gid = if !attached && text_display_width(py, glyph) > 1 {
                // With no wide leader to attach to the cell stays an ordinary one,
                // which cannot hold a wide glyph: without its continuation cells the
                // row would keep a torn half of it.
                GLYPH_EMPTY
            } else {
                new_gid
            };
            self.cells[idx] = pack_cell(gid, style_id, attached);
            return;
        }
        let old = self.cells[idx];
        if !cell_is_cont(old) && cell_glyph_id(old) == new_gid {
            // A style-only rewrite of the cell already there: keep its glyph and,
            // when it is a wide leader, its continuation cells as they are.
            self.cells[idx] = pack_cell(new_gid, style_id, false);
            return;
        }
        let width = text_display_width(py, glyph).max(1);
        if width > 1 && x + width > self.width {
            // A wide glyph that does not fit is not placed, matching set_cell.
            return;
        }
        self.clear_overlapping_glyphs(row_start, x, width);
        self.cells[idx] = pack_cell(new_gid, style_id, false);
        if width > 1 {
            for offset in 1..width {
                self.cells[row_start + x + offset] = pack_cell(GLYPH_EMPTY, style_id, true);
            }
        }
    }

    fn dump(&self) -> Vec<Vec<(String, u32, bool)>> {
        let gtbl = glyphs().read().unwrap();
        let mut rows = Vec::with_capacity(self.height);
        for y in 0..self.height {
            let row_start = y * self.width;
            let mut row = Vec::with_capacity(self.width);
            for col in 0..self.width {
                let cell = self.cells[row_start + col];
                row.push((
                    gtbl.glyphs[cell_glyph_id(cell) as usize].clone(),
                    cell_style_id(cell),
                    cell_is_cont(cell),
                ));
            }
            rows.push(row);
        }
        rows
    }
}

#[pyfunction]
#[pyo3(signature = (current, previous=None, depth=16777216))]
fn render_diff(current: &RustCanvas, previous: Option<&RustCanvas>, depth: u32) -> (String, bool) {
    let w = current.width;
    let h = current.height;
    let full = match previous {
        None => true,
        Some(prev) => prev.width != w || prev.height != h,
    };

    let mut out = String::with_capacity(if full { w * h * 2 } else { 1024 });
    let mut painted = false;
    if full {
        out.push_str("\x1b[2J");
        painted = true;
    }

    let stbl = styles().read().unwrap();
    let gtbl = glyphs().read().unwrap();

    for y in 0..h {
        let row_start = y * w;
        let row = &current.cells[row_start..row_start + w];
        let prev_row = if full {
            None
        } else {
            previous.map(|p| &p.cells[row_start..row_start + w])
        };

        if let Some(prev) = prev_row {
            if prev == row {
                continue;
            }
        }

        painted = true;

        let (start, end) = match prev_row {
            None => {
                if w == 0 {
                    let _ = write!(out, "\x1b[{};1H\x1b[0m", y + 1);
                    continue;
                }
                (0usize, w - 1)
            }
            Some(prev) => {
                let mut s = 0usize;
                while s < w && row[s] == prev[s] {
                    s += 1;
                }
                if s == w {
                    continue;
                }
                let mut e = w - 1;
                while e > s && row[e] == prev[e] {
                    e -= 1;
                }
                while s > 0 && (cell_is_cont(row[s]) || cell_is_cont(prev[s])) {
                    s -= 1;
                }
                while e + 1 < w && (cell_is_cont(row[e + 1]) || cell_is_cont(prev[e + 1])) {
                    e += 1;
                }
                (s, e)
            }
        };

        // Ensure start <= end
        if start > end {
            continue;
        }
        let _ = write!(out, "\x1b[{};{}H", y + 1, start + 1);
        let mut active_style: Option<u32> = None;
        let mut active_link: Option<&str> = None;
        for &cell in &row[start..=end] {
            if cell_is_cont(cell) {
                continue;
            }
            let sid = cell_style_id(cell);
            let entry = &stbl.entries[sid as usize];
            if active_style != Some(sid) {
                out.push_str(entry.sgr(depth));
                active_style = Some(sid);
            }
            let cell_link = entry.safe_link.as_deref();
            if cell_link != active_link {
                match cell_link {
                    Some(url) => {
                        let _ = write!(out, "\x1b]8;;{url}\x1b\\");
                    }
                    None => {
                        out.push_str("\x1b]8;;\x1b\\");
                    }
                }
                active_link = cell_link;
            }
            let glyph = &gtbl.glyphs[cell_glyph_id(cell) as usize];
            if glyph.is_empty() {
                out.push(' ');
            } else {
                out.push_str(glyph);
            }
        }
        if active_link.is_some() {
            out.push_str("\x1b]8;;\x1b\\");
        }
        out.push_str("\x1b[0m");
    }

    (out, painted)
}

/// Return whether `render_diff(current, previous)` repaints any cell inside `[x, x+cols) x [y, y+rows)`.
///
/// Mirrors `render_diff`'s per-row `[start, end]` bounds (including wide-glyph expansion) so
/// cell-bound inline image protocols (iTerm2 OSC 1337) know precisely when a painted row span
/// touched an image rectangle without materializing Python cells.
#[pyfunction]
#[pyo3(signature = (current, previous, x, y, cols, rows))]
fn rect_overlaps_diff(
    current: &RustCanvas,
    previous: Option<&RustCanvas>,
    x: usize,
    y: usize,
    cols: usize,
    rows: usize,
) -> bool {
    if cols == 0 || rows == 0 {
        return false;
    }
    let w = current.width;
    let h = current.height;
    let prev = match previous {
        None => return true,
        Some(p) if p.width != w || p.height != h => return true,
        Some(p) => p,
    };
    let x_end = x.saturating_add(cols).min(w);
    let y_end = y.saturating_add(rows).min(h);
    if x >= x_end || y >= y_end {
        return false;
    }
    for row_y in y..y_end {
        let row_start = row_y * w;
        let row = &current.cells[row_start..row_start + w];
        let prev_row = &prev.cells[row_start..row_start + w];
        if row == prev_row {
            continue;
        }
        let mut s = 0usize;
        while s < w && row[s] == prev_row[s] {
            s += 1;
        }
        if s == w {
            continue;
        }
        let mut e = w - 1;
        while e > s && row[e] == prev_row[e] {
            e -= 1;
        }
        while s > 0 && (cell_is_cont(row[s]) || cell_is_cont(prev_row[s])) {
            s -= 1;
        }
        while e + 1 < w && (cell_is_cont(row[e + 1]) || cell_is_cont(prev_row[e + 1])) {
            e += 1;
        }
        if s < x_end && e >= x {
            return true;
        }
    }
    false
}

#[pyfunction]
#[allow(clippy::type_complexity)]
fn get_style(
    style_id: u32,
) -> (
    Option<String>,
    Option<String>,
    bool,
    bool,
    bool,
    bool,
    bool,
    bool,
    Option<String>,
) {
    let tbl = styles().read().unwrap();
    let key = &tbl.entries[style_id as usize].key;
    (
        key.fg.clone(),
        key.bg.clone(),
        (key.flags & FLAG_BOLD) != 0,
        (key.flags & FLAG_ITALIC) != 0,
        (key.flags & FLAG_DIM) != 0,
        (key.flags & FLAG_STRIKE) != 0,
        (key.flags & FLAG_REVERSE) != 0,
        (key.flags & FLAG_UNDERLINE) != 0,
        key.link.clone(),
    )
}

#[pymodule]
fn _tui_core(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<RustCanvas>()?;
    m.add_function(wrap_pyfunction!(register_style, m)?)?;
    m.add_function(wrap_pyfunction!(get_style, m)?)?;
    m.add_function(wrap_pyfunction!(register_wcwidth, m)?)?;
    m.add_function(wrap_pyfunction!(render_diff, m)?)?;
    m.add_function(wrap_pyfunction!(rect_overlaps_diff, m)?)?;
    m.add_function(wrap_pyfunction!(image_render::render_image_halfblocks, m)?)?;
    m.add_function(wrap_pyfunction!(
        image_render::render_image_file_halfblocks,
        m
    )?)?;
    m.add_function(wrap_pyfunction!(
        image_render::prepare_terminal_image_png,
        m
    )?)?;
    m.add_function(wrap_pyfunction!(
        image_render::prepare_terminal_image_file_png,
        m
    )?)?;
    m.add_function(wrap_pyfunction!(image_render::crop_terminal_image_rows, m)?)?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn clear_and_copy_from_work() {
        let sid = register_style(
            Some("#ffffff".to_string()),
            Some("#112233".to_string()),
            false,
            false,
            false,
            false,
            false,
            false,
            None,
        );
        let mut src = RustCanvas::new(6, 3);
        src.clear(sid);
        let expected = pack_cell(GLYPH_SPACE, sid, false);
        assert!(src.cells.iter().all(|&c| c == expected));

        let mut dst = RustCanvas::new(6, 3);
        dst.copy_from(&src).unwrap();
        assert_eq!(dst.cells, src.cells);

        let mut wrong = RustCanvas::new(5, 3);
        assert!(wrong.copy_from(&src).is_err());
    }

    #[test]
    fn underline_and_osc8_link_render_diff() {
        let sid = register_style(
            None,
            None,
            false,
            false,
            false,
            false,
            false,
            true,
            Some("https://example.com\x1b]0;bad\x07".to_string()),
        );
        let (_, _, _, _, _, _, _, underline, link) = get_style(sid);
        assert!(underline);
        assert_eq!(link.as_deref(), Some("https://example.com\x1b]0;bad\x07"));
        let mut canvas = RustCanvas::new(2, 1);
        canvas.cells[0] = pack_cell(ascii_glyph_id(b'a'), sid, false);
        canvas.cells[1] = pack_cell(ascii_glyph_id(b'b'), 0, false);
        let (out, painted) = render_diff(&canvas, None, DEPTH_TRUECOLOR);
        assert!(painted);
        assert!(out.contains("\x1b[0;4m"));
        assert!(out.contains("\x1b]8;;https://example.com]0;bad\x1b\\a\x1b[0m\x1b]8;;\x1b\\b"));
        assert!(!out.contains('\x07'));
    }

    #[test]
    fn intern_glyph_read_fast_path_reuses_ids() {
        let a = intern_glyph("中");
        let b = intern_glyph("中");
        let c = intern_glyph_char('中');
        assert_eq!(a, b);
        assert_eq!(a, c);
        assert_eq!(intern_glyph(" "), GLYPH_SPACE);
        assert_eq!(intern_glyph(""), GLYPH_EMPTY);
        assert_eq!(intern_glyph("A"), ascii_glyph_id(b'A'));
    }

    #[test]
    fn blit_rect_and_self_preserve_cells_and_clip() {
        let mut src = RustCanvas::new(4, 3);
        let g_a = ascii_glyph_id(b'a');
        let g_b = ascii_glyph_id(b'b');
        let g_c = ascii_glyph_id(b'c');
        for x in 0..4 {
            src.cells[x] = pack_cell(g_a, 0, false);
            src.cells[4 + x] = pack_cell(g_b, 0, false);
            src.cells[8 + x] = pack_cell(g_c, 0, false);
        }
        let mut dst = RustCanvas::new(6, 4);
        dst.blit_rect(&src, 1, 1, 0, 0, Some(3), Some(2));
        assert_eq!(dst.row_text(0, 0, 6), "      ");
        assert_eq!(dst.row_text(1, 0, 6), " aaa  ");
        assert_eq!(dst.row_text(2, 0, 6), " bbb  ");
        assert_eq!(dst.row_text(3, 0, 6), "      ");

        // Overlapping self-blit downward must not clobber unread source rows.
        dst.blit_rect_self(1, 2, 1, 1, Some(3), Some(2));
        assert_eq!(dst.row_text(1, 0, 6), " aaa  ");
        assert_eq!(dst.row_text(2, 0, 6), " aaa  ");
        assert_eq!(dst.row_text(3, 0, 6), " bbb  ");
    }
}
