//! Native session core: window/usage/context extraction and ledger scanning.
//!
//! Everything here is Python-independent except the small PyO3 boundary at the bottom. The parser
//! mirrors the Python storage validators conservatively: any line it cannot model exactly returns
//! `None`, so the caller falls back to the Python implementation with its exact error semantics.

use std::collections::{HashMap, HashSet};
use std::fmt;
use std::fs::File;
use std::io::{BufRead, BufReader, Read, Seek, SeekFrom};
use std::marker::PhantomData;
#[cfg(unix)]
use std::os::unix::fs::MetadataExt;
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex, OnceLock};
use std::time::{Instant, SystemTime, UNIX_EPOCH};

use memchr::{memchr, memmem};
use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyDict, PyList};
use rayon::prelude::*;
use serde::de::value::{MapAccessDeserializer, StringDeserializer};
use serde::de::{DeserializeSeed, Deserializer, MapAccess, SeqAccess, Visitor};
use serde::Deserialize;
use serde_json::value::RawValue;

const PARALLEL_THRESHOLD: usize = 512 * 1024;
const MAX_CACHE_ENTRIES: usize = 8;
const WINDOW_CHUNK: usize = 1024;
const MESSAGE_MARKS: [&[u8]; 2] = [b"\"kind\": \"message\"", b"\"kind\":\"message\""];
const UNKNOWN_MODEL: &str = "unknown";
/// Microseconds either side of the epoch up to which `f64` carries every microsecond without rounding across a
/// second boundary (`2^34` seconds, whose endpoints are exact whole seconds): `int(total_us / 1e6)` is integer
/// division there and nowhere beyond it.
const SAFE_TIMESTAMP_US: i64 = 17_179_869_184 * 1_000_000;

// -------------------------------------------------------------------------------------------------
// Date/time parsing (Python ISO-8601 subset, no external time crate)
// -------------------------------------------------------------------------------------------------

#[derive(Clone, Copy, PartialEq, Eq, Debug)]
enum TimeParse {
    /// Microseconds since the Unix epoch, in UTC.
    Ok(i64),
    /// Python rejects this value.
    Invalid,
    /// A form Python's `datetime.fromisoformat` accepts that this parser does not model.
    Unsupported,
}

fn parse_digits(bytes: &[u8]) -> Option<i64> {
    if bytes.is_empty() {
        return None;
    }
    let mut value: i64 = 0;
    for &b in bytes {
        if !b.is_ascii_digit() {
            return None;
        }
        value = value.checked_mul(10)?.checked_add((b - b'0') as i64)?;
    }
    Some(value)
}

fn is_leap_year(year: i64) -> bool {
    (year % 4 == 0 && year % 100 != 0) || year % 400 == 0
}

fn days_in_month(year: i64, month: i64) -> i64 {
    match month {
        1 | 3 | 5 | 7 | 8 | 10 | 12 => 31,
        4 | 6 | 9 | 11 => 30,
        2 => {
            if is_leap_year(year) {
                29
            } else {
                28
            }
        }
        _ => 0,
    }
}

/// Days since 1970-01-01 in the proleptic Gregorian calendar.
fn days_from_civil(year: i64, month: i64, day: i64) -> i64 {
    let y = if month <= 2 { year - 1 } else { year };
    let era = if y >= 0 { y } else { y - 399 } / 400;
    let yoe = y - era * 400;
    let mp = if month > 2 { month - 3 } else { month + 9 };
    let doy = (153 * mp + 2) / 5 + day - 1;
    let doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
    era * 146_097 + doe - 719_468
}

/// Parse a Python `fromisoformat`-style timestamp.
///
/// Only the canonical extended form the store writes — `YYYY-MM-DD[(T| )HH:MM:SS[.fff|.ffffff][Z|±HH:MM]]` — is
/// accepted as [`TimeParse::Ok`]. Every other spelling either Python parser might take — compact, basic and week
/// dates, short forms, another separator, hour 24, day 00 normalized through 24:00, other fractional lengths, comma
/// decimals, zero-digit fractions, whitespace before the zone, another time zone offset — is [`TimeParse::Unsupported`],
/// so the caller asks Python and that version decides: `datetime.fromisoformat` and pydantic's datetime validator
/// disagree with each other and across the Python versions this program runs on. Only a value that does not start
/// with a four-digit year — which no supported version accepts — is [`TimeParse::Invalid`], so the ledger scan can
/// skip such a row without handing the file to Python.
fn parse_iso_us(text: &str, require_zone: bool) -> TimeParse {
    let b = text.as_bytes();
    if b.len() < 4 || !b[0..4].iter().all(|c| c.is_ascii_digit()) {
        return TimeParse::Invalid;
    }
    if b.len() >= 8 && b[0..8].iter().all(|c| c.is_ascii_digit()) {
        // Compact `YYYYMMDD` (and compact forms with time) — newer Pythons accept them.
        return TimeParse::Unsupported;
    }
    if b.len() < 10 {
        // Short forms such as `YYYY-Www` and `YYYYWwwD` — newer Pythons accept them.
        return TimeParse::Unsupported;
    }
    if b[4] != b'-' {
        // Anything else after a four-digit year is a compact or otherwise exotic date form.
        return TimeParse::Unsupported;
    }
    if b[5] == b'W' || b[5] == b'w' {
        // ISO week dates (`YYYY-Www` and `YYYY-Www-D`) — newer Pythons accept them.
        return TimeParse::Unsupported;
    }
    if b[7] != b'-' {
        return TimeParse::Unsupported;
    }
    let Some(year) = parse_digits(&b[0..4]) else {
        return TimeParse::Unsupported;
    };
    let Some(month) = parse_digits(&b[5..7]) else {
        return TimeParse::Unsupported;
    };
    let Some(day) = parse_digits(&b[8..10]) else {
        return TimeParse::Unsupported;
    };
    if !(1..=9999).contains(&year) || !(1..=12).contains(&month) {
        // Newer Pythons normalize some out-of-range dates instead of rejecting them, so Python decides.
        return TimeParse::Unsupported;
    }
    if day < 1 || day > days_in_month(year, month) {
        return TimeParse::Unsupported;
    }
    let days = days_from_civil(year, month, day);
    let mut hour: i64 = 0;
    let mut minute: i64 = 0;
    let mut second: i64 = 0;
    let mut micros: i64 = 0;
    let mut has_zone = false;
    let mut offset_us: i64 = 0;

    if b.len() > 10 {
        // Only the separators pydantic accepts are modelled; `fromisoformat` takes any single character, so
        // another one is left to Python.
        if b[10] != b'T' && b[10] != b' ' {
            return TimeParse::Unsupported;
        }
        let mut pos = 11usize;
        // `HH:MM:SS` with both colons; `HH`, `HH:MM` or fractional minutes are left to Python.
        if b.len() < pos + 8 {
            return TimeParse::Unsupported;
        }
        if b[pos + 2] != b':' || b[pos + 5] != b':' {
            return TimeParse::Unsupported;
        }
        let Some(value) = parse_digits(&b[pos..pos + 2]) else {
            return TimeParse::Unsupported;
        };
        hour = value;
        let Some(value) = parse_digits(&b[pos + 3..pos + 5]) else {
            return TimeParse::Unsupported;
        };
        minute = value;
        let Some(value) = parse_digits(&b[pos + 6..pos + 8]) else {
            return TimeParse::Unsupported;
        };
        second = value;
        if hour == 24 {
            // ISO 8601 allows 24:00:00 and Python 3.14+ accepts it; older versions do not.
            return TimeParse::Unsupported;
        }
        if hour > 23 || minute > 59 || second > 59 {
            return TimeParse::Unsupported;
        }
        pos += 8;
        if pos < b.len() && (b[pos] == b'.' || b[pos] == b',') {
            if b[pos] == b',' {
                // A comma decimal mark is accepted by newer Pythons only.
                return TimeParse::Unsupported;
            }
            pos += 1;
            let start = pos;
            while pos < b.len() && b[pos].is_ascii_digit() {
                pos += 1;
            }
            let digits = pos - start;
            if digits != 3 && digits != 6 {
                // Python 3.10 takes exactly three or six digits; newer versions take any count, and a
                // zero-digit fraction before a zone is still accepted by several of them.
                return TimeParse::Unsupported;
            }
            let mut value = 0i64;
            for i in 0..6 {
                value *= 10;
                if i < digits {
                    value += (b[start + i] - b'0') as i64;
                }
            }
            micros = value;
        }
        if pos < b.len() {
            match b[pos] {
                b'Z' => {
                    has_zone = true;
                    pos += 1;
                }
                b'+' | b'-' => {
                    has_zone = true;
                    let sign = if b[pos] == b'-' { -1i64 } else { 1i64 };
                    pos += 1;
                    let rest = &b[pos..];
                    // Only `±HH:MM` is accepted by every Python version; other offset spellings are left to
                    // Python, which takes some of them depending on its version.
                    if rest.len() != 5 || rest[2] != b':' {
                        return TimeParse::Unsupported;
                    }
                    let (Some(hh), Some(mm)) =
                        (parse_digits(&rest[0..2]), parse_digits(&rest[3..5]))
                    else {
                        return TimeParse::Unsupported;
                    };
                    if hh > 23 {
                        return TimeParse::Unsupported;
                    }
                    if mm > 59 {
                        // Python normalizes an out-of-range offset minute; the newest versions reject it.
                        return TimeParse::Unsupported;
                    }
                    offset_us = sign * (hh * 3600 + mm * 60) * 1_000_000;
                    pos += 5;
                }
                _ => return TimeParse::Unsupported,
            }
            if pos != b.len() {
                return TimeParse::Unsupported;
            }
        }
    }

    if require_zone && !has_zone {
        return TimeParse::Unsupported;
    }
    let seconds = days * 86_400 + hour * 3600 + minute * 60 + second;
    let local_us = seconds * 1_000_000 + micros;
    TimeParse::Ok(local_us - offset_us)
}

// -------------------------------------------------------------------------------------------------
// Small JSON helper deserializers
// -------------------------------------------------------------------------------------------------

fn default_true() -> bool {
    true
}

#[derive(Clone, Copy)]
struct DateTimeUs(i64);

impl<'de> Deserialize<'de> for DateTimeUs {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        let text = String::deserialize(deserializer)?;
        match parse_iso_us(&text, true) {
            TimeParse::Ok(us) => Ok(DateTimeUs(us)),
            _ => Err(serde::de::Error::custom("invalid datetime")),
        }
    }
}

/// Walk a JSON value the native parser would otherwise skip, reading every string and number.
///
/// `serde`'s `IgnoredAny` skips a string without decoding it, so an unpaired surrogate escape or an
/// invalid UTF-8 byte inside a skipped value would pass the native parse while pydantic's JSON reader
/// refuses the whole document; reading the value with `deserialize_any` validates it exactly as serde's
/// typed readers do (UTF-8, surrogate pairing, number range, nesting limit).
///
/// `MARKS` additionally refuses a lone `{"__kcs_bytes__": ...}` marker anywhere inside it. Python's
/// stored-envelope decoder turns every such marker into bytes, and raises when it cannot decode it,
/// before pydantic sees the envelope — even under a field the model ignores — so inside a message
/// envelope a marker a full read rejects must hand the record back to Python. Outside the envelope
/// Python does not decode markers, so `CheckedValue` lets them through.
struct Checked<const MARKS: bool>;

fn drain_checked_map<'de, A: MapAccess<'de>, const MARKS: bool>(
    mut map: A,
) -> Result<(), A::Error> {
    let mut entries = 0usize;
    let mut only_marker = true;
    while let Some(key) = map.next_key::<String>()? {
        entries += 1;
        if key != "__kcs_bytes__" {
            only_marker = false;
        }
        let _: Checked<MARKS> = map.next_value()?;
    }
    // Python's dict keeps the last value for a repeated key, so repeated `__kcs_bytes__` keys still make
    // the single-key marker object it decodes to bytes.
    if MARKS && entries > 0 && only_marker {
        return Err(serde::de::Error::custom("bytes marker object"));
    }
    Ok(())
}

/// A skipped value that must not be or contain a bytes marker (used inside stored message envelopes).
type CheckedIgnored = Checked<true>;

/// A skipped value that is only validated as JSON (used for parts Python does not decode).
type CheckedValue = Checked<false>;

impl<'de, const MARKS: bool> Deserialize<'de> for Checked<MARKS> {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        struct CheckedVisitor<const MARKS: bool>;
        impl<'de, const MARKS: bool> Visitor<'de> for CheckedVisitor<MARKS> {
            type Value = Checked<MARKS>;
            fn expecting(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
                formatter.write_str("any JSON value")
            }
            fn visit_bool<E>(self, _value: bool) -> Result<Checked<MARKS>, E> {
                Ok(Checked)
            }
            fn visit_i64<E>(self, _value: i64) -> Result<Checked<MARKS>, E> {
                Ok(Checked)
            }
            fn visit_u64<E>(self, _value: u64) -> Result<Checked<MARKS>, E> {
                Ok(Checked)
            }
            fn visit_f64<E>(self, _value: f64) -> Result<Checked<MARKS>, E> {
                Ok(Checked)
            }
            fn visit_str<E>(self, _value: &str) -> Result<Checked<MARKS>, E> {
                Ok(Checked)
            }
            fn visit_borrowed_str<E>(self, _value: &str) -> Result<Checked<MARKS>, E> {
                Ok(Checked)
            }
            fn visit_string<E>(self, _value: String) -> Result<Checked<MARKS>, E> {
                Ok(Checked)
            }
            fn visit_unit<E>(self) -> Result<Checked<MARKS>, E> {
                Ok(Checked)
            }
            fn visit_none<E>(self) -> Result<Checked<MARKS>, E> {
                Ok(Checked)
            }
            fn visit_seq<A: SeqAccess<'de>>(self, mut seq: A) -> Result<Checked<MARKS>, A::Error> {
                while seq.next_element::<Checked<MARKS>>()?.is_some() {}
                Ok(Checked)
            }
            fn visit_map<A: MapAccess<'de>>(self, map: A) -> Result<Checked<MARKS>, A::Error> {
                drain_checked_map::<A, MARKS>(map)?;
                Ok(Checked)
            }
        }
        deserializer.deserialize_any(CheckedVisitor::<MARKS>)
    }
}

/// Validate a JSON object, skipping everything inside without allocating.
#[derive(Default)]
struct ObjectIgnored;

impl<'de> Deserialize<'de> for ObjectIgnored {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        struct ObjectVisitor;
        impl<'de> Visitor<'de> for ObjectVisitor {
            type Value = ObjectIgnored;
            fn expecting(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
                formatter.write_str("a JSON object")
            }
            fn visit_map<A: MapAccess<'de>>(self, mut map: A) -> Result<Self::Value, A::Error> {
                while map.next_entry::<String, CheckedIgnored>()?.is_some() {}
                Ok(ObjectIgnored)
            }
        }
        deserializer.deserialize_any(ObjectVisitor)
    }
}

/// A JSON object deserialized as `T`.
///
/// Serde's derive also reads a struct from a JSON array positionally, while pydantic and the stored record
/// models only ever accept an object; this wrapper asks for a map, so an array is refused instead of becoming
/// a half-filled record.
struct Object<T>(T);

impl<'de, T: Deserialize<'de>> Deserialize<'de> for Object<T> {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        struct ObjectVisitor<T>(PhantomData<T>);
        impl<'de, T: Deserialize<'de>> Visitor<'de> for ObjectVisitor<T> {
            type Value = Object<T>;
            fn expecting(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
                formatter.write_str("a JSON object")
            }
            fn visit_map<A: MapAccess<'de>>(self, map: A) -> Result<Object<T>, A::Error> {
                T::deserialize(MapAccessDeserializer::new(map)).map(Object)
            }
        }
        deserializer.deserialize_map(ObjectVisitor(PhantomData))
    }
}

fn option_object_field<'de, D: Deserializer<'de>, T: Deserialize<'de>>(
    deserializer: D,
) -> Result<Option<T>, D::Error> {
    struct OptionVisitor<T>(PhantomData<T>);
    impl<'de, T: Deserialize<'de>> Visitor<'de> for OptionVisitor<T> {
        type Value = Option<T>;
        fn expecting(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
            formatter.write_str("null or a JSON object")
        }
        fn visit_unit<E>(self) -> Result<Option<T>, E> {
            Ok(None)
        }
        fn visit_none<E>(self) -> Result<Option<T>, E> {
            Ok(None)
        }
        fn visit_map<A: MapAccess<'de>>(self, map: A) -> Result<Option<T>, A::Error> {
            T::deserialize(MapAccessDeserializer::new(map)).map(Some)
        }
    }
    deserializer.deserialize_any(OptionVisitor(PhantomData))
}

/// A JSON object deserialized as `T` that is not a lone `{"__kcs_bytes__": ...}` marker.
///
/// Python's stored-envelope decoder turns every single-key object with that name into bytes before
/// validation. The fields that use this wrapper all expect an object, so such a marker is always rejected on
/// the full read too; refusing it here keeps the native parse from accepting a record pydantic refuses.
struct NonMarkerObject<T>(T);

struct MarkerCheckingMap<A> {
    inner: A,
    first: Option<String>,
    only_marker: bool,
}

impl<'de, A: MapAccess<'de>> MapAccess<'de> for &mut MarkerCheckingMap<A> {
    type Error = A::Error;
    fn next_key_seed<K: DeserializeSeed<'de>>(
        &mut self,
        seed: K,
    ) -> Result<Option<K::Value>, A::Error> {
        if let Some(first) = self.first.take() {
            return seed
                .deserialize(StringDeserializer::<A::Error>::new(first))
                .map(Some);
        }
        if self.only_marker {
            // Only the rare object that began with the marker key pays for decoding its other keys as text;
            // it stays a marker candidate until a key other than `__kcs_bytes__` appears.
            return match self.inner.next_key::<String>()? {
                Some(key) => {
                    if key != "__kcs_bytes__" {
                        self.only_marker = false;
                    }
                    seed.deserialize(StringDeserializer::<A::Error>::new(key))
                        .map(Some)
                }
                None => Ok(None),
            };
        }
        self.inner.next_key_seed(seed)
    }
    fn next_value_seed<V: DeserializeSeed<'de>>(&mut self, seed: V) -> Result<V::Value, A::Error> {
        self.inner.next_value_seed(seed)
    }
    fn size_hint(&self) -> Option<usize> {
        self.inner
            .size_hint()
            .map(|remaining| remaining + usize::from(self.first.is_some()))
    }
}

impl<'de, T: Deserialize<'de>> Deserialize<'de> for NonMarkerObject<T> {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        struct NonMarkerVisitor<T>(PhantomData<T>);
        impl<'de, T: Deserialize<'de>> Visitor<'de> for NonMarkerVisitor<T> {
            type Value = NonMarkerObject<T>;
            fn expecting(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
                formatter.write_str("a JSON object")
            }
            fn visit_map<A: MapAccess<'de>>(
                self,
                mut map: A,
            ) -> Result<NonMarkerObject<T>, A::Error> {
                let first = map.next_key::<String>()?;
                let marker_candidate = first.as_deref() == Some("__kcs_bytes__");
                let mut entries = MarkerCheckingMap {
                    inner: map,
                    first,
                    only_marker: marker_candidate,
                };
                let value = T::deserialize(MapAccessDeserializer::new(&mut entries))?;
                if entries.only_marker && marker_candidate {
                    return Err(serde::de::Error::custom("bytes marker object"));
                }
                Ok(NonMarkerObject(value))
            }
        }
        deserializer.deserialize_map(NonMarkerVisitor(PhantomData))
    }
}

fn non_marker_object_field<'de, D: Deserializer<'de>, T: Deserialize<'de>>(
    deserializer: D,
) -> Result<T, D::Error> {
    NonMarkerObject::<T>::deserialize(deserializer).map(|object| object.0)
}

/// The `message` field of a record line.
///
/// When every envelope is structurally valid the first envelope's window entry count is kept, so window
/// selection does not parse the same line a second time. A valid JSON array whose envelope shape is not
/// modelled stays [`MessageField::Unchecked`]: Python's lazy reader accepts such a line off the active
/// window, and only a window selection that reaches it asks the full parser.
enum MessageField {
    Counted(usize),
    Unchecked,
}

impl<'de> Deserialize<'de> for MessageField {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        let raw: &'de RawValue = Deserialize::deserialize(deserializer)?;
        if !raw.get().trim_start().starts_with('[') {
            return Err(serde::de::Error::custom("a JSON array"));
        }
        match serde_json::from_str::<Envelopes>(raw.get()) {
            Ok(envelopes) => Ok(MessageField::Counted(envelopes.first_entries)),
            Err(_) => {
                // Validate the skipped strings and numbers exactly as the unmodelled array did before.
                serde_json::from_str::<CheckedValue>(raw.get())
                    .map_err(serde::de::Error::custom)?;
                Ok(MessageField::Unchecked)
            }
        }
    }
}

/// Python truthiness of a JSON value (`bool(value)` in Python).
struct Truthy(bool);

impl<'de> Deserialize<'de> for Truthy {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        struct TruthyVisitor;
        impl<'de> Visitor<'de> for TruthyVisitor {
            type Value = Truthy;
            fn expecting(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
                formatter.write_str("a JSON value")
            }
            fn visit_bool<E>(self, value: bool) -> Result<Truthy, E> {
                Ok(Truthy(value))
            }
            fn visit_i64<E>(self, value: i64) -> Result<Truthy, E> {
                Ok(Truthy(value != 0))
            }
            fn visit_u64<E>(self, value: u64) -> Result<Truthy, E> {
                Ok(Truthy(value != 0))
            }
            fn visit_f64<E>(self, value: f64) -> Result<Truthy, E> {
                Ok(Truthy(value != 0.0))
            }
            fn visit_str<E>(self, value: &str) -> Result<Truthy, E> {
                Ok(Truthy(!value.is_empty()))
            }
            fn visit_borrowed_str<E>(self, value: &str) -> Result<Truthy, E> {
                Ok(Truthy(!value.is_empty()))
            }
            fn visit_string<E>(self, value: String) -> Result<Truthy, E> {
                Ok(Truthy(!value.is_empty()))
            }
            fn visit_unit<E>(self) -> Result<Truthy, E> {
                Ok(Truthy(false))
            }
            fn visit_none<E>(self) -> Result<Truthy, E> {
                Ok(Truthy(false))
            }
            fn visit_seq<A: SeqAccess<'de>>(self, mut seq: A) -> Result<Truthy, A::Error> {
                let mut nonempty = false;
                while seq.next_element::<CheckedValue>()?.is_some() {
                    nonempty = true;
                }
                Ok(Truthy(nonempty))
            }
            fn visit_map<A: MapAccess<'de>>(self, mut map: A) -> Result<Truthy, A::Error> {
                let mut nonempty = false;
                while map.next_entry::<CheckedValue, CheckedValue>()?.is_some() {
                    nonempty = true;
                }
                Ok(Truthy(nonempty))
            }
        }
        deserializer.deserialize_any(TruthyVisitor)
    }
}

/// The stored `tags` object: only `side` and `watched` matter, each read with Python truthiness.
#[derive(Default)]
struct TagsStub {
    side: bool,
    watched: bool,
}

impl<'de> Deserialize<'de> for TagsStub {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        struct TagsVisitor;
        impl<'de> Visitor<'de> for TagsVisitor {
            type Value = TagsStub;
            fn expecting(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
                formatter.write_str("a JSON object")
            }
            fn visit_map<A: MapAccess<'de>>(self, mut map: A) -> Result<Self::Value, A::Error> {
                let mut tags = TagsStub::default();
                while let Some(key) = map.next_key::<String>()? {
                    match key.as_str() {
                        "side" => tags.side = map.next_value::<Truthy>()?.0,
                        "watched" => tags.watched = map.next_value::<Truthy>()?.0,
                        _ => {
                            let _: CheckedValue = map.next_value()?;
                        }
                    }
                }
                Ok(tags)
            }
        }
        deserializer.deserialize_any(TagsVisitor)
    }
}

/// `cache_reported` before the Python before-validator: only an actual bool survives; anything else
/// (missing, null, number, string) becomes `false`.
#[derive(Default)]
struct CacheReported(bool);

impl<'de> Deserialize<'de> for CacheReported {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        struct CacheReportedVisitor;
        impl<'de> Visitor<'de> for CacheReportedVisitor {
            type Value = CacheReported;
            fn expecting(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
                formatter.write_str("a JSON value")
            }
            fn visit_bool<E>(self, value: bool) -> Result<CacheReported, E> {
                Ok(CacheReported(value))
            }
            fn visit_i64<E>(self, _value: i64) -> Result<CacheReported, E> {
                Ok(CacheReported(false))
            }
            fn visit_u64<E>(self, _value: u64) -> Result<CacheReported, E> {
                Ok(CacheReported(false))
            }
            fn visit_f64<E>(self, _value: f64) -> Result<CacheReported, E> {
                Ok(CacheReported(false))
            }
            fn visit_str<E>(self, _value: &str) -> Result<CacheReported, E> {
                Ok(CacheReported(false))
            }
            fn visit_borrowed_str<E>(self, _value: &str) -> Result<CacheReported, E> {
                Ok(CacheReported(false))
            }
            fn visit_string<E>(self, _value: String) -> Result<CacheReported, E> {
                Ok(CacheReported(false))
            }
            fn visit_unit<E>(self) -> Result<CacheReported, E> {
                Ok(CacheReported(false))
            }
            fn visit_none<E>(self) -> Result<CacheReported, E> {
                Ok(CacheReported(false))
            }
            fn visit_seq<A: SeqAccess<'de>>(self, mut seq: A) -> Result<CacheReported, A::Error> {
                while seq.next_element::<CheckedValue>()?.is_some() {}
                Ok(CacheReported(false))
            }
            fn visit_map<A: MapAccess<'de>>(self, mut map: A) -> Result<CacheReported, A::Error> {
                while map.next_entry::<CheckedValue, CheckedValue>()?.is_some() {}
                Ok(CacheReported(false))
            }
        }
        deserializer.deserialize_any(CacheReportedVisitor)
    }
}

/// Validate a JSON value as a string and check a rule against it without retaining the string.
fn deserialize_rule<'de, D: Deserializer<'de>>(
    deserializer: D,
    rule: fn(&str) -> bool,
) -> Result<bool, D::Error> {
    struct RuleVisitor(fn(&str) -> bool);
    impl<'de> Visitor<'de> for RuleVisitor {
        type Value = bool;
        fn expecting(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
            formatter.write_str("a JSON value")
        }
        fn visit_bool<E>(self, _value: bool) -> Result<bool, E> {
            Ok(false)
        }
        fn visit_i64<E>(self, _value: i64) -> Result<bool, E> {
            Ok(false)
        }
        fn visit_u64<E>(self, _value: u64) -> Result<bool, E> {
            Ok(false)
        }
        fn visit_f64<E>(self, _value: f64) -> Result<bool, E> {
            Ok(false)
        }
        fn visit_str<E>(self, value: &str) -> Result<bool, E> {
            Ok((self.0)(value))
        }
        fn visit_borrowed_str<E>(self, value: &str) -> Result<bool, E> {
            Ok((self.0)(value))
        }
        fn visit_string<E>(self, value: String) -> Result<bool, E> {
            Ok((self.0)(&value))
        }
        fn visit_unit<E>(self) -> Result<bool, E> {
            Ok(false)
        }
        fn visit_none<E>(self) -> Result<bool, E> {
            Ok(false)
        }
        fn visit_seq<A: SeqAccess<'de>>(self, mut seq: A) -> Result<bool, A::Error> {
            while seq.next_element::<CheckedIgnored>()?.is_some() {}
            Ok(false)
        }
        fn visit_map<A: MapAccess<'de>>(self, map: A) -> Result<bool, A::Error> {
            drain_checked_map::<A, true>(map)?;
            Ok(false)
        }
    }
    deserializer.deserialize_any(RuleVisitor(rule))
}

fn is_any_str(_value: &str) -> bool {
    true
}

fn is_image_url(value: &str) -> bool {
    let trimmed = value.trim();
    !trimmed.is_empty()
        && (trimmed.starts_with("https://")
            || trimmed.starts_with("http://")
            || trimmed.starts_with("data:image/"))
}

fn is_image_media_type(value: &str) -> bool {
    let trimmed = value.trim();
    trimmed.len() >= 6 && trimmed.as_bytes()[..6].eq_ignore_ascii_case(b"image/")
}

fn is_image_detail(value: &str) -> bool {
    matches!(value, "auto" | "low" | "high")
}

fn is_server_tool_use(value: &str) -> bool {
    value == "server_tool_use"
}

/// True iff the value is a JSON string satisfying the rule (used for presence + type checks).
struct AnyStringCheck(bool);
impl<'de> Deserialize<'de> for AnyStringCheck {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        deserialize_rule(deserializer, is_any_str).map(AnyStringCheck)
    }
}

struct UrlCheck(bool);
impl<'de> Deserialize<'de> for UrlCheck {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        deserialize_rule(deserializer, is_image_url).map(UrlCheck)
    }
}

struct MediaTypeCheck(bool);
impl<'de> Deserialize<'de> for MediaTypeCheck {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        deserialize_rule(deserializer, is_image_media_type).map(MediaTypeCheck)
    }
}

struct DetailCheck(bool);
impl<'de> Deserialize<'de> for DetailCheck {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        deserialize_rule(deserializer, is_image_detail).map(DetailCheck)
    }
}

struct ServerToolUseCheck(bool);
impl<'de> Deserialize<'de> for ServerToolUseCheck {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        deserialize_rule(deserializer, is_server_tool_use).map(ServerToolUseCheck)
    }
}

/// `alt_text`: a string or null is valid; anything else is not.
struct AltTextField(bool);

impl<'de> Deserialize<'de> for AltTextField {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        struct AltVisitor;
        impl<'de> Visitor<'de> for AltVisitor {
            type Value = AltTextField;
            fn expecting(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
                formatter.write_str("a JSON value")
            }
            fn visit_str<E>(self, _value: &str) -> Result<AltTextField, E> {
                Ok(AltTextField(true))
            }
            fn visit_borrowed_str<E>(self, _value: &str) -> Result<AltTextField, E> {
                Ok(AltTextField(true))
            }
            fn visit_string<E>(self, _value: String) -> Result<AltTextField, E> {
                Ok(AltTextField(true))
            }
            fn visit_unit<E>(self) -> Result<AltTextField, E> {
                Ok(AltTextField(true))
            }
            fn visit_none<E>(self) -> Result<AltTextField, E> {
                Ok(AltTextField(true))
            }
            fn visit_bool<E>(self, _value: bool) -> Result<AltTextField, E> {
                Ok(AltTextField(false))
            }
            fn visit_i64<E>(self, _value: i64) -> Result<AltTextField, E> {
                Ok(AltTextField(false))
            }
            fn visit_u64<E>(self, _value: u64) -> Result<AltTextField, E> {
                Ok(AltTextField(false))
            }
            fn visit_f64<E>(self, _value: f64) -> Result<AltTextField, E> {
                Ok(AltTextField(false))
            }
            fn visit_seq<A: SeqAccess<'de>>(self, mut seq: A) -> Result<AltTextField, A::Error> {
                while seq.next_element::<CheckedIgnored>()?.is_some() {}
                Ok(AltTextField(false))
            }
            fn visit_map<A: MapAccess<'de>>(self, map: A) -> Result<AltTextField, A::Error> {
                drain_checked_map::<A, true>(map)?;
                Ok(AltTextField(false))
            }
        }
        deserializer.deserialize_any(AltVisitor)
    }
}

/// Whether a string is valid non-empty base64 as Python's `b64decode(..., validate=True)` accepts.
fn valid_base64_nonempty(value: &str) -> bool {
    let bytes = value.as_bytes();
    if bytes.is_empty() || bytes.len() % 4 != 0 {
        return false;
    }
    let mut padding = 0usize;
    let mut end = bytes.len();
    while end > 0 && bytes[end - 1] == b'=' {
        padding += 1;
        end -= 1;
    }
    if padding > 2 {
        return false;
    }
    let data = &bytes[..end];
    if data.is_empty() {
        return false;
    }
    if !data
        .iter()
        .all(|c| matches!(c, b'A'..=b'Z' | b'a'..=b'z' | b'0'..=b'9' | b'+' | b'/'))
    {
        return false;
    }
    let remainder = data.len() % 4;
    if remainder == 1 {
        return false;
    }
    if padding > 0 {
        remainder + padding == 4
    } else {
        remainder == 0
    }
}

struct B64Check(bool);

impl<'de> Deserialize<'de> for B64Check {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        struct B64Visitor;
        impl<'de> Visitor<'de> for B64Visitor {
            type Value = B64Check;
            fn expecting(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
                formatter.write_str("a JSON value")
            }
            fn visit_str<E>(self, value: &str) -> Result<B64Check, E> {
                Ok(B64Check(valid_base64_nonempty(value)))
            }
            fn visit_borrowed_str<E>(self, value: &str) -> Result<B64Check, E> {
                Ok(B64Check(valid_base64_nonempty(value)))
            }
            fn visit_string<E>(self, value: String) -> Result<B64Check, E> {
                Ok(B64Check(valid_base64_nonempty(&value)))
            }
            fn visit_bool<E>(self, _value: bool) -> Result<B64Check, E> {
                Ok(B64Check(false))
            }
            fn visit_i64<E>(self, _value: i64) -> Result<B64Check, E> {
                Ok(B64Check(false))
            }
            fn visit_u64<E>(self, _value: u64) -> Result<B64Check, E> {
                Ok(B64Check(false))
            }
            fn visit_f64<E>(self, _value: f64) -> Result<B64Check, E> {
                Ok(B64Check(false))
            }
            fn visit_unit<E>(self) -> Result<B64Check, E> {
                Ok(B64Check(false))
            }
            fn visit_none<E>(self) -> Result<B64Check, E> {
                Ok(B64Check(false))
            }
            fn visit_seq<A: SeqAccess<'de>>(self, mut seq: A) -> Result<B64Check, A::Error> {
                while seq.next_element::<CheckedIgnored>()?.is_some() {}
                Ok(B64Check(false))
            }
            fn visit_map<A: MapAccess<'de>>(self, map: A) -> Result<B64Check, A::Error> {
                drain_checked_map::<A, true>(map)?;
                Ok(B64Check(false))
            }
        }
        deserializer.deserialize_any(B64Visitor)
    }
}

/// A `{"__kcs_bytes__": "<base64>"}` marker, as Python's object_hook decodes it.
struct MarkerCheck(bool);

impl<'de> Deserialize<'de> for MarkerCheck {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        struct MarkerVisitor;
        impl<'de> Visitor<'de> for MarkerVisitor {
            type Value = MarkerCheck;
            fn expecting(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
                formatter.write_str("a JSON object")
            }
            fn visit_map<A: MapAccess<'de>>(self, mut map: A) -> Result<MarkerCheck, A::Error> {
                let mut entries = 0usize;
                let mut ok = false;
                while let Some(key) = map.next_key::<String>()? {
                    entries += 1;
                    if key == "__kcs_bytes__" {
                        ok = map.next_value::<B64Check>()?.0;
                    } else {
                        let _: CheckedIgnored = map.next_value()?;
                    }
                }
                Ok(MarkerCheck(entries == 1 && ok))
            }
        }
        deserializer.deserialize_any(MarkerVisitor)
    }
}

fn check_bytes_marker(raw: &str) -> bool {
    if !raw.trim_start().starts_with('{') {
        return false;
    }
    serde_json::from_str::<MarkerCheck>(raw)
        .map(|marker| marker.0)
        .unwrap_or(false)
}

/// Validate a source object of `ImageContent` (`ImageUrlSource | ImageBytesSource`).
struct SourceCheck(bool);

impl<'de> Deserialize<'de> for SourceCheck {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        struct SourceVisitor;
        impl<'de> Visitor<'de> for SourceVisitor {
            type Value = SourceCheck;
            fn expecting(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
                formatter.write_str("a JSON value")
            }
            fn visit_map<A: MapAccess<'de>>(self, mut map: A) -> Result<SourceCheck, A::Error> {
                let mut url: Option<bool> = None;
                let mut data: Option<bool> = None;
                let mut media: Option<bool> = None;
                while let Some(key) = map.next_key::<String>()? {
                    match key.as_str() {
                        "url" => url = Some(map.next_value::<UrlCheck>()?.0),
                        "data" => {
                            let raw: &'de RawValue = map.next_value()?;
                            let token = raw.get().trim_start();
                            if token.starts_with('{') || token.starts_with('[') {
                                if token.starts_with('{') && check_bytes_marker(raw.get()) {
                                    data = Some(true);
                                } else {
                                    return Err(serde::de::Error::custom("unmodelled bytes data"));
                                }
                            } else {
                                data = Some(false);
                            }
                        }
                        "media_type" => media = Some(map.next_value::<MediaTypeCheck>()?.0),
                        _ => {
                            let _: CheckedIgnored = map.next_value()?;
                        }
                    }
                }
                let url_ok = url.unwrap_or(false);
                let bytes_ok = data.unwrap_or(false) && media.unwrap_or(false);
                Ok(SourceCheck(url_ok || bytes_ok))
            }
            fn visit_bool<E>(self, _value: bool) -> Result<SourceCheck, E> {
                Ok(SourceCheck(false))
            }
            fn visit_i64<E>(self, _value: i64) -> Result<SourceCheck, E> {
                Ok(SourceCheck(false))
            }
            fn visit_u64<E>(self, _value: u64) -> Result<SourceCheck, E> {
                Ok(SourceCheck(false))
            }
            fn visit_f64<E>(self, _value: f64) -> Result<SourceCheck, E> {
                Ok(SourceCheck(false))
            }
            fn visit_str<E>(self, _value: &str) -> Result<SourceCheck, E> {
                Ok(SourceCheck(false))
            }
            fn visit_borrowed_str<E>(self, _value: &str) -> Result<SourceCheck, E> {
                Ok(SourceCheck(false))
            }
            fn visit_string<E>(self, _value: String) -> Result<SourceCheck, E> {
                Ok(SourceCheck(false))
            }
            fn visit_unit<E>(self) -> Result<SourceCheck, E> {
                Ok(SourceCheck(false))
            }
            fn visit_none<E>(self) -> Result<SourceCheck, E> {
                Ok(SourceCheck(false))
            }
            fn visit_seq<A: SeqAccess<'de>>(self, mut seq: A) -> Result<SourceCheck, A::Error> {
                while seq.next_element::<CheckedIgnored>()?.is_some() {}
                Ok(SourceCheck(false))
            }
        }
        deserializer.deserialize_any(SourceVisitor)
    }
}

/// One part of a `UserContent` list: `TextContent | ImageContent`.
struct ContentPart;

impl<'de> Deserialize<'de> for ContentPart {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        struct PartVisitor;
        impl<'de> Visitor<'de> for PartVisitor {
            type Value = ContentPart;
            fn expecting(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
                formatter.write_str("a content part object")
            }
            fn visit_map<A: MapAccess<'de>>(self, mut map: A) -> Result<ContentPart, A::Error> {
                let mut text: Option<bool> = None;
                let mut source: Option<bool> = None;
                let mut detail: Option<bool> = None;
                let mut alt: Option<bool> = None;
                while let Some(key) = map.next_key::<String>()? {
                    match key.as_str() {
                        "text" => text = Some(map.next_value::<AnyStringCheck>()?.0),
                        "source" => {
                            let checked: NonMarkerObject<SourceCheck> = map.next_value()?;
                            source = Some((checked.0).0);
                        }
                        "detail" => detail = Some(map.next_value::<DetailCheck>()?.0),
                        "alt_text" => alt = Some(map.next_value::<AltTextField>()?.0),
                        _ => {
                            let _: CheckedIgnored = map.next_value()?;
                        }
                    }
                }
                let text_ok = text.unwrap_or(false);
                let source_ok = source.unwrap_or(false);
                let detail_ok = detail.unwrap_or(true);
                let alt_ok = alt.unwrap_or(true);
                if text_ok || (source_ok && detail_ok && alt_ok) {
                    Ok(ContentPart)
                } else {
                    Err(serde::de::Error::custom("invalid content part"))
                }
            }
        }
        deserializer.deserialize_any(PartVisitor)
    }
}

#[derive(Default)]
enum ContentField {
    #[default]
    Missing,
    Str(bool),
    Parts,
}

impl<'de> Deserialize<'de> for ContentField {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        struct ContentVisitor;
        impl<'de> Visitor<'de> for ContentVisitor {
            type Value = ContentField;
            fn expecting(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
                formatter.write_str("a string or a list of content parts")
            }
            fn visit_str<E>(self, value: &str) -> Result<ContentField, E> {
                Ok(ContentField::Str(!value.is_empty()))
            }
            fn visit_borrowed_str<E>(self, value: &str) -> Result<ContentField, E> {
                Ok(ContentField::Str(!value.is_empty()))
            }
            fn visit_string<E>(self, value: String) -> Result<ContentField, E> {
                Ok(ContentField::Str(!value.is_empty()))
            }
            fn visit_seq<A: SeqAccess<'de>>(self, mut seq: A) -> Result<ContentField, A::Error> {
                while seq.next_element::<ContentPart>()?.is_some() {}
                Ok(ContentField::Parts)
            }
        }
        deserializer.deserialize_any(ContentVisitor)
    }
}

#[derive(Deserialize, Default)]
#[serde(deny_unknown_fields)]
#[allow(dead_code)]
struct ToolCallInfo {
    #[serde(default)]
    id: Option<String>,
    #[serde(default)]
    name: Option<String>,
    #[serde(default, deserialize_with = "non_marker_object_field")]
    arguments: ObjectIgnored,
    #[serde(default)]
    error: Option<String>,
}

#[derive(Default)]
struct ToolCallsField(usize);

impl<'de> Deserialize<'de> for ToolCallsField {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        struct CallsVisitor;
        impl<'de> Visitor<'de> for CallsVisitor {
            type Value = ToolCallsField;
            fn expecting(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
                formatter.write_str("a list of tool calls")
            }
            fn visit_seq<A: SeqAccess<'de>>(self, mut seq: A) -> Result<ToolCallsField, A::Error> {
                let mut count = 0usize;
                while let Some(item) = seq.next_element::<Object<ToolCallInfo>>()? {
                    let info = item.0;
                    if info.id.is_none() || info.name.is_none() {
                        return Err(serde::de::Error::custom("tool call fields"));
                    }
                    count += 1;
                }
                Ok(ToolCallsField(count))
            }
        }
        deserializer.deserialize_any(CallsVisitor)
    }
}

/// One `replay_blocks` entry: whether it names a valid `server_tool_use` call.
struct ReplayBlockInfo(bool);

impl<'de> Deserialize<'de> for ReplayBlockInfo {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        struct BlockVisitor;
        impl<'de> Visitor<'de> for BlockVisitor {
            type Value = ReplayBlockInfo;
            fn expecting(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
                formatter.write_str("a replay block object")
            }
            fn visit_map<A: MapAccess<'de>>(self, mut map: A) -> Result<ReplayBlockInfo, A::Error> {
                let mut kind: Option<bool> = None;
                let mut id: Option<bool> = None;
                let mut name: Option<bool> = None;
                while let Some(key) = map.next_key::<String>()? {
                    match key.as_str() {
                        "type" => kind = Some(map.next_value::<ServerToolUseCheck>()?.0),
                        "id" => id = Some(map.next_value::<AnyStringCheck>()?.0),
                        "name" => name = Some(map.next_value::<AnyStringCheck>()?.0),
                        _ => {
                            let _: CheckedIgnored = map.next_value()?;
                        }
                    }
                }
                Ok(ReplayBlockInfo(
                    kind.unwrap_or(false) && id.unwrap_or(false) && name.unwrap_or(false),
                ))
            }
        }
        deserializer.deserialize_any(BlockVisitor)
    }
}

#[derive(Default)]
struct ReplayBlocksField(usize);

impl<'de> Deserialize<'de> for ReplayBlocksField {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        struct BlocksVisitor;
        impl<'de> Visitor<'de> for BlocksVisitor {
            type Value = ReplayBlocksField;
            fn expecting(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
                formatter.write_str("a list of replay blocks")
            }
            fn visit_seq<A: SeqAccess<'de>>(
                self,
                mut seq: A,
            ) -> Result<ReplayBlocksField, A::Error> {
                let mut count = 0usize;
                while let Some(block) = seq.next_element::<NonMarkerObject<ReplayBlockInfo>>()? {
                    if (block.0).0 {
                        count += 1;
                    }
                }
                Ok(ReplayBlocksField(count))
            }
        }
        deserializer.deserialize_any(BlocksVisitor)
    }
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
#[allow(dead_code)]
struct StopInfoField {
    reason: String,
    #[serde(default)]
    raw: Option<String>,
    #[serde(default)]
    category: Option<String>,
    #[serde(default)]
    message: Option<String>,
    #[serde(default)]
    recommended_model: Option<String>,
    #[serde(default, deserialize_with = "non_marker_object_field")]
    detail: ObjectIgnored,
}

impl StopInfoField {
    fn validate(&self) -> bool {
        matches!(
            self.reason.as_str(),
            "end_turn"
                | "tool_use"
                | "max_output"
                | "context_full"
                | "refusal"
                | "paused"
                | "interrupted"
                | "other"
        )
    }

    fn stopped(&self) -> bool {
        !matches!(self.reason.as_str(), "end_turn" | "tool_use")
    }
}

#[derive(Deserialize, Default)]
#[serde(deny_unknown_fields)]
#[allow(dead_code)]
struct MessageData {
    #[serde(default)]
    content: ContentField,
    #[serde(default)]
    reasoning: Option<String>,
    #[serde(default)]
    tool_calls: ToolCallsField,
    #[serde(default)]
    replay_blocks: ReplayBlocksField,
    #[serde(default, deserialize_with = "option_object_field")]
    stop: Option<StopInfoField>,
    #[serde(default)]
    provider: Option<String>,
    #[serde(default)]
    model: Option<String>,
    #[serde(default, deserialize_with = "non_marker_object_field")]
    attributes: ObjectIgnored,
    #[serde(default = "default_true")]
    persist: bool,
    #[serde(default = "default_true")]
    include_in_messages: bool,
    #[serde(default)]
    tool_call_id: Option<String>,
    #[serde(default)]
    name: Option<String>,
    #[serde(default = "default_true")]
    success: bool,
}

/// The number of replay entries one message adds, validating the parts `entries_added_by` reads.
fn message_entries(kind: i64, data: &MessageData) -> Result<usize, &'static str> {
    match kind {
        1 | 6 => {
            if matches!(data.content, ContentField::Str(_)) {
                Ok(0)
            } else {
                Err("content")
            }
        }
        2 | 5 => match data.content {
            ContentField::Str(_) | ContentField::Parts => Ok(1),
            _ => Err("content"),
        },
        4 => {
            if !matches!(data.content, ContentField::Str(_) | ContentField::Parts) {
                return Err("content");
            }
            if data.tool_call_id.is_none() || data.name.is_none() {
                return Err("tool fields");
            }
            Ok(0)
        }
        3 => {
            let content = match data.content {
                ContentField::Missing => false,
                ContentField::Str(truthy) => truthy,
                _ => return Err("content"),
            };
            let reasoning = data
                .reasoning
                .as_deref()
                .map(|value| !value.is_empty())
                .unwrap_or(false);
            let stopped = match &data.stop {
                Some(stop) => {
                    if !stop.validate() {
                        return Err("stop");
                    }
                    stop.stopped()
                }
                None => false,
            };
            Ok(usize::from(content)
                + usize::from(reasoning)
                + data.tool_calls.0
                + data.replay_blocks.0
                + usize::from(stopped))
        }
        _ => Err("kind"),
    }
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct EnvelopeInfo {
    kind: i64,
    #[serde(deserialize_with = "non_marker_object_field")]
    data: MessageData,
}

/// The `message` array of a window line: validate every envelope, remember the first entry count.
struct Envelopes {
    first_entries: usize,
}

impl<'de> Deserialize<'de> for Envelopes {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        struct EnvelopesVisitor;
        impl<'de> Visitor<'de> for EnvelopesVisitor {
            type Value = Envelopes;
            fn expecting(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
                formatter.write_str("a list of message envelopes")
            }
            fn visit_seq<A: SeqAccess<'de>>(self, mut seq: A) -> Result<Envelopes, A::Error> {
                let first: Object<EnvelopeInfo> = seq
                    .next_element()?
                    .ok_or_else(|| serde::de::Error::custom("empty message array"))?;
                let first = first.0;
                let first_entries =
                    message_entries(first.kind, &first.data).map_err(serde::de::Error::custom)?;
                while let Some(envelope) = seq.next_element::<Object<EnvelopeInfo>>()? {
                    let envelope = envelope.0;
                    message_entries(envelope.kind, &envelope.data)
                        .map_err(serde::de::Error::custom)?;
                }
                Ok(Envelopes { first_entries })
            }
        }
        deserializer.deserialize_any(EnvelopesVisitor)
    }
}

/// The `message` array of a compaction line: every envelope must decode to `CompactedMessage`.
struct CompactionEnvelopes;

impl<'de> Deserialize<'de> for CompactionEnvelopes {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        struct CompactionVisitor;
        impl<'de> Visitor<'de> for CompactionVisitor {
            type Value = CompactionEnvelopes;
            fn expecting(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
                formatter.write_str("a list of compacted messages")
            }
            fn visit_seq<A: SeqAccess<'de>>(
                self,
                mut seq: A,
            ) -> Result<CompactionEnvelopes, A::Error> {
                while let Some(envelope) = seq.next_element::<Object<EnvelopeInfo>>()? {
                    let envelope = envelope.0;
                    if envelope.kind != 5 {
                        return Err(serde::de::Error::custom("compaction message kind"));
                    }
                    message_entries(5, &envelope.data).map_err(serde::de::Error::custom)?;
                }
                Ok(CompactionEnvelopes)
            }
        }
        deserializer.deserialize_any(CompactionVisitor)
    }
}

#[derive(Deserialize)]
#[allow(dead_code)]
struct CompactionRaw {
    message: CompactionEnvelopes,
}

/// A message line parsed for window selection: only the message envelopes are touched.
#[derive(Deserialize)]
struct LineForWindow {
    message: Envelopes,
}

fn window_entries_of_line(line: &[u8]) -> Option<usize> {
    let parsed: Object<LineForWindow> = serde_json::from_slice(line).ok()?;
    Some(parsed.0.message.first_entries)
}

// -------------------------------------------------------------------------------------------------
// Session record stubs
// -------------------------------------------------------------------------------------------------

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
#[allow(dead_code)]
struct TimingRaw {
    started_at: DateTimeUs,
    completed_at: DateTimeUs,
    duration_ns: i64,
    #[serde(default)]
    reasoning_started_at: Option<DateTimeUs>,
    #[serde(default)]
    reasoning_completed_at: Option<DateTimeUs>,
    #[serde(default)]
    reasoning_duration_ns: Option<i64>,
    #[serde(default)]
    content_started_at: Option<DateTimeUs>,
    #[serde(default)]
    content_completed_at: Option<DateTimeUs>,
    #[serde(default)]
    content_duration_ns: Option<i64>,
}

struct TimingStub {
    duration_ns: i64,
    reasoning_started_us: Option<i64>,
    reasoning_completed_us: Option<i64>,
    content_started_us: Option<i64>,
    content_completed_us: Option<i64>,
}

fn check_span(
    start: Option<DateTimeUs>,
    complete: Option<DateTimeUs>,
    duration: Option<i64>,
) -> Option<()> {
    match (start, complete, duration) {
        (None, None, None) => Some(()),
        (Some(_), Some(_), Some(value)) if value >= 0 => Some(()),
        _ => None,
    }
}

impl TimingRaw {
    fn validate(&self) -> Option<TimingStub> {
        if self.duration_ns < 0 {
            return None;
        }
        check_span(
            self.reasoning_started_at,
            self.reasoning_completed_at,
            self.reasoning_duration_ns,
        )?;
        check_span(
            self.content_started_at,
            self.content_completed_at,
            self.content_duration_ns,
        )?;
        Some(TimingStub {
            duration_ns: self.duration_ns,
            reasoning_started_us: self.reasoning_started_at.map(|value| value.0),
            reasoning_completed_us: self.reasoning_completed_at.map(|value| value.0),
            content_started_us: self.content_started_at.map(|value| value.0),
            content_completed_us: self.content_completed_at.map(|value| value.0),
        })
    }
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
#[allow(dead_code)]
struct UsageRaw {
    #[serde(default)]
    input_tokens: i64,
    #[serde(default)]
    output_tokens: i64,
    #[serde(default)]
    cache_read_tokens: i64,
    #[serde(default)]
    cache_write_tokens: i64,
    #[serde(default)]
    reasoning_tokens: i64,
    #[serde(default)]
    cache_reported: CacheReported,
    #[serde(default)]
    ttft_any_ns: Option<i64>,
    #[serde(default)]
    ttft_content_ns: Option<i64>,
    #[serde(default)]
    first_chunk: Option<String>,
    #[serde(default)]
    first_content_chunk: Option<String>,
}

#[derive(Clone, Copy)]
struct UsageStub {
    input_tokens: i64,
    output_tokens: i64,
    cache_read_tokens: i64,
    cache_write_tokens: i64,
    reasoning_tokens: i64,
    cache_reported: bool,
    ttft_any_ns: Option<i64>,
}

impl UsageRaw {
    fn validate(&self) -> Option<UsageStub> {
        if self.input_tokens < 0
            || self.output_tokens < 0
            || self.cache_read_tokens < 0
            || self.cache_write_tokens < 0
            || self.reasoning_tokens < 0
        {
            return None;
        }
        if self.cache_read_tokens > self.input_tokens
            || self.cache_write_tokens > self.input_tokens
            || self.reasoning_tokens > self.output_tokens
        {
            return None;
        }
        if self.ttft_any_ns.is_some_and(|value| value < 0)
            || self.ttft_content_ns.is_some_and(|value| value < 0)
        {
            return None;
        }
        Some(UsageStub {
            input_tokens: self.input_tokens,
            output_tokens: self.output_tokens,
            cache_read_tokens: self.cache_read_tokens,
            cache_write_tokens: self.cache_write_tokens,
            reasoning_tokens: self.reasoning_tokens,
            cache_reported: self.cache_reported.0,
            ttft_any_ns: self.ttft_any_ns,
        })
    }
}

#[derive(Default)]
enum HeadIdPresence {
    #[default]
    Missing,
    Present(Option<String>),
}

impl<'de> Deserialize<'de> for HeadIdPresence {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        struct HeadVisitor;
        impl<'de> Visitor<'de> for HeadVisitor {
            type Value = HeadIdPresence;
            fn expecting(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
                formatter.write_str("null or a string")
            }
            fn visit_unit<E>(self) -> Result<HeadIdPresence, E> {
                Ok(HeadIdPresence::Present(None))
            }
            fn visit_none<E>(self) -> Result<HeadIdPresence, E> {
                Ok(HeadIdPresence::Present(None))
            }
            fn visit_str<E>(self, value: &str) -> Result<HeadIdPresence, E> {
                Ok(HeadIdPresence::Present(Some(value.to_string())))
            }
            fn visit_borrowed_str<E>(self, value: &str) -> Result<HeadIdPresence, E> {
                Ok(HeadIdPresence::Present(Some(value.to_string())))
            }
            fn visit_string<E>(self, value: String) -> Result<HeadIdPresence, E> {
                Ok(HeadIdPresence::Present(Some(value)))
            }
        }
        deserializer.deserialize_any(HeadVisitor)
    }
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
#[allow(dead_code)]
struct RawLine {
    #[serde(default)]
    kind: Option<String>,
    #[serde(default)]
    created_at: Option<DateTimeUs>,
    #[serde(default)]
    version: Option<i64>,
    #[serde(default)]
    session_id: Option<String>,
    #[serde(default)]
    parent_session_id: Option<String>,
    #[serde(default)]
    agent_name: Option<String>,
    #[serde(default)]
    is_fork: bool,
    #[serde(default)]
    id: Option<String>,
    #[serde(default)]
    parent: Option<String>,
    #[serde(default)]
    request_id: Option<String>,
    #[serde(default)]
    message: Option<MessageField>,
    #[serde(default, deserialize_with = "option_object_field")]
    timing: Option<TimingRaw>,
    #[serde(default, deserialize_with = "option_object_field")]
    usage: Option<UsageRaw>,
    #[serde(default)]
    metadata: ObjectIgnored,
    #[serde(default)]
    tags: TagsStub,
    #[serde(default)]
    head_id: HeadIdPresence,
}

struct MessageStub {
    id: String,
    parent: Option<String>,
    usage: Option<UsageStub>,
    timing: TimingStub,
    side: bool,
    watched: bool,
    entries: Option<usize>,
    start: usize,
    end: usize,
}

struct CompactionStub {
    id: String,
    parent: String,
    version: i64,
    start: usize,
    end: usize,
}

enum LineStub {
    Session,
    Message(MessageStub),
    Compaction(CompactionStub),
    Head(Option<String>),
}

fn make_stub(raw: RawLine, line: &[u8], start: usize, end: usize) -> Option<LineStub> {
    let _created_at = raw.created_at?;
    let kind = raw.kind.as_deref()?;
    match kind {
        "session" => {
            let _version = raw.version?;
            let _session_id = raw.session_id?;
            Some(LineStub::Session)
        }
        "message" => {
            let id = raw.id?;
            let _session_id = raw.session_id?;
            let _request_id = raw.request_id?;
            let entries = match raw.message? {
                MessageField::Counted(first_entries) => Some(first_entries),
                MessageField::Unchecked => None,
            };
            let timing = raw.timing?.validate()?;
            let usage = match raw.usage {
                Some(usage) => Some(usage.validate()?),
                None => None,
            };
            Some(LineStub::Message(MessageStub {
                id,
                parent: raw.parent,
                usage,
                timing,
                side: raw.tags.side,
                watched: raw.tags.watched,
                entries,
                start,
                end,
            }))
        }
        "compaction" => {
            let id = raw.id?;
            let parent = raw.parent?;
            let version = raw.version?;
            let _message = raw.message?;
            let _compaction: Object<CompactionRaw> = serde_json::from_slice(line).ok()?;
            Some(LineStub::Compaction(CompactionStub {
                id,
                parent,
                version,
                start,
                end,
            }))
        }
        "head" => match raw.head_id {
            HeadIdPresence::Present(head_id) => Some(LineStub::Head(head_id)),
            HeadIdPresence::Missing => None,
        },
        _ => None,
    }
}

fn parse_line_stub(line: &[u8], start: usize, end: usize) -> Option<LineStub> {
    let raw: Object<RawLine> = serde_json::from_slice(line).ok()?;
    make_stub(raw.0, line, start, end)
}

fn is_blank(line: &[u8]) -> bool {
    line.iter()
        .all(|byte| matches!(byte, b' ' | b'\t' | b'\n' | b'\r' | 0x0b | 0x0c))
}

fn parse_chunk(data: &[u8], start: usize, end: usize) -> Option<Vec<LineStub>> {
    let mut out = Vec::new();
    let mut pos = start;
    while pos < end {
        match memchr(b'\n', &data[pos..end]) {
            Some(offset) => {
                let newline = pos + offset;
                let line = &data[pos..newline];
                if !is_blank(line) {
                    out.push(parse_line_stub(line, pos, newline)?);
                }
                pos = newline + 1;
            }
            None => {
                let line = &data[pos..end];
                if !is_blank(line) {
                    out.push(parse_line_stub(line, pos, end)?);
                }
                pos = end;
            }
        }
    }
    Some(out)
}

/// Split `data` into at most `workers` byte ranges that begin and end at line boundaries.
fn chunk_ranges(data: &[u8], workers: usize) -> Vec<(usize, usize)> {
    let workers = workers.max(1);
    if data.is_empty() || workers == 1 {
        return vec![(0, data.len())];
    }
    let mut ranges = Vec::new();
    let mut start = 0usize;
    for index in 1..workers {
        let target = data.len().saturating_mul(index) / workers;
        if target <= start {
            continue;
        }
        let Some(offset) = memchr(b'\n', &data[target..]) else {
            break;
        };
        let cut = target + offset + 1;
        if cut > start && cut < data.len() {
            ranges.push((start, cut));
            start = cut;
        }
    }
    if start < data.len() {
        ranges.push((start, data.len()));
    }
    if ranges.is_empty() {
        vec![(0, data.len())]
    } else {
        ranges
    }
}

// -------------------------------------------------------------------------------------------------
// Snapshot computation
// -------------------------------------------------------------------------------------------------

#[derive(Default, Clone, Copy)]
struct Timings {
    read_ms: f64,
    range_ms: f64,
    parse_ms: f64,
    combine_ms: f64,
    branch_ms: f64,
    usage_ms: f64,
    window_select_ms: f64,
    window_copy_ms: f64,
}

fn elapsed_ms(start: Instant) -> f64 {
    start.elapsed().as_secs_f64() * 1000.0
}

struct UsageOut {
    input_tokens: i64,
    output_tokens: i64,
    cache_read_tokens: i64,
    cache_write_tokens: i64,
    cache_reported: bool,
    reasoning_tokens: i64,
    seconds: f64,
    requests: i64,
    context_tokens: i64,
}

impl Default for UsageOut {
    fn default() -> Self {
        UsageOut {
            input_tokens: 0,
            output_tokens: 0,
            cache_read_tokens: 0,
            cache_write_tokens: 0,
            cache_reported: true,
            reasoning_tokens: 0,
            seconds: 0.0,
            requests: 0,
            context_tokens: 0,
        }
    }
}

struct Snapshot {
    window: Vec<u8>,
    context: Option<Vec<u8>>,
    usage: UsageOut,
    branch_len: usize,
    window_start: usize,
    window_lines: usize,
    total_lines: usize,
    timings: Timings,
}

/// `microseconds / 1_000_000` rounded once to the nearest `f64`.
///
/// Python's `timedelta.total_seconds()` is an exact integer division of the whole microsecond span by one
/// million; `(micros as f64) / 1e6` rounds the span to `f64` first and can differ in the last bit once the span
/// passes `2^53` microseconds (a few centuries apart).
fn micros_to_seconds(microseconds: i128) -> f64 {
    if microseconds == 0 {
        return 0.0;
    }
    let negative = microseconds < 0;
    let magnitude = microseconds.unsigned_abs();
    let quotient = magnitude / 1_000_000;
    let remainder = magnitude % 1_000_000;
    let value = if quotient == 0 {
        remainder as f64 / 1_000_000.0
    } else {
        let bits = 128 - quotient.leading_zeros();
        if bits <= 53 {
            let shift = 53 - bits;
            let mut units = (quotient << shift) + ((remainder << shift) / 1_000_000);
            let rest = (remainder << shift) % 1_000_000;
            if rest * 2 > 1_000_000 || (rest * 2 == 1_000_000 && units % 2 == 1) {
                units += 1;
            }
            (units as f64) * 2f64.powi(-(shift as i32))
        } else {
            let shift = bits - 53;
            let denominator = 1_000_000u128 << shift;
            let mut units = magnitude / denominator;
            let rest = magnitude % denominator;
            if rest * 2 > denominator || (rest * 2 == denominator && units % 2 == 1) {
                units += 1;
            }
            (units as f64) * 2f64.powi(shift as i32)
        }
    };
    if negative {
        -value
    } else {
        value
    }
}

fn generation_seconds(timing: &TimingStub, usage: &UsageStub) -> f64 {
    if let Some(ttft) = usage.ttft_any_ns {
        let delta = (timing.duration_ns as i128 - ttft as i128) as f64 / 1e9;
        if delta > 0.0 {
            delta
        } else {
            0.0
        }
    } else {
        let mut starts: Vec<i64> = Vec::with_capacity(2);
        if let Some(value) = timing.reasoning_started_us {
            starts.push(value);
        }
        if let Some(value) = timing.content_started_us {
            starts.push(value);
        }
        let mut ends: Vec<i64> = Vec::with_capacity(2);
        if let Some(value) = timing.reasoning_completed_us {
            ends.push(value);
        }
        if let Some(value) = timing.content_completed_us {
            ends.push(value);
        }
        if starts.is_empty() || ends.is_empty() {
            return 0.0;
        }
        let Some(&min_start) = starts.iter().min() else {
            return 0.0;
        };
        let Some(&max_end) = ends.iter().max() else {
            return 0.0;
        };
        let seconds = micros_to_seconds(max_end as i128 - min_start as i128);
        if seconds > 0.0 {
            seconds
        } else {
            0.0
        }
    }
}

fn parse_all(data: &[u8], timings: &mut Timings) -> Option<(Vec<LineStub>, usize)> {
    let range_start = Instant::now();
    let workers = std::thread::available_parallelism()
        .map(|count| count.get())
        .unwrap_or(1)
        .clamp(1, 16);
    let parallel = data.len() >= PARALLEL_THRESHOLD && workers > 1;
    let ranges = if parallel {
        chunk_ranges(data, workers)
    } else {
        vec![(0usize, data.len())]
    };
    timings.range_ms = elapsed_ms(range_start);

    let parse_start = Instant::now();
    let chunks: Vec<Option<Vec<LineStub>>> = if parallel {
        ranges
            .par_iter()
            .map(|&(start, end)| parse_chunk(data, start, end))
            .collect()
    } else {
        ranges
            .iter()
            .map(|&(start, end)| parse_chunk(data, start, end))
            .collect()
    };
    timings.parse_ms = elapsed_ms(parse_start);

    let combine_start = Instant::now();
    let mut stubs = Vec::new();
    for chunk in chunks {
        stubs.extend(chunk?);
    }
    timings.combine_ms = elapsed_ms(combine_start);
    let total_lines = stubs.len();
    Some((stubs, total_lines))
}

fn select_window(
    data: &[u8],
    messages: &[MessageStub],
    branch: &[usize],
    max_entries: usize,
    window_slack: usize,
) -> Option<usize> {
    let wanted = max_entries.saturating_add(window_slack);
    let mut seen: usize = 0;
    let parallel = data.len() >= PARALLEL_THRESHOLD;
    let mut end = branch.len();
    while end > 0 {
        let start = end.saturating_sub(WINDOW_CHUNK);
        let compute = |pos: usize| -> Option<usize> {
            let message = &messages[branch[pos]];
            if message.side && !message.watched {
                return Some(0);
            }
            match message.entries {
                Some(entries) => Some(entries),
                None => window_entries_of_line(&data[message.start..message.end]),
            }
        };
        let counts: Vec<Option<usize>> = if parallel {
            (start..end).into_par_iter().map(compute).collect()
        } else {
            (start..end).map(compute).collect()
        };
        for offset in (0..counts.len()).rev() {
            let pos = start + offset;
            let message = &messages[branch[pos]];
            if message.side && !message.watched {
                continue;
            }
            seen += counts[offset]?;
            if seen >= wanted {
                return Some(pos);
            }
        }
        end = start;
    }
    Some(0)
}

fn join_message_lines(data: &[u8], messages: &[MessageStub], indices: &[usize]) -> Vec<u8> {
    let mut total = 0usize;
    for &index in indices {
        let message = &messages[index];
        total += message.end - message.start;
    }
    if indices.len() > 1 {
        total += indices.len() - 1;
    }
    let mut out = Vec::with_capacity(total);
    for (position, &index) in indices.iter().enumerate() {
        if position > 0 {
            out.push(b'\n');
        }
        let message = &messages[index];
        out.extend_from_slice(&data[message.start..message.end]);
    }
    out
}

fn build_context(
    data: &[u8],
    messages: &[MessageStub],
    branch: &[usize],
    compactions: &[CompactionStub],
) -> Vec<u8> {
    let mut on_branch: HashSet<&str> = HashSet::with_capacity(branch.len());
    for &index in branch {
        on_branch.insert(messages[index].id.as_str());
    }
    let mut checkpoint: Option<&CompactionStub> = None;
    for compaction in compactions {
        if on_branch.contains(compaction.parent.as_str()) {
            match checkpoint {
                None => checkpoint = Some(compaction),
                Some(current) => {
                    if compaction.version > current.version {
                        checkpoint = Some(compaction);
                    }
                }
            }
        }
    }
    let mut out = Vec::new();
    match checkpoint {
        None => {
            for (position, &index) in branch.iter().enumerate() {
                if position > 0 {
                    out.push(b'\n');
                }
                let message = &messages[index];
                out.extend_from_slice(&data[message.start..message.end]);
            }
        }
        Some(selected) => {
            out.extend_from_slice(&data[selected.start..selected.end]);
            if let Some(position) = branch
                .iter()
                .position(|&index| messages[index].id == selected.parent)
            {
                for &index in &branch[position + 1..] {
                    out.push(b'\n');
                    let message = &messages[index];
                    out.extend_from_slice(&data[message.start..message.end]);
                }
            }
        }
    }
    out
}

fn build_snapshot(
    data: &[u8],
    max_entries: usize,
    window_slack: usize,
    with_context: bool,
) -> Option<Snapshot> {
    let mut timings = Timings::default();
    let (stubs, total_lines) = parse_all(data, &mut timings)?;

    let branch_start = Instant::now();
    let mut messages: Vec<MessageStub> = Vec::new();
    let mut compactions: Vec<CompactionStub> = Vec::new();
    let mut known_message_ids: HashSet<String> = HashSet::new();
    let mut head: Option<String> = None;
    for stub in stubs {
        match stub {
            LineStub::Session => {}
            LineStub::Message(message) => {
                known_message_ids.insert(message.id.clone());
                head = Some(message.id.clone());
                messages.push(message);
            }
            LineStub::Compaction(compaction) => compactions.push(compaction),
            LineStub::Head(head_id) => match head_id {
                Some(id) => {
                    if !known_message_ids.contains(&id) {
                        return None;
                    }
                    head = Some(id);
                }
                None => head = None,
            },
        }
    }
    let mut known: HashSet<&str> = HashSet::with_capacity(messages.len() + compactions.len());
    for message in &messages {
        known.insert(message.id.as_str());
    }
    for compaction in &compactions {
        known.insert(compaction.id.as_str());
    }
    for message in &messages {
        if let Some(parent) = &message.parent {
            if !known.contains(parent.as_str()) {
                return None;
            }
        }
    }
    for compaction in &compactions {
        if !known.contains(compaction.parent.as_str()) {
            return None;
        }
    }
    let mut by_id: HashMap<&str, usize> = HashMap::with_capacity(messages.len());
    for (index, message) in messages.iter().enumerate() {
        by_id.insert(message.id.as_str(), index);
    }
    let mut branch: Vec<usize> = Vec::new();
    let mut visited: HashSet<&str> = HashSet::new();
    let mut current = head.as_deref();
    while let Some(id) = current {
        if !visited.insert(id) {
            return None;
        }
        let Some(&index) = by_id.get(id) else {
            break;
        };
        branch.push(index);
        current = messages[index].parent.as_deref();
    }
    branch.reverse();
    timings.branch_ms = elapsed_ms(branch_start);

    let usage_start = Instant::now();
    let mut usage = UsageOut::default();
    for &index in &branch {
        let message = &messages[index];
        if let Some(line_usage) = &message.usage {
            usage.input_tokens = usage.input_tokens.checked_add(line_usage.input_tokens)?;
            usage.output_tokens = usage.output_tokens.checked_add(line_usage.output_tokens)?;
            usage.cache_read_tokens = usage
                .cache_read_tokens
                .checked_add(line_usage.cache_read_tokens)?;
            usage.cache_write_tokens = usage
                .cache_write_tokens
                .checked_add(line_usage.cache_write_tokens)?;
            usage.reasoning_tokens = usage
                .reasoning_tokens
                .checked_add(line_usage.reasoning_tokens)?;
            usage.requests = usage.requests.checked_add(1)?;
            usage.cache_reported = usage.cache_reported && line_usage.cache_reported;
            let seconds = generation_seconds(&message.timing, line_usage);
            usage.seconds += if seconds > 0.0 { seconds } else { 0.0 };
            if line_usage.input_tokens != 0 {
                usage.context_tokens = line_usage.input_tokens;
            }
        }
    }
    timings.usage_ms = elapsed_ms(usage_start);

    let select_start = Instant::now();
    let window_start = select_window(data, &messages, &branch, max_entries, window_slack)?;
    timings.window_select_ms = elapsed_ms(select_start);

    let copy_start = Instant::now();
    let window = join_message_lines(data, &messages, &branch[window_start..]);
    // A window load returns no context; only a context load joins the complete branch.
    let context = if with_context {
        Some(build_context(data, &messages, &branch, &compactions))
    } else {
        None
    };
    timings.window_copy_ms = elapsed_ms(copy_start);

    Some(Snapshot {
        window,
        context,
        usage,
        branch_len: branch.len(),
        window_start,
        window_lines: branch.len() - window_start,
        total_lines,
        timings,
    })
}

// -------------------------------------------------------------------------------------------------
// Process-level cache
// -------------------------------------------------------------------------------------------------

#[derive(Clone, PartialEq, Eq, Hash)]
struct CacheKey {
    path: PathBuf,
    max_entries: usize,
    window_slack: usize,
}

/// The identity of the file a cached snapshot was read from.
///
/// Length, modification time and a content sample catch a file rewritten in place; the Unix device, inode
/// and change time catch a replacement or any write whose timestamps were restored. Where the platform
/// exposes a creation time a replacement is usually seen by it too, but Windows' stable standard library
/// has no file index or change time, so a same-size change with restored timestamps and an unchanged
/// creation time outside the sampled head and tail can go unnoticed. A snapshot is only served when all
/// of these still match.
#[derive(Clone, PartialEq, Eq)]
struct FileIdentity {
    length: u64,
    modified_ns: i128,
    created_ns: Option<i128>,
    #[cfg(unix)]
    device: u64,
    #[cfg(unix)]
    inode: u64,
    #[cfg(unix)]
    changed_ns: i128,
}

fn system_time_ns(time: std::io::Result<SystemTime>) -> Option<i128> {
    let time = time.ok()?;
    Some(match time.duration_since(UNIX_EPOCH) {
        Ok(duration) => {
            duration.as_secs() as i128 * 1_000_000_000 + duration.subsec_nanos() as i128
        }
        Err(error) => {
            let duration = error.duration();
            -(duration.as_secs() as i128 * 1_000_000_000 + duration.subsec_nanos() as i128)
        }
    })
}

impl FileIdentity {
    fn of(metadata: &std::fs::Metadata) -> Self {
        FileIdentity {
            length: metadata.len(),
            modified_ns: system_time_ns(metadata.modified()).unwrap_or(0),
            created_ns: system_time_ns(metadata.created()),
            #[cfg(unix)]
            device: metadata.dev(),
            #[cfg(unix)]
            inode: metadata.ino(),
            #[cfg(unix)]
            changed_ns: metadata.ctime() as i128 * 1_000_000_000 + metadata.ctime_nsec() as i128,
        }
    }
}

/// Bytes taken from each end of a file to fingerprint the bytes a cached snapshot was read from.
const SAMPLE_BYTES: usize = 4096;

fn sample_of(data: &[u8]) -> Vec<u8> {
    let taken = data.len().min(SAMPLE_BYTES);
    let mut sample = Vec::with_capacity(taken + if data.len() > SAMPLE_BYTES { taken } else { 0 });
    sample.extend_from_slice(&data[..taken]);
    if data.len() > SAMPLE_BYTES {
        sample.extend_from_slice(&data[data.len() - taken..]);
    }
    sample
}

fn read_sample(file: &mut File, length: u64) -> Option<Vec<u8>> {
    let length = usize::try_from(length).ok()?;
    let taken = length.min(SAMPLE_BYTES);
    let mut sample = Vec::with_capacity(taken + if length > SAMPLE_BYTES { taken } else { 0 });
    file.seek(SeekFrom::Start(0)).ok()?;
    let mut head = vec![0u8; taken];
    file.read_exact(&mut head).ok()?;
    sample.extend_from_slice(&head);
    if length > SAMPLE_BYTES {
        file.seek(SeekFrom::Start((length - taken) as u64)).ok()?;
        let mut tail = vec![0u8; taken];
        file.read_exact(&mut tail).ok()?;
        sample.extend_from_slice(&tail);
    }
    Some(sample)
}

struct CachedSnapshot {
    identity: FileIdentity,
    sample: Vec<u8>,
    snapshot: Arc<Snapshot>,
}

fn cache() -> &'static Mutex<HashMap<CacheKey, CachedSnapshot>> {
    static CACHE: OnceLock<Mutex<HashMap<CacheKey, CachedSnapshot>>> = OnceLock::new();
    CACHE.get_or_init(|| Mutex::new(HashMap::new()))
}

fn cache_get(key: &CacheKey, identity: &FileIdentity, sample: &[u8]) -> Option<Arc<Snapshot>> {
    let guard = cache().lock().ok()?;
    let entry = guard.get(key)?;
    if entry.identity == *identity && entry.sample == sample {
        Some(entry.snapshot.clone())
    } else {
        None
    }
}

fn cache_put(key: CacheKey, identity: FileIdentity, sample: Vec<u8>, snapshot: Arc<Snapshot>) {
    if let Ok(mut guard) = cache().lock() {
        if guard.len() >= MAX_CACHE_ENTRIES {
            guard.clear();
        }
        guard.insert(
            key,
            CachedSnapshot {
                identity,
                sample,
                snapshot,
            },
        );
    }
}

fn compute_snapshot(
    path: &Path,
    max_entries: usize,
    window_slack: usize,
    with_context: bool,
) -> Option<(Arc<Snapshot>, bool)> {
    let read_start = Instant::now();
    if !std::fs::metadata(path).ok()?.file_type().is_file() {
        return None;
    }
    let mut file = File::open(path).ok()?;
    let metadata = file.metadata().ok()?;
    let identity = FileIdentity::of(&metadata);
    let key = CacheKey {
        path: path.to_path_buf(),
        max_entries,
        window_slack,
    };
    if let Some(sample) = read_sample(&mut file, identity.length) {
        if let Some(snapshot) = cache_get(&key, &identity, &sample) {
            if !with_context || snapshot.context.is_some() {
                // The path must still name the file whose bytes were fingerprinted before the hit is served.
                let after = std::fs::metadata(path).ok()?;
                if FileIdentity::of(&after) != identity {
                    return None;
                }
                return Some((snapshot, true));
            }
        }
    }
    file.seek(SeekFrom::Start(0)).ok()?;
    let capacity = usize::try_from(identity.length).ok()?;
    let mut data = Vec::new();
    data.try_reserve_exact(capacity).ok()?;
    // Read at most the recorded length: a file growing while it is read cannot grow the buffer past the
    // fallible reservation, and the identity check below rejects it in favour of Python.
    (&mut file)
        .take(identity.length)
        .read_to_end(&mut data)
        .ok()?;
    let read_ms = elapsed_ms(read_start);
    // Reading is bounded by the opened file, never a shared mapping: a concurrent truncation or replacement
    // invalidates the bytes and is handed to Python, whose reader copies the file the same safe way.
    let handle_after = file.metadata().ok()?;
    let path_after = std::fs::metadata(path).ok()?;
    if FileIdentity::of(&handle_after) != identity || FileIdentity::of(&path_after) != identity {
        return None;
    }
    let mut snapshot = build_snapshot(&data, max_entries, window_slack, with_context)?;
    snapshot.timings.read_ms = read_ms;
    let snapshot = Arc::new(snapshot);
    cache_put(key, identity, sample_of(&data), snapshot.clone());
    Some((snapshot, false))
}

// -------------------------------------------------------------------------------------------------
// Ledger scanning
// -------------------------------------------------------------------------------------------------

struct LedgerRow {
    request_id: String,
    created_at: String,
    timestamp: i64,
    model: String,
    input_tokens: u64,
    output_tokens: u64,
    cache_read_tokens: u64,
    reasoning_tokens: u64,
    cache_reported: bool,
    cache_write_tokens: u64,
    duration_ns: u64,
    reasoning_duration_ns: u64,
    ttft_ns: u64,
}

struct LedgerScan {
    rows: Vec<LedgerRow>,
    entries: u64,
    offset: usize,
}

/// A JSON object whose values stay borrowed raw tokens (no field is parsed until asked for).
struct RawObject<'a> {
    fields: HashMap<String, &'a RawValue>,
}

impl<'a> RawObject<'a> {
    fn get(&self, key: &str) -> Option<&'a RawValue> {
        self.fields.get(key).copied()
    }
}

impl<'de> Deserialize<'de> for RawObject<'de> {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        struct RawObjectVisitor;
        impl<'de> Visitor<'de> for RawObjectVisitor {
            type Value = RawObject<'de>;
            fn expecting(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
                formatter.write_str("a JSON object")
            }
            fn visit_map<A: MapAccess<'de>>(self, mut map: A) -> Result<RawObject<'de>, A::Error> {
                let mut fields: HashMap<String, &'de RawValue> = HashMap::new();
                while let Some(key) = map.next_key::<String>()? {
                    let value: &'de RawValue = map.next_value()?;
                    fields.insert(key, value);
                }
                Ok(RawObject { fields })
            }
        }
        deserializer.deserialize_any(RawObjectVisitor)
    }
}

/// `_count` for a raw JSON token: only a positive JSON integer counts; anything else is zero.
/// `Err(())` means a positive integer too large for `u64`, which Python would count exactly, so the
/// whole scan falls back to Python.
fn count_from_raw(raw: &str) -> Result<u64, ()> {
    let token = raw.trim();
    if token.is_empty() {
        return Ok(0);
    }
    let bytes = token.as_bytes();
    if !bytes[0].is_ascii_digit() {
        return Ok(0);
    }
    if bytes
        .iter()
        .any(|&byte| byte == b'.' || byte == b'e' || byte == b'E')
    {
        return Ok(0);
    }
    if !bytes.iter().all(|byte| byte.is_ascii_digit()) {
        return Ok(0);
    }
    match token.parse::<u64>() {
        Ok(value) => Ok(value),
        Err(_) => Err(()),
    }
}

/// Python `str(record.get("request_id"))` for the shapes that are modelled exactly.
fn python_str_of_raw(raw: Option<&str>) -> Result<String, ()> {
    let Some(raw) = raw else {
        return Ok("None".to_string());
    };
    let token = raw.trim();
    if token == "null" {
        return Ok("None".to_string());
    }
    if token == "true" {
        return Ok("True".to_string());
    }
    if token == "false" {
        return Ok("False".to_string());
    }
    if token.starts_with('"') {
        return serde_json::from_str::<String>(token).map_err(|_| ());
    }
    if token.starts_with('[') || token.starts_with('{') {
        // Python repr of a container is not modelled here.
        return Err(());
    }
    if token
        .bytes()
        .any(|byte| byte == b'.' || byte == b'e' || byte == b'E')
    {
        // Python's float repr differs from Rust's; let Python produce the row.
        return Err(());
    }
    if let Some(rest) = token.strip_prefix('-') {
        if rest.bytes().all(|byte| byte == b'0') {
            return Ok("0".to_string());
        }
        return Ok(token.to_string());
    }
    Ok(token.to_string())
}

fn raw_map<'a>(token: &'a str) -> Option<RawObject<'a>> {
    if !token.starts_with('{') {
        return None;
    }
    serde_json::from_str::<RawObject>(token).ok()
}

fn map_count(map: &RawObject, key: &str) -> Result<u64, ()> {
    match map.get(key) {
        Some(raw) => count_from_raw(raw.get()),
        None => Ok(0),
    }
}

/// Return the model a stored message names (the first envelope's `data.model`), `Ok(UNKNOWN_MODEL)` for a shape
/// that names none, or `Err(())` when serde cannot decode a string Python's `json` would.
fn extract_model(raw_message: &str) -> Result<String, ()> {
    let unknown = || Ok(UNKNOWN_MODEL.to_string());
    let token = raw_message.trim();
    if !token.starts_with('[') {
        return unknown();
    }
    let Ok(items) = serde_json::from_str::<Vec<&RawValue>>(token) else {
        return Err(());
    };
    let Some(first) = items.first() else {
        return unknown();
    };
    let first_token = first.get().trim();
    if !first_token.starts_with('{') {
        return unknown();
    }
    let Ok(envelope) = serde_json::from_str::<RawObject>(first_token) else {
        return Err(());
    };
    let Some(data_raw) = envelope.get("data") else {
        return unknown();
    };
    let data_token = data_raw.get().trim();
    if !data_token.starts_with('{') {
        return unknown();
    }
    let Ok(data) = serde_json::from_str::<RawObject>(data_token) else {
        return Err(());
    };
    let Some(model_raw) = data.get("model") else {
        return unknown();
    };
    let model_token = model_raw.get().trim();
    if !model_token.starts_with('"') {
        return unknown();
    }
    match serde_json::from_str::<String>(model_token) {
        Ok(name) if !name.is_empty() => Ok(name),
        Ok(_) => unknown(),
        Err(_) => Err(()),
    }
}

/// The smallest non-zero digit limit Python lets `sys.set_int_max_str_digits` take.
///
/// Python's `json` converts every integer literal through `int()`, which refuses one longer than the
/// configured limit (4300 by default since 3.11, never less than 640 when set); 3.10 has no limit. A
/// document with a longer digit run is therefore left to Python, whose version and setting decide. A run
/// inside a string only costs that conservative fallback.
const PYTHON_MIN_INT_DIGITS: usize = 640;

/// The deepest JSON nesting the ledger scanner decides itself.
///
/// Python 3.10 and 3.11's `json` scanner raises `RecursionError` once a value nests past about 995
/// containers (newer versions reach tens of thousands), so a line nested deeper than this bound is left to
/// Python, whose version and recursion limit decide. The bound sits well below the shallowest reader limit.
const PYTHON_JSON_NESTING_BOUND: usize = 128;

/// Return whether any byte of one machine word is the given ASCII byte.
///
/// The byte-at-a-time oracle is only reached when a digit or bracket is actually present, so the fast
/// path stays a plain word loop over the ordinary letters and spaces of a message body.
#[inline]
fn has_byte(word: u64, byte: u8) -> bool {
    const ONES: u64 = 0x0101_0101_0101_0101;
    const HIGH: u64 = 0x8080_8080_8080_8080;
    let x = word ^ ((byte as u64) * ONES);
    (x.wrapping_sub(ONES) & !x & HIGH) != 0
}

#[inline]
fn has_digit_byte(word: u64) -> bool {
    const ONES: u64 = 0x0101_0101_0101_0101;
    const HIGH: u64 = 0x8080_8080_8080_8080;
    let x = word ^ (0x30 * ONES);
    (!x & x.wrapping_sub(0x0A * ONES) & HIGH) != 0
}

#[inline]
fn has_container_open_byte(word: u64) -> bool {
    has_byte(word, b'[') || has_byte(word, b'{')
}

/// Return whether a raw line must be left to Python: a digit run longer than Python's smallest integer
/// limit, or JSON nested deeper than [`PYTHON_JSON_NESTING_BOUND`].
///
/// Most lines are ordinary message records, so the bound is first approximated by counting every `[` and
/// `{` byte in the same pass as the digit run; only a line with more containers than the bound pays for
/// the string-aware pass that tells object nesting from brackets inside string values.
// The suggested `as_chunks` rewrite needs a newer Rust than the local/MSRV toolchain.
#[allow(unknown_lints, clippy::chunks_exact_to_as_chunks)]
fn line_needs_python(bytes: &[u8]) -> bool {
    let mut run = 0usize;
    let mut opens = 0usize;
    let mut chunks = bytes.chunks_exact(8);
    for chunk in &mut chunks {
        let word = u64::from_ne_bytes(chunk.try_into().unwrap_or([0u8; 8]));
        if has_digit_byte(word) {
            for &byte in chunk {
                if byte.wrapping_sub(b'0') < 10 {
                    run += 1;
                    if run > PYTHON_MIN_INT_DIGITS {
                        return true;
                    }
                } else {
                    run = 0;
                }
            }
        } else {
            run = 0;
        }
        if has_container_open_byte(word) {
            for &byte in chunk {
                if matches!(byte, b'[' | b'{') {
                    opens += 1;
                }
            }
            if opens > PYTHON_JSON_NESTING_BOUND {
                return has_excessive_nesting(bytes);
            }
        }
    }
    for &byte in chunks.remainder() {
        if byte.wrapping_sub(b'0') < 10 {
            run += 1;
            if run > PYTHON_MIN_INT_DIGITS {
                return true;
            }
        } else {
            run = 0;
        }
        if matches!(byte, b'[' | b'{') {
            opens += 1;
            if opens > PYTHON_JSON_NESTING_BOUND {
                return has_excessive_nesting(bytes);
            }
        }
    }
    false
}

fn has_excessive_nesting(bytes: &[u8]) -> bool {
    let mut run = 0usize;
    let mut depth = 0usize;
    let mut in_string = false;
    let mut escaped = false;
    for &byte in bytes {
        if byte.is_ascii_digit() {
            run += 1;
            if run > PYTHON_MIN_INT_DIGITS {
                return true;
            }
        } else {
            run = 0;
        }
        if in_string {
            if escaped {
                escaped = false;
            } else if byte == b'\\' {
                escaped = true;
            } else if byte == b'"' {
                in_string = false;
            }
            continue;
        }
        match byte {
            b'"' => in_string = true,
            b'[' | b'{' => {
                depth += 1;
                if depth > PYTHON_JSON_NESTING_BOUND {
                    return true;
                }
            }
            b']' | b'}' => depth = depth.saturating_sub(1),
            _ => {}
        }
    }
    false
}

/// Return the ledger row a stored line records, `Ok(None)` when it records none, or `Err(())` when
/// an unsupported-but-possibly-valid shape needs Python to decide.
fn ledger_row(line: &[u8]) -> Result<Option<LedgerRow>, ()> {
    if memmem::find(line, b"\"usage\":").is_none()
        || memmem::find(line, b"\"usage\": null").is_some()
        || memmem::find(line, b"\"usage\":null").is_some()
    {
        return Ok(None);
    }
    let Ok(text) = std::str::from_utf8(line) else {
        return Err(());
    };
    // A line that is not a JSON object — a fragment an offset cut, a scalar, blank, or a BOM prefix — records
    // nothing to Python either, so it is skipped without the whole scan falling back.
    if !text.trim_start().starts_with('{') {
        return Ok(None);
    }
    if line_needs_python(line) {
        return Err(());
    }
    // Python's `json` takes a wider language than serde_json (lone surrogate escapes, NaN and Infinity), so a
    // document serde cannot read is handed back to Python instead of being dropped as a non-record.
    let Ok(record) = serde_json::from_str::<RawObject>(text) else {
        return Err(());
    };
    let Some(kind_raw) = record.get("kind") else {
        return Ok(None);
    };
    let kind = match serde_json::from_str::<String>(kind_raw.get().trim()) {
        Ok(value) => value,
        Err(_) => return Ok(None),
    };
    if kind != "message" {
        return Ok(None);
    }
    let Some(created_raw) = record.get("created_at") else {
        return Ok(None);
    };
    let created_at = match serde_json::from_str::<String>(created_raw.get().trim()) {
        Ok(value) => value,
        Err(_) => return Ok(None),
    };
    let timestamp_us = match parse_iso_us(&created_at, false) {
        TimeParse::Ok(us) => us,
        TimeParse::Invalid => return Ok(None),
        TimeParse::Unsupported => return Err(()),
    };
    if !(-SAFE_TIMESTAMP_US..=SAFE_TIMESTAMP_US).contains(&timestamp_us) {
        return Err(());
    }
    let timestamp = timestamp_us / 1_000_000;
    let Some(usage_raw) = record.get("usage") else {
        return Ok(None);
    };
    let usage_token = usage_raw.get().trim();
    if !usage_token.starts_with('{') {
        return Ok(None);
    }
    let Some(usage) = raw_map(usage_token) else {
        return Err(());
    };
    let request_id = python_str_of_raw(record.get("request_id").map(|raw| raw.get()))?;
    let input_tokens = map_count(&usage, "input_tokens")?;
    let output_tokens = map_count(&usage, "output_tokens")?;
    let cache_read_tokens = map_count(&usage, "cache_read_tokens")?;
    let reasoning_tokens = map_count(&usage, "reasoning_tokens")?;
    let cache_write_tokens = map_count(&usage, "cache_write_tokens")?;
    let cache_reported = !matches!(
        usage.get("cache_reported").map(|raw| raw.get().trim()),
        Some("false")
    );
    let ttft_any = map_count(&usage, "ttft_any_ns")?;
    let ttft_ns = if ttft_any != 0 {
        ttft_any
    } else {
        map_count(&usage, "ttft_content_ns")?
    };
    let mut duration_ns = 0u64;
    let mut reasoning_duration_ns = 0u64;
    if let Some(timing_raw) = record.get("timing") {
        let timing_token = timing_raw.get().trim();
        if timing_token.starts_with('{') {
            let Some(timing) = raw_map(timing_token) else {
                return Err(());
            };
            duration_ns = map_count(&timing, "duration_ns")?;
            reasoning_duration_ns = map_count(&timing, "reasoning_duration_ns")?;
        }
    }
    let model = match record.get("message") {
        Some(raw) => extract_model(raw.get())?,
        None => UNKNOWN_MODEL.to_string(),
    };
    Ok(Some(LedgerRow {
        request_id,
        created_at,
        timestamp,
        model,
        input_tokens,
        output_tokens,
        cache_read_tokens,
        reasoning_tokens,
        cache_reported,
        cache_write_tokens,
        duration_ns,
        reasoning_duration_ns,
        ttft_ns,
    }))
}

fn scan_ledger_rust(path: &str, start_offset: usize) -> Option<LedgerScan> {
    if !std::fs::metadata(path).ok()?.file_type().is_file() {
        return None;
    }
    let mut file = File::open(path).ok()?;
    let length = file.metadata().ok()?.len();
    let start = u64::try_from(start_offset).ok()?;
    if start > length {
        return None;
    }
    file.seek(SeekFrom::Start(start)).ok()?;
    let mut reader = BufReader::with_capacity(64 * 1024, file);
    let mut rows = Vec::new();
    let mut entries: u64 = 0;
    let mut offset = start_offset;
    let mut line = Vec::new();
    loop {
        line.clear();
        let read = match reader.read_until(b'\n', &mut line) {
            Ok(0) => break,
            Ok(read) => read,
            Err(_) => return None,
        };
        if line.last() != Some(&b'\n') {
            // A line without its newline is still being written: leave it for next time.
            break;
        }
        line.pop();
        if MESSAGE_MARKS
            .iter()
            .any(|mark| memmem::find(&line, mark).is_some())
        {
            entries += 1;
        }
        match ledger_row(&line) {
            Ok(Some(row)) => rows.push(row),
            Ok(None) => {}
            Err(()) => return None,
        }
        offset = offset.checked_add(read)?;
    }
    Some(LedgerScan {
        rows,
        entries,
        offset,
    })
}

// -------------------------------------------------------------------------------------------------
// PyO3 boundary
// -------------------------------------------------------------------------------------------------

fn usage_dict<'py>(py: Python<'py>, usage: &UsageOut) -> PyResult<Bound<'py, PyDict>> {
    let dict = PyDict::new(py);
    dict.set_item("input_tokens", usage.input_tokens)?;
    dict.set_item("output_tokens", usage.output_tokens)?;
    dict.set_item("cache_read_tokens", usage.cache_read_tokens)?;
    dict.set_item("cache_write_tokens", usage.cache_write_tokens)?;
    dict.set_item("cache_reported", usage.cache_reported)?;
    dict.set_item("reasoning_tokens", usage.reasoning_tokens)?;
    dict.set_item("seconds", usage.seconds)?;
    dict.set_item("requests", usage.requests)?;
    dict.set_item("context_tokens", usage.context_tokens)?;
    Ok(dict)
}

fn timings_dict<'py>(
    py: Python<'py>,
    timings: &Timings,
    cache_hit: bool,
    lines: usize,
    window_lines: usize,
) -> PyResult<Bound<'py, PyDict>> {
    let dict = PyDict::new(py);
    let (
        read_ms,
        range_ms,
        parse_ms,
        combine_ms,
        branch_ms,
        usage_ms,
        window_select_ms,
        window_copy_ms,
    ) = if cache_hit {
        (0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0)
    } else {
        (
            timings.read_ms,
            timings.range_ms,
            timings.parse_ms,
            timings.combine_ms,
            timings.branch_ms,
            timings.usage_ms,
            timings.window_select_ms,
            timings.window_copy_ms,
        )
    };
    dict.set_item("read_ms", read_ms)?;
    dict.set_item("range_ms", range_ms)?;
    dict.set_item("parse_ms", parse_ms)?;
    dict.set_item("combine_ms", combine_ms)?;
    dict.set_item("branch_ms", branch_ms)?;
    dict.set_item("usage_ms", usage_ms)?;
    dict.set_item("window_select_ms", window_select_ms)?;
    dict.set_item("window_copy_ms", window_copy_ms)?;
    dict.set_item("lines", lines)?;
    dict.set_item("window_lines", window_lines)?;
    dict.set_item("cache_hit", cache_hit)?;
    Ok(dict)
}

fn snapshot_window_dict<'py>(py: Python<'py>, snapshot: &Snapshot) -> PyResult<Bound<'py, PyDict>> {
    let dict = PyDict::new(py);
    dict.set_item("window", PyBytes::new(py, &snapshot.window))?;
    dict.set_item("usage", usage_dict(py, &snapshot.usage)?)?;
    dict.set_item("branch_len", snapshot.branch_len)?;
    dict.set_item("window_start", snapshot.window_start)?;
    Ok(dict)
}

#[pyfunction]
fn load_session_window(
    py: Python<'_>,
    path: String,
    max_entries: usize,
    window_slack: usize,
) -> PyResult<Option<PyObject>> {
    let computed =
        py.allow_threads(|| compute_snapshot(Path::new(&path), max_entries, window_slack, false));
    let Some((snapshot, _cache_hit)) = computed else {
        return Ok(None);
    };
    let dict = snapshot_window_dict(py, &snapshot)?;
    Ok(Some(dict.into_any().unbind()))
}

#[pyfunction]
fn load_session_window_profile(
    py: Python<'_>,
    path: String,
    max_entries: usize,
    window_slack: usize,
) -> PyResult<Option<PyObject>> {
    let computed =
        py.allow_threads(|| compute_snapshot(Path::new(&path), max_entries, window_slack, false));
    let Some((snapshot, cache_hit)) = computed else {
        return Ok(None);
    };
    let dict = snapshot_window_dict(py, &snapshot)?;
    let timings = timings_dict(
        py,
        &snapshot.timings,
        cache_hit,
        snapshot.total_lines,
        snapshot.window_lines,
    )?;
    dict.set_item("timings", timings)?;
    Ok(Some(dict.into_any().unbind()))
}

#[pyfunction]
fn load_session_context(py: Python<'_>, path: String) -> PyResult<Option<PyObject>> {
    let computed = py.allow_threads(|| compute_snapshot(Path::new(&path), 0, 0, true));
    let Some((snapshot, _cache_hit)) = computed else {
        return Ok(None);
    };
    let Some(context) = snapshot.context.as_deref() else {
        return Ok(None);
    };
    let dict = PyDict::new(py);
    dict.set_item("context", PyBytes::new(py, context))?;
    dict.set_item("context_tokens", snapshot.usage.context_tokens)?;
    Ok(Some(dict.into_any().unbind()))
}

#[pyfunction]
fn scan_ledger(py: Python<'_>, path: String, start_offset: usize) -> PyResult<Option<PyObject>> {
    let scanned = py.allow_threads(|| scan_ledger_rust(&path, start_offset));
    let Some(scanned) = scanned else {
        return Ok(None);
    };
    let rows = PyList::empty(py);
    for row in &scanned.rows {
        let item = PyList::empty(py);
        item.append(&row.request_id)?;
        item.append(&row.created_at)?;
        item.append(row.timestamp)?;
        item.append(&row.model)?;
        item.append(row.input_tokens)?;
        item.append(row.output_tokens)?;
        item.append(row.cache_read_tokens)?;
        item.append(row.reasoning_tokens)?;
        item.append(row.cache_reported)?;
        item.append(row.cache_write_tokens)?;
        item.append(row.duration_ns)?;
        item.append(row.reasoning_duration_ns)?;
        item.append(row.ttft_ns)?;
        rows.append(item)?;
    }
    let dict = PyDict::new(py);
    dict.set_item("rows", rows)?;
    dict.set_item("entries", scanned.entries)?;
    dict.set_item("offset", scanned.offset)?;
    Ok(Some(dict.into_any().unbind()))
}

#[pymodule]
fn _session_core(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(load_session_window, m)?)?;
    m.add_function(wrap_pyfunction!(load_session_window_profile, m)?)?;
    m.add_function(wrap_pyfunction!(load_session_context, m)?)?;
    m.add_function(wrap_pyfunction!(scan_ledger, m)?)?;
    Ok(())
}

// -------------------------------------------------------------------------------------------------
// Unit tests for pure helpers (Python is not touched)
// -------------------------------------------------------------------------------------------------

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parses_canonical_timestamps() {
        assert_eq!(
            parse_iso_us("1970-01-01T00:00:00Z", false),
            TimeParse::Ok(0)
        );
        assert_eq!(
            parse_iso_us("2026-01-01T00:00:00Z", false),
            TimeParse::Ok(1_767_225_600_000_000)
        );
        assert_eq!(
            parse_iso_us("2026-01-01T00:00:00+02:00", false),
            TimeParse::Ok(1_767_225_600_000_000 - 2 * 3_600 * 1_000_000)
        );
        assert_eq!(
            parse_iso_us("2026-01-01T00:00:00.123456Z", false),
            TimeParse::Ok(1_767_225_600_123_456)
        );
        assert_eq!(
            parse_iso_us("2026-01-01T00:00:00.123Z", false),
            TimeParse::Ok(1_767_225_600_123_000)
        );
        assert_eq!(
            parse_iso_us("2026-01-01 00:00:00+05:30", false),
            TimeParse::Ok(1_767_225_600_000_000 - (5 * 3600 + 30 * 60) * 1_000_000)
        );
        assert_eq!(
            parse_iso_us("2026-01-01T00:00:00", false),
            TimeParse::Ok(1_767_225_600_000_000)
        );
        assert_eq!(
            parse_iso_us("2026-01-01T00:00:00", true),
            TimeParse::Unsupported
        );
        assert_eq!(
            parse_iso_us("2026-13-01T00:00:00Z", false),
            TimeParse::Unsupported
        );
        assert_eq!(
            parse_iso_us("2026-02-29T00:00:00Z", false),
            TimeParse::Unsupported
        );
        assert_eq!(
            parse_iso_us("2024-02-29T00:00:00Z", false),
            TimeParse::Ok(1_709_164_800_000_000)
        );
        assert_eq!(parse_iso_us("20260101", false), TimeParse::Unsupported);
        assert_eq!(parse_iso_us("2026-W01-1", false), TimeParse::Unsupported);
        assert_eq!(parse_iso_us("not-a-time", false), TimeParse::Invalid);
        // Forms Python's parsers disagree on across versions are left to Python.
        for unsupported in [
            "2026-01-01T00:00:00.1Z",
            "2026-01-01T00:00:00.12Z",
            "2026-01-01T00:00:00.1234Z",
            "2026-01-01T00:00:00.1234567Z",
            "2026-01-01T00:00:00,123Z",
            "2026-01-01X00:00:00Z",
            "2026-01-01T00:00Z",
            "2026-01-01T00Z",
            "2026-01-01T24:00:00Z",
            "2026-01-01T00:00:00+05",
            "2026-01-01T00:00:00+0530",
            "2026-01-01T00:00:00+05:30:00",
            "2026-01-01T00:00:00+05:30:00.5",
            "2026-01-01T00:00:00+05:60",
            "2026-01-01T00:00:00+05:3",
            "2026-01-01T00:00:00+5:30",
            // Week and short dates newer Pythons accept.
            "2026-W01",
            "2026W01",
            "2026W011",
            "2026-W01Z",
            // Whitespace before a zone is accepted by CPython.
            "2026-01-01T00:00:00 +05:30",
            "2026-01-01T00:00:00\tZ",
            "2026-01-01T00:00:00.123456 +05:30",
            // Zero-digit fractions before a zone: 3.10-3.14 accept, 3.15 rejects.
            "2026-01-01T00:00:00.Z",
            "2026-01-01T00:00:00.+05:30",
            // Day 00 with 24:00: 3.14+ normalizes it, older versions reject.
            "2026-01-00T24:00:00",
        ] {
            assert_eq!(
                parse_iso_us(unsupported, false),
                TimeParse::Unsupported,
                "{unsupported}"
            );
        }
        // A value that does not start with a four-digit year is rejected by every supported Python.
        for invalid in [
            "",
            "bad",
            "999-01-01",
            " 2026-01-01T00:00:00Z",
            "+2026-01-01T00:00:00Z",
            "٢٠٢٦-01-01T00:00:00Z",
        ] {
            assert_eq!(
                parse_iso_us(invalid, false),
                TimeParse::Invalid,
                "{invalid}"
            );
        }
        // A date alone is a midnight UTC timestamp for the ledger, and needs a zone on a record.
        assert_eq!(
            parse_iso_us("2026-01-01", false),
            TimeParse::Ok(1_767_225_600_000_000)
        );
        assert_eq!(parse_iso_us("2026-01-01", true), TimeParse::Unsupported);
    }

    #[test]
    fn micros_to_seconds_rounds_once_like_python_timedelta() {
        assert_eq!(micros_to_seconds(0), 0.0);
        assert_eq!(micros_to_seconds(1_000_000), 1.0);
        assert_eq!(micros_to_seconds(-1_500_000), -1.5);
        assert_eq!(micros_to_seconds(999_999), 0.999999);
        assert_eq!(micros_to_seconds(1_000_001), 1.000001);
        // Beyond 2^53 microseconds the span is no longer exact in f64: Python divides the exact integer once,
        // and these literals are the shortest round-trip spellings of its results.
        assert_eq!(micros_to_seconds(9_007_199_254_740_993), 9007199254.740993);
        assert_eq!(micros_to_seconds(9_007_199_254_740_995), 9007199254.740995);
        assert_eq!(
            micros_to_seconds(3_925_434_048_992_818_972),
            3925434048992.819
        );
        assert_eq!(
            micros_to_seconds(-3_925_434_048_992_818_972),
            -3925434048992.819
        );
        assert_eq!(micros_to_seconds(315_537_897_600_000_000), 315537897600.0);
    }

    #[test]
    fn numbers_are_not_json_objects() {
        // Without `arbitrary_precision`, a float never reaches a visitor as a map.
        assert!(!serde_json::from_str::<Truthy>("0.0").unwrap().0);
        assert!(!serde_json::from_str::<Truthy>("-0.0").unwrap().0);
        assert!(!serde_json::from_str::<Truthy>("0").unwrap().0);
        assert!(!serde_json::from_str::<Truthy>("-0").unwrap().0);
        assert!(serde_json::from_str::<Truthy>("1.5").unwrap().0);
        assert!(
            serde_json::from_str::<Truthy>("123456789012345678901234567890")
                .unwrap()
                .0
        );
        assert!(!serde_json::from_str::<Truthy>("{}").unwrap().0);
        assert!(serde_json::from_str::<Truthy>("{\"a\":1}").unwrap().0);
        for not_an_object in [
            "1.5",
            "123456789012345678901234567890",
            "null",
            "\"x\"",
            "[1]",
        ] {
            assert!(
                serde_json::from_str::<ObjectIgnored>(not_an_object).is_err(),
                "{not_an_object}"
            );
            assert!(
                serde_json::from_str::<TagsStub>(not_an_object).is_err(),
                "{not_an_object}"
            );
        }
    }

    #[test]
    fn records_require_json_objects_and_reject_bytes_markers() {
        // Serde derive would read a struct from an array positionally; pydantic never does.
        assert!(serde_json::from_str::<Object<UsageRaw>>("[]").is_err());
        assert!(serde_json::from_str::<Object<UsageRaw>>("[1]").is_err());
        assert_eq!(
            serde_json::from_str::<Object<UsageRaw>>("{\"input_tokens\":3}")
                .unwrap()
                .0
                .input_tokens,
            3
        );
        assert!(serde_json::from_str::<Object<EnvelopeInfo>>("[3,{}]").is_err());
        assert!(serde_json::from_str::<Object<LineForWindow>>("[[{\"kind\":3}]]").is_err());
        // A lone bytes marker becomes bytes in Python before validation, so it is never an object there.
        assert!(serde_json::from_str::<NonMarkerObject<ObjectIgnored>>(
            "{\"__kcs_bytes__\":\"YQ==\"}"
        )
        .is_err());
        assert!(serde_json::from_str::<NonMarkerObject<ObjectIgnored>>(
            "{\"__kcs_bytes__\":\"YQ==\",\"__kcs_bytes__\":\"YQ==\"}"
        )
        .is_err());
        assert!(serde_json::from_str::<NonMarkerObject<ObjectIgnored>>(
            "{\"__kcs_bytes__\":\"YQ==\",\"x\":1}"
        )
        .is_ok());
        assert!(serde_json::from_str::<NonMarkerObject<MessageData>>(
            "{\"__kcs_bytes__\":\"YQ==\"}"
        )
        .is_err());
        assert!(serde_json::from_str::<NonMarkerObject<MessageData>>(
            "{\"content\":\"x\",\"extra\":1}"
        )
        .is_err());
        // A marker hidden in a skipped field is still decoded (and may fail) in Python.
        for marker in [
            "{\"__kcs_bytes__\":\"YQ==\"}",
            "{\"__kcs_bytes__\":\"YQ==\",\"__kcs_bytes__\":\"YQ==\"}",
            "{\"a\":{\"__kcs_bytes__\":\"YQ==\"}}",
            "[{\"__kcs_bytes__\":\"YQ==\"}]",
        ] {
            assert!(
                serde_json::from_str::<CheckedIgnored>(marker).is_err(),
                "{marker}"
            );
        }
        assert!(serde_json::from_str::<CheckedIgnored>("{\"a\":[1,{\"b\":2}]}").is_ok());
        // A skipped value outside an envelope is validated as JSON: markers are ordinary objects there, but a
        // lone surrogate escape, an out-of-range number or an unknown field of a derived record is not.
        assert!(serde_json::from_str::<CheckedValue>("{\"__kcs_bytes__\":\"YQ==\"}").is_ok());
        assert!(serde_json::from_str::<CheckedValue>("\"\\ud800\"").is_err());
        assert!(serde_json::from_str::<CheckedValue>("{\"a\":\"\\ud800\"}").is_err());
        assert!(serde_json::from_str::<CheckedValue>("[1,\"\\ud800\"]").is_err());
        assert!(serde_json::from_str::<CheckedValue>("1e400").is_err());
        assert!(serde_json::from_str::<CheckedIgnored>("\"\\ud800\"").is_err());
        assert!(serde_json::from_str::<RawLine>("{\"unknown_top\":1}").is_err());
        assert!(serde_json::from_str::<RawLine>("{\"tags\":{\"other\":\"\\ud800\"}}").is_err());
        assert!(serde_json::from_str::<TimingRaw>(
            "{\"started_at\":\"2026-01-01T00:00:00Z\",\"completed_at\":\"2026-01-01T00:00:00Z\",\"duration_ns\":0,\"extra\":1}"
        )
        .is_err());
        assert!(serde_json::from_str::<UsageRaw>("{\"input_tokens\":1,\"extra\":1}").is_err());
        assert!(serde_json::from_str::<UsageRaw>("{\"input_tokens\":1}").is_ok());
    }

    #[test]
    fn model_name_decode_failures_are_unmodelled() {
        assert_eq!(extract_model("[]"), Ok("unknown".to_string()));
        assert_eq!(
            extract_model("[{\"data\":{\"model\":\"m\"}}]"),
            Ok("m".to_string())
        );
        assert_eq!(
            extract_model("[{\"data\":{\"model\":\"\"}}]"),
            Ok("unknown".to_string())
        );
        assert_eq!(extract_model("5"), Ok("unknown".to_string()));
        assert!(extract_model("[{\"data\":{\"model\":\"\\ud800\"}}]").is_err());
        assert!(extract_model("[{\"\\ud800\":1,\"data\":{\"model\":\"m\"}}]").is_err());
    }

    #[test]
    fn ledger_rows_hand_unmodelled_documents_back() {
        let row = br#"{"kind":"message","request_id":"r","created_at":"2026-01-01T00:00:00Z","usage":{"input_tokens":2}}"#;
        assert!(matches!(ledger_row(row), Ok(Some(_))));
        // A mid-line fragment (an offset that cut a record) records nothing to Python either.
        assert!(matches!(
            ledger_row(br#""usage": {"input_tokens":2}}"#),
            Ok(None)
        ));
        assert!(ledger_row(br#"{broken "usage": {"input_tokens":2}}"#).is_err());
        for unmodelled in [
            br#"{"kind":"message","request_id":"r","created_at":"2026-01-01T00:00:00Z","usage":{"input_tokens":2},"\ud800":1}"#.as_slice(),
            br#"{"kind":"message","request_id":"r","created_at":"2026-01-01T00:00:00Z","usage":{"input_tokens":2,"\ud800":1}}"#,
            br#"{"kind":"message","request_id":"r","created_at":"2026-01-01T00:00:00Z","usage":{"input_tokens":2},"message":[{"data":{"model":"\ud800"}}]}"#,
            br#"{"kind":"message","request_id":"r","created_at":"2026-01-01T00:00:00Z","usage":{"input_tokens":2},"extra":NaN}"#,
            br#"{"kind":"message","request_id":"r","created_at":"9999-12-31T23:59:59.999999Z","usage":{"input_tokens":2}}"#,
            br#"{"kind":"message","request_id":"r","created_at":"2026-01-01T00:00:00-0530","usage":{"input_tokens":2}}"#,
        ] {
            assert!(ledger_row(unmodelled).is_err());
        }
    }

    #[test]
    fn long_digit_runs_are_left_to_python() {
        assert!(!line_needs_python(b"1234567890"));
        let at_limit = format!(
            "{{\"kind\":\"message\",\"request_id\":\"r\",\"created_at\":\"2026-01-01T00:00:00Z\",\"usage\":{{\"input_tokens\":2}},\"extra\":{}}}",
            "9".repeat(PYTHON_MIN_INT_DIGITS)
        );
        assert!(!line_needs_python(at_limit.as_bytes()));
        assert!(matches!(ledger_row(at_limit.as_bytes()), Ok(Some(_))));
        let over_limit = at_limit.replace(
            &"9".repeat(PYTHON_MIN_INT_DIGITS),
            &"9".repeat(PYTHON_MIN_INT_DIGITS + 1),
        );
        assert!(line_needs_python(over_limit.as_bytes()));
        // Python's `json` refuses the whole document once an integer literal passes its limit, so the row is
        // handed back rather than decided here; digits inside a string take the same conservative path.
        assert!(ledger_row(over_limit.as_bytes()).is_err());
        let in_string = format!(
            "{{\"kind\":\"message\",\"request_id\":\"r\",\"created_at\":\"2026-01-01T00:00:00Z\",\"usage\":{{\"input_tokens\":2}},\"extra\":\"{}\"}}",
            "9".repeat(PYTHON_MIN_INT_DIGITS + 1)
        );
        assert!(ledger_row(in_string.as_bytes()).is_err());
    }

    #[test]
    fn line_scanner_matches_a_bytewise_oracle() {
        fn oracle(bytes: &[u8]) -> bool {
            let mut run = 0usize;
            for &byte in bytes {
                if byte.is_ascii_digit() {
                    run += 1;
                    if run > PYTHON_MIN_INT_DIGITS {
                        return true;
                    }
                } else {
                    run = 0;
                }
            }
            let mut depth = 0usize;
            let mut in_string = false;
            let mut escaped = false;
            for &byte in bytes {
                if in_string {
                    if escaped {
                        escaped = false;
                    } else if byte == b'\\' {
                        escaped = true;
                    } else if byte == b'"' {
                        in_string = false;
                    }
                    continue;
                }
                match byte {
                    b'"' => in_string = true,
                    b'[' | b'{' => {
                        depth += 1;
                        if depth > PYTHON_JSON_NESTING_BOUND {
                            return true;
                        }
                    }
                    b']' | b'}' => depth = depth.saturating_sub(1),
                    _ => {}
                }
            }
            false
        }

        // Non-ASCII bytes are never ASCII digits, batches of digits are found across word boundaries,
        // and brackets inside strings and escapes do not count as nesting.
        let alphabet = b"0123456789abc[]{} \",\\\xff\x80";
        let mut state: u64 = 0x1234_5678_9abc_def0;
        for length in 0..400usize {
            let mut bytes = Vec::with_capacity(length);
            for _ in 0..length {
                state = state
                    .wrapping_mul(6364136223846793005)
                    .wrapping_add(1442695040888963407);
                bytes.push(alphabet[(state >> 33) as usize % alphabet.len()]);
            }
            assert_eq!(
                line_needs_python(&bytes),
                oracle(&bytes),
                "length={length} bytes={bytes:?}"
            );
        }
        let mut digits = b"{\"x\":\"".to_vec();
        digits.extend(std::iter::repeat_n(b'9', PYTHON_MIN_INT_DIGITS));
        digits.extend_from_slice(b"\"}");
        assert!(!line_needs_python(&digits));
        digits.insert(digits.len() - 2, b'9');
        assert!(line_needs_python(&digits));
    }

    #[test]
    fn message_field_counts_valid_envelopes_and_defers_unchecked() {
        let valid = br#"{"message":[{"kind":3,"data":{"content":"hi","reasoning":"why"}}]}"#;
        let parsed: Object<RawLine> = serde_json::from_slice(valid).unwrap();
        assert!(matches!(parsed.0.message, Some(MessageField::Counted(2))));
        let unmodelled = br#"{"message":[{"kind":99,"data":{}}]}"#;
        let parsed: Object<RawLine> = serde_json::from_slice(unmodelled).unwrap();
        assert!(matches!(parsed.0.message, Some(MessageField::Unchecked)));
        assert!(serde_json::from_slice::<Object<RawLine>>(br#"{"message":{"a":1}}"#).is_err());
        assert!(serde_json::from_slice::<Object<RawLine>>(
            br#"{"message":[{"kind":3,"data":{"content":"\ud800"}}]}"#
        )
        .is_err());
    }

    #[test]
    fn excessive_nesting_is_left_to_python() {
        let row = |depth: usize| {
            format!(
                "{{\"kind\":\"message\",\"request_id\":\"r\",\"created_at\":\"2026-01-01T00:00:00Z\",\"usage\":{{\"input_tokens\":2}},\"extra\":{}1{}}}",
                "[".repeat(depth),
                "]".repeat(depth)
            )
        };
        // Bounded nesting is decided natively; the root object plus `depth` arrays is what the bound counts.
        assert!(!line_needs_python(
            row(PYTHON_JSON_NESTING_BOUND - 1).as_bytes()
        ));
        assert!(matches!(
            ledger_row(row(PYTHON_JSON_NESTING_BOUND - 1).as_bytes()),
            Ok(Some(_))
        ));
        assert!(line_needs_python(row(PYTHON_JSON_NESTING_BOUND).as_bytes()));
        assert!(ledger_row(row(PYTHON_JSON_NESTING_BOUND).as_bytes()).is_err());
        // Brackets inside strings do not count as nesting.
        let in_string = format!(
            "{{\"kind\":\"message\",\"request_id\":\"r\",\"created_at\":\"2026-01-01T00:00:00Z\",\"usage\":{{\"input_tokens\":2}},\"extra\":\"{}\"}}",
            "[".repeat(PYTHON_JSON_NESTING_BOUND + 10)
        );
        assert!(!line_needs_python(in_string.as_bytes()));
        assert!(matches!(ledger_row(in_string.as_bytes()), Ok(Some(_))));
        // Escaped quotes inside a string keep the scanner in the string.
        let escaped = format!(
            "{{\"kind\":\"message\",\"request_id\":\"r\",\"created_at\":\"2026-01-01T00:00:00Z\",\"usage\":{{\"input_tokens\":2}},\"extra\":\"{}\\\"{}1{}\"}}",
            "[".repeat(PYTHON_JSON_NESTING_BOUND + 10),
            "[".repeat(10),
            "]".repeat(10)
        );
        assert!(!line_needs_python(escaped.as_bytes()));
    }

    #[test]
    fn truncates_seconds_toward_zero_like_python() {
        let us = match parse_iso_us("1969-12-31T23:59:59.500000Z", false) {
            TimeParse::Ok(value) => value,
            other => panic!("unexpected {other:?}"),
        };
        assert_eq!(us, -500_000);
        assert_eq!(us / 1_000_000, 0);
        let us = match parse_iso_us("1969-12-31T23:59:59Z", false) {
            TimeParse::Ok(value) => value,
            other => panic!("unexpected {other:?}"),
        };
        assert_eq!(us / 1_000_000, -1);
    }

    #[test]
    fn validates_base64_like_python() {
        assert!(valid_base64_nonempty("YQ=="));
        assert!(valid_base64_nonempty("YWJj"));
        assert!(!valid_base64_nonempty(""));
        assert!(!valid_base64_nonempty("YQ"));
        assert!(!valid_base64_nonempty("YQ="));
        assert!(!valid_base64_nonempty("===="));
        assert!(!valid_base64_nonempty("YWJj\n"));
        assert!(!valid_base64_nonempty("YQ==!!"));
    }

    #[test]
    fn chunks_cut_only_after_newlines() {
        let data = b"aaa\nbb\ncccc\nd\n";
        let ranges = chunk_ranges(data, 4);
        assert!(!ranges.is_empty());
        let mut position = 0usize;
        for &(start, end) in &ranges {
            assert_eq!(start, position);
            assert!(start < end);
            assert_eq!(data[end - 1], b'\n');
            position = end;
        }
        assert_eq!(position, data.len());
    }

    #[test]
    fn counts_raw_json_values_like_python() {
        assert_eq!(count_from_raw("5"), Ok(5));
        assert_eq!(count_from_raw("0"), Ok(0));
        assert_eq!(count_from_raw("-3"), Ok(0));
        assert_eq!(count_from_raw("1.0"), Ok(0));
        assert_eq!(count_from_raw("1e3"), Ok(0));
        assert_eq!(count_from_raw("true"), Ok(0));
        assert_eq!(count_from_raw("null"), Ok(0));
        assert_eq!(count_from_raw("\"7\""), Ok(0));
        assert!(count_from_raw("999999999999999999999999999999").is_err());
    }

    #[test]
    fn python_str_of_raw_matches_simple_shapes() {
        assert_eq!(python_str_of_raw(None), Ok("None".to_string()));
        assert_eq!(python_str_of_raw(Some("null")), Ok("None".to_string()));
        assert_eq!(python_str_of_raw(Some("true")), Ok("True".to_string()));
        assert_eq!(python_str_of_raw(Some("7")), Ok("7".to_string()));
        assert_eq!(python_str_of_raw(Some("-0")), Ok("0".to_string()));
        assert_eq!(python_str_of_raw(Some("\"r1\"")), Ok("r1".to_string()));
        assert!(python_str_of_raw(Some("1.5")).is_err());
        assert!(python_str_of_raw(Some("[1, 2]")).is_err());
    }

    #[test]
    fn window_entries_reads_first_envelope() {
        let line = br#"{"kind":"message","id":"m","parent":null,"session_id":"s","request_id":"r","created_at":"2026-01-01T00:00:00Z","timing":{"started_at":"2026-01-01T00:00:00Z","completed_at":"2026-01-01T00:00:00Z","duration_ns":0},"message":[{"kind":3,"data":{"content":"hi","reasoning":"why","tool_calls":[{"id":"1","name":"n"}],"replay_blocks":[{"type":"server_tool_use","id":"a","name":"b"},{"type":"web_search_tool_result","tool_use_id":"a"}],"stop":{"reason":"max_output"}}}]}"#;
        assert_eq!(window_entries_of_line(line), Some(5));
    }
}
