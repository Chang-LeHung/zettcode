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
        let d = (level - ri) * (level - ri) + (level - gi) * (level - gi) + (level - bi) * (level - bi);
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

fn encode_sgr(fg_rgb: Option<(u8, u8, u8)>, bg_rgb: Option<(u8, u8, u8)>, flags: u8, depth: u32) -> String {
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

#[derive(Clone, Hash, PartialEq, Eq)]
struct StyleKey {
    fg: Option<String>,
    bg: Option<String>,
    flags: u8,
}

struct StyleEntry {
    key: StyleKey,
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
        Self {
            key,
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
}

impl StyleTable {
    fn new() -> Self {
        let default_key = StyleKey {
            fg: None,
            bg: None,
            flags: 0,
        };
        let mut index = HashMap::new();
        index.insert(default_key.clone(), 0);
        Self {
            entries: vec![StyleEntry::new(default_key)],
            index,
            keep_bg: HashMap::new(),
            invert: HashMap::new(),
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
        };
        let resolved = self.intern(new_key);
        self.invert.insert(style_id, resolved);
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
            return if w < 0 { (true, 1) } else { (false, w as usize) };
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

#[pyfunction]
fn register_style(
    foreground: Option<String>,
    background: Option<String>,
    bold: bool,
    italic: bool,
    dim: bool,
    strike: bool,
    reverse: bool,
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
    let key = StyleKey {
        fg: foreground,
        bg: background,
        flags,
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
                let new_gid = {
                    let mut gtbl = glyphs().write().unwrap();
                    let mut combined = gtbl.glyphs[prev_gid as usize].clone();
                    combined.push(c);
                    gtbl.intern(&combined)
                };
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
            let code = c as u32;
            if (0x20..=0x7e).contains(&code) {
                ascii_glyph_id(code as u8)
            } else {
                let mut gtbl = glyphs().write().unwrap();
                gtbl.intern_char(c)
            }
        };
        self.cells[row_start + xu] = pack_cell(gid, resolved_sid, false);
        if width > 1 {
            let cont_cell = pack_cell(GLYPH_EMPTY, resolved_sid, true);
            for offset in 1..width {
                self.cells[row_start + xu + offset] = cont_cell;
            }
        }
        width
    }

    fn set_char_internal(&mut self, py: Python<'_>, x: isize, y: isize, c: char, style_id: u32) -> usize {
        let (replaced, width) = char_width_and_replacement(py, c);
        self.set_char_with_width(x, y, c, replaced, width, style_id)
    }

    fn fill_internal(&mut self, x: isize, y: isize, width: isize, height: isize, style_id: u32, character: &str) {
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
        let gid = if character == " " {
            GLYPH_SPACE
        } else if character.len() == 1 && (0x20..=0x7e).contains(&character.as_bytes()[0]) {
            ascii_glyph_id(character.as_bytes()[0])
        } else {
            let mut gtbl = glyphs().write().unwrap();
            gtbl.intern(character)
        };
        let packed = pack_cell(gid, style_id, false);
        for row in y0..y1 {
            let start = row * self.width + x0;
            let end = row * self.width + x1;
            self.cells[start..end].fill(packed);
        }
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

    #[pyo3(signature = (x, y, width, height, style_id, character=" "))]
    fn fill(&mut self, x: isize, y: isize, width: isize, height: isize, style_id: u32, character: &str) {
        self.fill_internal(x, y, width, height, style_id, character);
    }

    fn set_cell(&mut self, py: Python<'_>, x: isize, y: isize, character: &str, style_id: u32) -> usize {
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
        // Multi-char: match Python wcwidth (returns -1 for len != 1? No, wcwidth takes 1 char; treat as glyph width 1)
        if y < 0 || (y as usize) >= self.height || x < 0 || (x as usize) >= self.width {
            return 1;
        }
        let row_start = (y as usize) * self.width;
        let xu = x as usize;
        let existing_sid = cell_style_id(self.cells[row_start + xu]);
        let resolved_sid = keep_background(style_id, existing_sid);
        let gid = {
            let mut gtbl = glyphs().write().unwrap();
            gtbl.intern(character)
        };
        self.cells[row_start + xu] = pack_cell(gid, resolved_sid, false);
        1
    }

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
                if b < 0x20 || b > 0x7e {
                    simple = false;
                    break;
                }
            }
            if simple {
                let row_start = (y as usize) * self.width + (x as usize);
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
        for c in text.chars() {
            if c == '\r' || c == '\n' {
                break;
            }
            if c == '\t' {
                let col = x + (used as isize);
                let tab = tab_size.max(1) as isize;
                let rem = col.rem_euclid(tab);
                let spaces = ((tab - rem) as usize).min(limit_u.saturating_sub(used));
                self.fill_internal(x + (used as isize), y, spaces as isize, 1, style_id, " ");
                used += spaces;
                continue;
            }
            let (replaced, w) = char_width_and_replacement(py, c);
            if used + w > limit_u {
                break;
            }
            self.set_char_with_width(x + (used as isize), y, c, replaced, w, style_id);
            used += w;
        }
        used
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
        let mut tbl = styles().write().unwrap();
        for col in x0..x1 {
            let cell = self.cells[row_start + col];
            if cell_is_cont(cell) {
                continue;
            }
            let sid = cell_style_id(cell);
            let inv = tbl.invert_id(sid);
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

    fn set_cell_raw(&mut self, x: usize, y: usize, glyph: &str, style_id: u32, continuation: bool) {
        if y >= self.height || x >= self.width {
            return;
        }
        let gid = {
            let mut gtbl = glyphs().write().unwrap();
            gtbl.intern(glyph)
        };
        self.cells[y * self.width + x] = pack_cell(gid, style_id, continuation);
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
        for &cell in &row[start..=end] {
            if cell_is_cont(cell) {
                continue;
            }
            let sid = cell_style_id(cell);
            if active_style != Some(sid) {
                out.push_str(stbl.entries[sid as usize].sgr(depth));
                active_style = Some(sid);
            }
            let glyph = &gtbl.glyphs[cell_glyph_id(cell) as usize];
            if glyph.is_empty() {
                out.push(' ');
            } else {
                out.push_str(glyph);
            }
        }
        out.push_str("\x1b[0m");
    }

    (out, painted)
}

#[pyfunction]
fn get_style(style_id: u32) -> (Option<String>, Option<String>, bool, bool, bool, bool, bool) {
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
    )
}

#[pymodule]
fn _tui_core(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<RustCanvas>()?;
    m.add_function(wrap_pyfunction!(register_style, m)?)?;
    m.add_function(wrap_pyfunction!(get_style, m)?)?;
    m.add_function(wrap_pyfunction!(register_wcwidth, m)?)?;
    m.add_function(wrap_pyfunction!(render_diff, m)?)?;
    Ok(())
}
