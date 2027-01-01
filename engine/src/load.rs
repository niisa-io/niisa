// SPDX-License-Identifier: AGPL-3.0-only
//! Data files: reading them row by row, with every row checked as write_cells checks a cell, for
//! `load_data` (load_data.rs) and the native bulk load:
//!
//!   niisa load DIR CUBE FILE.csv|FILE.parquet [--replace] [--strict] [--round]
//!
//! niisa_ref/loading.py is the specification. A file (CSV, or Parquet with any column types
//! that convert to text) has one column per dimension of the cube (names as in the model, any
//! order, matched case-insensitively) and a `value` (or `#value`) column. CSV: the separator is
//! the most frequent of comma, semicolon and tab in the header (comma on a tie); a byte order
//! mark is ignored; quoted fields may hold separators, quotes ("") and line breaks; blank lines
//! are skipped. Every row is checked: every element exists (names or aliases), the cell is a
//! leaf, no rule calculates it, the value is a number with no more decimals than the cell's
//! fixed type allows (or, with round, rounded half away from zero to them) and fits in 18
//! digits at its store scale. Empty and zero values clear the cell.
//!
//! Text cells (type text) take the field as written, untrimmed, up to 64 KB of UTF-8; an empty
//! field clears the cell.
//!
//! `niisa load` merges the rows that pass into the cube's existing data (later rows win, file
//! order), or replaces it with --replace, and writes a new `<Cube>.bin` (atomically); rows that
//! fail are counted by reason (with the first few listed) and left out, and with --strict any
//! failure loads nothing. The next engine load (a server start) builds rule results and views
//! from it. Parsing and checking run in parallel.

use crate::key::{Key, Packer};
use crate::meta::{normalise, DimMeta, Meta};
use crate::model::{Model, MAXD};
use rayon::prelude::*;
use serde_json::{json, Map, Value};
use std::collections::HashMap;
use std::io::{Read, Write};
use std::path::Path;
use std::time::Instant;

const MAGIC: &[u8; 8] = b"MOLAPCU2";
const STORE_DIGITS: u32 = 18;
/// Refused rows listed per reason.
pub const SHOW: usize = 5;
pub const DATA_SUFFIXES: [&str; 2] = ["csv", "parquet"];
const SEPARATORS: [char; 3] = [',', ';', '\t'];
pub(crate) const VALUE_COLUMNS: [&str; 2] = ["value", "#value"];

/// Why a row was refused. The text (`reason`) is the key of refused_by_reason.
#[derive(Clone, Debug, PartialEq)]
pub enum Refused {
    Unknown(String),
    Total,
    Rule(String),
    Decimals,
    TooLarge,
    Float,
    NotNumber,
    /// Not a number, but reads as one with a decimal comma (the value): the refusal suggests decimal ','.
    NotNumberComma(String),
    Columns,
    TextTooLong,
    TextAdd,
    /// Security step 2b: a cell the caller may not write.
    NotWritable,
}

impl Refused {
    pub fn reason(&self) -> String {
        match self {
            Refused::Unknown(d) => format!("unknown element in {d}"),
            Refused::Total => "targets a consolidated element".into(),
            Refused::Rule(name) => format!("calculated by rule '{name}'"),
            Refused::Decimals => "more decimals than its type allows".into(),
            Refused::TooLarge => "too large for its type".into(),
            Refused::Float => "float cell (rule results only)".into(),
            Refused::NotNumber | Refused::NotNumberComma(_) => "not a number".into(),
            Refused::Columns => "wrong number of columns".into(),
            Refused::TextTooLong => format!("text over {} bytes", crate::text::MAX_TEXT_BYTES),
            Refused::TextAdd => "text cell (mode 'add' takes numbers)".into(),
            Refused::NotWritable => "a cell you may not write".into(),
        }
    }
}

/// A checked row's cell: a number at its type's scale (0 clears), or text (None clears).
#[derive(Clone, Debug)]
pub enum Cell {
    Num([u32; MAXD], i128),
    Text([u32; MAXD], Option<String>),
}

/// One data row of a file, checked.
pub struct Checked {
    /// The data row in its file, from 1 (the header and blank lines are not counted).
    pub row: usize,
    pub res: Result<Cell, Refused>,
    pub rounded: bool,
    /// The row's fields, kept only when it was refused.
    pub shown: Vec<String>,
}

/// Why a file could not be checked: unreadable (the text completes "File 'x' ..."), empty, or
/// its header lacks a column (what is missing, and the header).
#[derive(Debug)]
pub enum FileError {
    Unreadable(String),
    Empty,
    Columns(String, Vec<String>),
}

impl std::fmt::Display for FileError {
    fn fmt(&self, f: &mut std::fmt::Formatter) -> std::fmt::Result {
        match self {
            FileError::Unreadable(what) => write!(f, "{what}"),
            FileError::Empty => write!(f, "is empty"),
            FileError::Columns(problem, _) => write!(f, "{problem}"),
        }
    }
}

/// What a row is checked against: a cube of a model, and options.
pub struct Checker<'a> {
    pub model: &'a Model,
    pub ci: usize,
    dims: Vec<&'a DimMeta>,
    exact: Vec<HashMap<&'a str, u32>>,
    pub add: bool,
    pub round: bool,
    /// Values are written with a decimal comma (points group thousands).
    pub comma: bool,
    /// Security: the caller's readable elements per position, and its cell rights (taken from
    /// the call's thread when made, since rows may be checked on other threads).
    seen: Vec<Option<Vec<bool>>>,
    rights: Option<crate::rights::CubeRights>,
}

impl<'a> Checker<'a> {
    pub fn new(model: &'a Model, meta: &'a Meta, ci: usize, add: bool, round: bool, comma: bool) -> Checker<'a> {
        let nd = model.cubes[ci].dims.len();
        let dims: Vec<&DimMeta> = model.cubes[ci].dims.iter().map(|&d| &meta.dimensions[d]).collect();
        Checker {
            model,
            ci,
            seen: dims.iter().map(|d| crate::rights::seen_of(d)).collect(),
            rights: crate::rights::cube_rights(&model.cubes[ci].name, &dims),
            dims,
            // Exact names first (the common case), then the normalised names and aliases.
            exact: (0..nd).map(|p| model.dim(ci, p)).map(|d| d.names.iter().enumerate().filter(|(i, _)| !d.deleted[*i]).map(|(i, n)| (n.as_str(), i as u32)).collect()).collect(),
            add,
            round,
            comma,
        }
    }

    fn nd(&self) -> usize {
        self.dims.len()
    }

    /// The dimension columns and the value column of a header, or what is missing.
    pub fn columns(&self, header: &[String]) -> Result<(Vec<usize>, usize), String> {
        let keys: Vec<String> = header.iter().map(|h| normalise(h)).collect();
        let mut cols = Vec::new();
        for p in 0..self.nd() {
            let name = &self.model.dim(self.ci, p).name;
            match keys.iter().position(|k| *k == normalise(name)) {
                Some(i) => cols.push(i),
                None => return Err(format!("has no column for dimension '{name}'")),
            }
        }
        for v in VALUE_COLUMNS {
            if let Some(i) = keys.iter().position(|k| k == v) {
                return Ok((cols, i));
            }
        }
        Err("has no 'value' column".into())
    }

    /// One row's fields (in file column order) checked: (result, rounded).
    pub fn check(&self, fields: &[&str], cols: &[usize], vcol: usize) -> (Result<Cell, Refused>, bool) {
        let (model, ci) = (self.model, self.ci);
        let mut coord = [0u32; MAXD];
        for p in 0..self.nd() {
            let name = fields[cols[p]];
            let hidden = |e: u32| self.seen[p].as_ref().is_some_and(|s| !s.get(e as usize).copied().unwrap_or(true));
            match self.exact[p].get(name).copied().or_else(|| self.dims[p].find(name)) {
                Some(e) if !hidden(e) => coord[p] = e,
                _ => return (Err(Refused::Unknown(model.dim(ci, p).name.clone())), false), // a hidden name is unknown
            }
        }
        let c = &coord[..self.nd()];
        if !model.is_leaf_coord(ci, c) {
            return (Err(Refused::Total), false);
        }
        if self.rights.as_ref().is_some_and(|r| r.level(c) < 2) {
            return (Err(Refused::NotWritable), false);
        }
        // A rule that stets holds the input (4b.2c): the engine routes it to the companion.
        if let Some(ri) = model.winning(ci, c, true).filter(|&ri| model.cubes[ci].rules[ri].stet_ref.is_none()) {
            return (Err(Refused::Rule(model.cubes[ci].rules[ri].name.clone())), false);
        }
        let t = model.cell_type(ci, c);
        let raw = fields[vcol];
        if t.text {
            if self.add {
                return (Err(Refused::TextAdd), false);
            }
            if raw.len() > crate::text::MAX_TEXT_BYTES {
                return (Err(Refused::TextTooLong), false);
            }
            return (Ok(Cell::Text(coord, (!raw.is_empty()).then(|| raw.to_string()))), false);
        }
        if raw.trim().is_empty() {
            return (Ok(Cell::Num(coord, 0)), false);
        }
        if t.float {
            return (Err(Refused::Float), false);
        }
        let parsed = if self.comma {
            comma_to_point(raw).map_or(Err(Refused::NotNumber), |p| parse_number(&p, t.scale, t.store_scale(), self.round))
        } else {
            parse_number(raw, t.scale, t.store_scale(), self.round)
        };
        match parsed {
            Ok((v, rounded)) => (Ok(Cell::Num(coord, v)), rounded),
            Err(Refused::NotNumber) if !self.comma && looks_like_comma(raw) => (Err(Refused::NotNumberComma(raw.to_string())), false),
            Err(why) => (Err(why), false),
        }
    }

    /// Every data row of a file, checked, in file order. Err: the file cannot be read, or its
    /// header lacks a column (the text completes "File 'x' ...").
    pub fn check_file(&self, file: &Path) -> Result<Vec<Checked>, FileError> {
        let mut out = Vec::new();
        self.check_file_each(file, |r| out.push(r))?;
        Ok(out)
    }

    /// Each row of a file checked, in order, handed to `each` (item 5, Dec 13: a load keeps only
    /// what it needs of a row, not every row's check; a Parquet file is read a batch at a time).
    pub fn check_file_each(&self, file: &Path, mut each: impl FnMut(Checked)) -> Result<(), FileError> {
        let is_parquet = file.extension().is_some_and(|e| e.eq_ignore_ascii_case("parquet"));
        if is_parquet {
            return self.check_parquet(file, &mut each);
        }
        for r in self.check_csv(file)? {
            each(r);
        }
        Ok(())
    }

    fn check_csv(&self, file: &Path) -> Result<Vec<Checked>, FileError> {
        let mut bytes = Vec::new();
        std::fs::File::open(file).and_then(|mut f| f.read_to_end(&mut bytes)).map_err(|_| FileError::Unreadable("could not be read".into()))?;
        let text = String::from_utf8(bytes).map_err(|_| FileError::Unreadable("is not UTF-8 text".into()))?;
        let text = text.strip_prefix('\u{feff}').unwrap_or(&text);
        let mut lines = csv_records(text).into_iter();
        let Some(first) = lines.next() else { return Err(FileError::Empty) };
        let sep = separator(first);
        let mut header = Vec::new();
        split_csv_sep(first, sep, &mut header);
        let (cols, vcol) = self.columns(&header).map_err(|e| FileError::Columns(e, header.clone()))?;
        let rows: Vec<&str> = lines.filter(|l| !l.trim().is_empty()).collect();
        Ok(rows
            .par_iter()
            .enumerate()
            .map_init(Vec::new, |fields, (i, line)| {
                split_csv_sep(line, sep, fields);
                let (res, rounded) = if fields.len() != header.len() {
                    (Err(Refused::Columns), false)
                } else {
                    let refs: Vec<&str> = fields.iter().map(|f| f.as_str()).collect();
                    self.check(&refs, &cols, vcol)
                };
                let shown = if res.is_err() { fields.clone() } else { Vec::new() };
                Checked { row: i + 1, res, rounded, shown }
            })
            .collect())
    }

    fn check_parquet(&self, file: &Path, each: &mut dyn FnMut(Checked)) -> Result<(), FileError> {
        use parquet::arrow::arrow_reader::ParquetRecordBatchReaderBuilder;
        let bad = |_| FileError::Unreadable("could not be read as Parquet".into());
        let f = std::fs::File::open(file).map_err(|_| FileError::Unreadable("could not be read".into()))?;
        let reader = ParquetRecordBatchReaderBuilder::try_new(f).and_then(|b| b.with_batch_size(1 << 16).build()).map_err(bad)?;
        let header: Vec<String> = {
            use arrow_array::RecordBatchReader;
            reader.schema().fields().iter().map(|f| f.name().clone()).collect()
        };
        if header.is_empty() {
            return Err(FileError::Empty);
        }
        let (cols, vcol) = self.columns(&header).map_err(|e| FileError::Columns(e, header.clone()))?;
        let mut seen = 0usize;
        for batch in reader {
            let batch = batch.map_err(|_| FileError::Unreadable("could not be read as Parquet".into()))?;
            let text: Vec<arrow_array::ArrayRef> = batch
                .columns()
                .iter()
                .map(|c| arrow_cast::cast(c, &arrow_schema::DataType::Utf8))
                .collect::<Result<_, _>>()
                .map_err(|_| FileError::Unreadable("could not be read as Parquet".into()))?;
            let strs: Vec<&arrow_array::StringArray> = text.iter().map(|a| a.as_any().downcast_ref::<arrow_array::StringArray>().unwrap()).collect();
            let base = seen;
            seen += batch.num_rows();
            let part: Vec<Checked> = (0..batch.num_rows())
                .into_par_iter()
                .map(|r| {
                    use arrow_array::Array;
                    let fields: Vec<&str> = strs.iter().map(|a| if a.is_null(r) { "" } else { a.value(r) }).collect();
                    let (res, rounded) = self.check(&fields, &cols, vcol);
                    let shown = if res.is_err() { fields.iter().map(|f| f.to_string()).collect() } else { Vec::new() };
                    Checked { row: base + r + 1, res, rounded, shown }
                })
                .collect();
            part.into_iter().for_each(&mut *each);
        }
        Ok(())
    }
}

/// A CSV or Parquet file's header only (load_cube): the column names, without reading the rows.
pub fn read_header(file: &Path) -> Result<Vec<String>, FileError> {
    if file.extension().is_some_and(|e| e.eq_ignore_ascii_case("parquet")) {
        use parquet::arrow::arrow_reader::ParquetRecordBatchReaderBuilder;
        let f = std::fs::File::open(file).map_err(|_| FileError::Unreadable("could not be read".into()))?;
        let b = ParquetRecordBatchReaderBuilder::try_new(f).map_err(|_| FileError::Unreadable("could not be read as Parquet".into()))?;
        let header: Vec<String> = b.schema().fields().iter().map(|f| f.name().clone()).collect();
        return if header.is_empty() { Err(FileError::Empty) } else { Ok(header) };
    }
    use std::io::BufRead;
    let f = std::fs::File::open(file).map_err(|_| FileError::Unreadable("could not be read".into()))?;
    let mut first = String::new();
    std::io::BufReader::new(f).read_line(&mut first).map_err(|_| FileError::Unreadable("is not UTF-8 text".into()))?;
    let first = first.strip_prefix('\u{feff}').unwrap_or(&first).trim_end_matches(['\r', '\n']);
    if first.trim().is_empty() {
        return Err(FileError::Empty);
    }
    let mut header = Vec::new();
    split_csv_sep(first, separator(first), &mut header);
    Ok(header)
}

/// A whole CSV or Parquet file as text: its header and rows (load_dimension, 8b).
pub fn read_table(file: &Path) -> Result<(Vec<String>, Vec<Vec<String>>), FileError> {
    if file.extension().is_some_and(|e| e.eq_ignore_ascii_case("parquet")) {
        use parquet::arrow::arrow_reader::ParquetRecordBatchReaderBuilder;
        let bad = |_| FileError::Unreadable("could not be read as Parquet".into());
        let f = std::fs::File::open(file).map_err(|_| FileError::Unreadable("could not be read".into()))?;
        let reader = ParquetRecordBatchReaderBuilder::try_new(f).and_then(|b| b.build()).map_err(bad)?;
        let header: Vec<String> = {
            use arrow_array::RecordBatchReader;
            reader.schema().fields().iter().map(|f| f.name().clone()).collect()
        };
        let mut rows = Vec::new();
        for batch in reader {
            let batch = batch.map_err(|_| FileError::Unreadable("could not be read as Parquet".into()))?;
            let text: Vec<arrow_array::ArrayRef> = batch.columns().iter().map(|c| arrow_cast::cast(c, &arrow_schema::DataType::Utf8))
                .collect::<Result<_, _>>().map_err(|_| FileError::Unreadable("could not be read as Parquet".into()))?;
            let strs: Vec<&arrow_array::StringArray> = text.iter().map(|a| a.as_any().downcast_ref::<arrow_array::StringArray>().unwrap()).collect();
            for r in 0..batch.num_rows() {
                use arrow_array::Array;
                rows.push(strs.iter().map(|a| if a.is_null(r) { String::new() } else { a.value(r).to_string() }).collect());
            }
        }
        return Ok((header, rows));
    }
    let mut bytes = Vec::new();
    std::fs::File::open(file).and_then(|mut f| f.read_to_end(&mut bytes)).map_err(|_| FileError::Unreadable("could not be read".into()))?;
    let text = String::from_utf8(bytes).map_err(|_| FileError::Unreadable("is not UTF-8 text".into()))?;
    let text = text.strip_prefix('\u{feff}').unwrap_or(&text);
    let mut lines = csv_records(text).into_iter();
    let Some(first) = lines.next() else { return Err(FileError::Empty) };
    let sep = separator(first);
    let mut header = Vec::new();
    split_csv_sep(first, sep, &mut header);
    let mut rows = Vec::new();
    for line in lines.filter(|l| !l.trim().is_empty()) {
        let mut fields = Vec::new();
        split_csv_sep(line, sep, &mut fields);
        rows.push(fields);
    }
    Ok((header, rows))
}

/// The memory a load takes per row while it runs, in bytes: rows checked, the cells planned, and
/// their history (measured at about 530 bytes a row loading 1M rows into two dimensions; Dec 13,
/// after rows kept compact and history from borrowed entries: about 520 a row loading 2M rows
/// into five dimensions, 600 before).
pub const LOAD_BYTES_PER_ROW: u64 = 600;

/// About how many rows a file holds, before reading it: Parquet records its row count; for CSV,
/// the file's size over the average length of the lines in its first 64 KB.
pub fn estimate_rows(file: &Path) -> u64 {
    if file.extension().is_some_and(|e| e.eq_ignore_ascii_case("parquet")) {
        use parquet::file::reader::{FileReader, SerializedFileReader};
        return std::fs::File::open(file)
            .ok()
            .and_then(|f| SerializedFileReader::new(f).ok())
            .map_or(0, |r| r.metadata().file_metadata().num_rows().max(0) as u64);
    }
    let Ok(size) = std::fs::metadata(file).map(|m| m.len()) else { return 0 };
    let mut head = vec![0u8; 65536];
    let n = std::fs::File::open(file).and_then(|mut f| f.read(&mut head)).unwrap_or(0);
    let lines = head[..n].iter().filter(|&&b| b == b'\n').count().max(1) as u64;
    size * lines / (n.max(1) as u64)
}

/// Refuse a load that would take the process past its memory limit (memory.rs): the problem
/// text, or None when it fits.
pub fn admit(rows: u64, what: &str) -> Option<String> {
    let need = rows.saturating_mul(LOAD_BYTES_PER_ROW);
    // Dec 9: the footprint (resident plus compressed on macOS, as Activity Monitor shows it):
    // an idle server's resident memory there falls to a few MB once macOS compresses it.
    let held = crate::memory::footprint_bytes();
    let (limit, source) = crate::memory::limit();
    (held.saturating_add(need) > limit).then(|| {
        format!("Loading {what} needs about {} MB of memory (about {rows} rows), but the server already holds {} MB of its {} MB limit ({source}), so nothing was loaded.",
                crate::memory::mb(need), crate::memory::mb(held), crate::memory::mb(limit))
    })
}

/// The records of a CSV text: lines, except that a line break inside quotes stays in its record.
pub(crate) fn csv_records(text: &str) -> Vec<&str> {
    let mut out = Vec::new();
    let mut start = 0;
    let mut quoted = false;
    for (i, b) in text.bytes().enumerate() {
        match b {
            b'"' => quoted = !quoted,
            b'\n' if !quoted => {
                out.push(text[start..i].strip_suffix('\r').unwrap_or(&text[start..i]));
                start = i + 1;
            }
            _ => {}
        }
    }
    if start < text.len() {
        out.push(text[start..].strip_suffix('\r').unwrap_or(&text[start..]));
    }
    out
}

/// The most frequent separator outside quotes in a header line; comma on a tie.
fn separator(header: &str) -> char {
    let mut counts = [0usize; 3];
    let mut quoted = false;
    for ch in header.chars() {
        if ch == '"' {
            quoted = !quoted;
        } else if !quoted {
            if let Some(i) = SEPARATORS.iter().position(|&s| s == ch) {
                counts[i] += 1;
            }
        }
    }
    let mut best = 0;
    for i in 1..3 {
        if counts[i] > counts[best] {
            best = i;
        }
    }
    SEPARATORS[best]
}

/// A number written with a decimal comma, rewritten with a decimal point and no grouping, or None
/// when it is not written that way: '1.234,5' -> '1234.5' (loading.py comma_to_point). The whole
/// part is digits, or groups of three after one to three digits, separated by points.
pub fn comma_to_point(raw: &str) -> Option<String> {
    let t = raw.trim();
    let (sign, rest) = match t.strip_prefix(['+', '-']) {
        Some(r) => (&t[..1], r),
        None => ("", t),
    };
    let (body, exponent) = match rest.find(['e', 'E']) {
        Some(i) => {
            let e = &rest[i + 1..];
            let digits = e.strip_prefix(['+', '-']).unwrap_or(e);
            if digits.is_empty() || !digits.bytes().all(|b| b.is_ascii_digit()) {
                return None;
            }
            (&rest[..i], &rest[i..])
        }
        None => (rest, ""),
    };
    let (whole, fraction) = match body.split_once(',') {
        Some((w, f)) => (w, Some(f)),
        None => (body, None),
    };
    let digits = |s: &str| s.bytes().all(|b| b.is_ascii_digit());
    if whole.contains('.') {
        let mut groups = whole.split('.');
        let first = groups.next().unwrap();
        if first.is_empty() || first.len() > 3 || !digits(first) || !groups.all(|g| g.len() == 3 && digits(g)) {
            return None;
        }
    } else if !digits(whole) {
        return None;
    }
    if fraction.is_some_and(|f| !digits(f)) {
        return None;
    }
    Some(format!("{sign}{}{}{exponent}", whole.replace('.', ""), fraction.map_or(String::new(), |f| format!(".{f}"))))
}

/// A value refused as not a number that reads as one with a decimal comma (loading.py looks_like_comma).
fn looks_like_comma(raw: &str) -> bool {
    raw.contains(',') && comma_to_point(raw).is_some_and(|p| !matches!(parse_number(&p, 0, 0, true), Err(Refused::NotNumber)))
}

/// A decimal string (optionally signed, with an exponent) as an integer at `scale` decimals and
/// whether it was rounded: loading.py parse_number. Rounding is half away from zero.
pub fn parse_number(text: &str, scale: u32, store_scale: u32, round: bool) -> Result<(i128, bool), Refused> {
    let t = text.trim();
    let (mantissa, exp) = match t.find(['e', 'E']) {
        Some(i) => {
            let e = &t[i + 1..];
            let digits = e.strip_prefix(['+', '-']).unwrap_or(e);
            if digits.is_empty() || !digits.bytes().all(|b| b.is_ascii_digit()) {
                return Err(Refused::NotNumber);
            }
            // Exponents past any cell's range only need their sign.
            let v: i64 = digits.parse().unwrap_or(i64::MAX / 4).min(1 << 40);
            (&t[..i], if e.starts_with('-') { -v } else { v })
        }
        None => (t, 0),
    };
    let (neg, body) = match mantissa.strip_prefix('-') {
        Some(rest) => (true, rest),
        None => (false, mantissa.strip_prefix('+').unwrap_or(mantissa)),
    };
    let (int_part, frac_part) = body.split_once('.').unwrap_or((body, ""));
    if (int_part.is_empty() && frac_part.is_empty()) || !int_part.bytes().chain(frac_part.bytes()).all(|b| b.is_ascii_digit()) {
        return Err(Refused::NotNumber);
    }
    // The number is digits x 10^e.
    let all = format!("{int_part}{frac_part}");
    let digits = all.trim_start_matches('0');
    if digits.is_empty() {
        return Ok((0, false));
    }
    let e = exp - frac_part.len() as i64;
    let adjusted = digits.len() as i64 - 1 + e;
    if adjusted >= STORE_DIGITS as i64 {
        return Err(Refused::TooLarge);
    }
    let scale_i = scale as i64;
    let (magnitude, rounded): (i128, bool) = if adjusted < -scale_i - 1 {
        // Every digit is below half the last place.
        if !round {
            return Err(Refused::Decimals);
        }
        (0, true)
    } else {
        let shift = e + scale_i;
        if shift >= 0 {
            let v: i128 = digits.parse().map_err(|_| Refused::TooLarge)?;
            (v.checked_mul(10i128.checked_pow(shift as u32).ok_or(Refused::TooLarge)?).ok_or(Refused::TooLarge)?, false)
        } else {
            let cut = (-shift) as usize; // at most digits.len(), as adjusted >= -scale - 1
            let (keep, dropped) = digits.split_at(digits.len() - cut);
            let exact = dropped.bytes().all(|b| b == b'0');
            if !exact && !round {
                return Err(Refused::Decimals);
            }
            let mut v: i128 = if keep.is_empty() { 0 } else { keep.parse().map_err(|_| Refused::TooLarge)? };
            if !exact && dropped.as_bytes()[0] >= b'5' {
                v += 1;
            }
            (v, !exact)
        }
    };
    if magnitude.checked_mul(10i128.pow(store_scale - scale)).is_none_or(|s| s >= 10i128.pow(STORE_DIGITS)) {
        return Err(Refused::TooLarge);
    }
    Ok((if neg { -magnitude } else { magnitude }, rounded))
}

/// Split one CSV line on commas (quotes allowed, "" inside quotes is a quote).
pub(crate) fn split_csv(line: &str, out: &mut Vec<String>) {
    split_csv_sep(line, ',', out)
}

/// Split one CSV line on `sep`.
pub(crate) fn split_csv_sep(line: &str, sep: char, out: &mut Vec<String>) {
    out.clear();
    let mut field = String::new();
    let mut quoted = false;
    let mut chars = line.chars().peekable();
    while let Some(ch) = chars.next() {
        if ch == '"' && quoted && chars.peek() == Some(&'"') {
            field.push('"');
            chars.next();
        } else if ch == '"' {
            quoted = !quoted;
        } else if ch == sep && !quoted {
            out.push(std::mem::take(&mut field));
        } else {
            field.push(ch);
        }
    }
    out.push(field);
}

/// The engine model and names of a directory as its commits left it.
pub fn current(dir: &Path) -> Result<(Model, Meta), String> {
    let recovered = crate::persist::recover_with(dir, false)?;
    let (mut model, meta) = match crate::persist::current_model(dir, &recovered.doc.structure)? {
        Some((text, api, _)) => (Model::from_text(&text)?, Meta::from_value(api)?),
        None => (Model::load(&dir.join("model.json"))?, Meta::load(&dir.join("api.json"))?),
    };
    model.reshapes = std::sync::Arc::new(recovered.doc.reshape_list()?); // Dec 6: older files are read through these
    Ok((model, meta))
}

/// `decimal`: the file's decimal separator (None: the model's decimal setting).
pub fn load(dir: &Path, cube_name: &str, file: &Path, replace: bool, strict: bool, round: bool, decimal: Option<char>) -> Result<Value, String> {
    let start = Instant::now();
    // With committed structure changes (8a.3, 8a.4): cubes and dimensions added through MCP.
    let (model, meta) = current(dir)?;
    let ci = model.cube_index(cube_name).ok_or(format!("no cube '{cube_name}'"))?;
    if let Some(problem) = admit(estimate_rows(file), &format!("{}", file.display())) {
        return Err(format!("{problem} Load the rows in parts, or set NIISA_MEMORY_LIMIT higher."));
    }
    let cube = &model.cubes[ci];
    let nd = cube.dims.len();
    let packer = Packer::new(&(0..nd).map(|p| model.dim(ci, p).n()).collect::<Vec<_>>());
    if packer.bits > 128 {
        return Err("the cube's coordinates do not fit in 128 bits".into());
    }
    let checker = Checker::new(&model, &meta, ci, false, round, decimal.unwrap_or(meta.settings.decimal) == ',');
    let rows = checker.check_file(file).map_err(|e| format!("{}: the file {e}", file.display()))?;
    let check_secs = start.elapsed().as_secs_f64();
    let n_rows = rows.len();

    let mut refused: Map<String, Value> = Map::new();
    let mut n_refused = 0usize;
    let mut n_rounded = 0usize;
    let mut good: Vec<(u128, i64)> = Vec::with_capacity(rows.len());
    let mut good_text: Vec<(Vec<u32>, Option<String>)> = Vec::new();
    for r in rows {
        match r.res {
            Ok(Cell::Num(c, v)) => {
                let t = model.cell_type(ci, &c[..nd]);
                good.push((u128::pack(&packer, &c[..nd]), (v * 10i128.pow(t.store_scale() - t.scale)) as i64));
                n_rounded += r.rounded as usize;
            }
            Ok(Cell::Text(c, v)) => good_text.push((c[..nd].to_vec(), v)),
            Err(why) => {
                n_refused += 1;
                let entry = refused.entry(why.reason()).or_insert_with(|| json!({"rows": 0, "first": []}));
                entry["rows"] = json!(entry["rows"].as_u64().unwrap() + 1);
                let first = entry["first"].as_array_mut().unwrap();
                if first.len() < SHOW {
                    first.push(json!({"row": r.row, "values": r.shown}));
                }
            }
        }
    }
    if strict && n_refused > 0 {
        return Err(format!("{n_refused} rows refused, nothing loaded (--strict): {}", Value::Object(refused)));
    }

    // Merge: existing cells first, then the file's rows in order; the last value of a cell wins
    // (a stable sort by packed coordinate keeps file order among equal keys).
    let merge_start = Instant::now();
    // The base with its segments (segments.rs); a replacing load writes a base past them all.
    let stem = model.file_stem(ci);
    crate::segments::tidy(dir)?; // the lock is held (current)
    let upto = crate::segments::confirmed(dir);
    let (cells, through) = if replace { (Vec::new(), crate::segments::newest(dir, &stem, upto)?) } else { read_cube(dir, &model, ci, &packer, upto)? };
    let existing = cells.len();
    let n_good = good.len();
    let merged = merge_sorted(cells, good);
    let merge_secs = merge_start.elapsed().as_secs_f64();
    let write_start = Instant::now();
    write_base(dir, &model, ci, &packer, &merged, through)?;
    let (mut texts, text_through) = if replace { (Default::default(), crate::segments::newest(dir, &stem, upto)?) } else { crate::text::read_cube(dir, &stem, upto, (&model.reshapes, ci))? };
    let texts_before = texts.len();
    for (k, v) in &good_text {
        match v {
            Some(s) => texts.insert(k.clone(), s.clone()),
            None => texts.remove(k),
        };
    }
    crate::text::write_base(dir, &stem, &texts, text_through, (&model.reshapes, ci))?;
    crate::manifest::update(dir, &Default::default())?;
    let write_secs = write_start.elapsed().as_secs_f64();
    let mut report = json!({
        "cube": cube.name,
        "rows": n_rows,
        "loaded": n_good + good_text.len(),
        "refused": n_refused,
        "refused_by_reason": refused,
        "cells_before": existing + texts_before,
        "cells_after": merged.len() + texts.len(),
        "seconds": {"read_and_check": check_secs, "merge": merge_secs, "write_file": write_secs, "total": start.elapsed().as_secs_f64()},
        "threads": rayon::current_num_threads(),
    });
    if round {
        report["rounded"] = json!(n_rounded);
    } else if report["refused_by_reason"].get("more decimals than its type allows").is_some() {
        report["suggestion"] = json!("Pass --round to round values to the cells' decimals (half away from zero).");
    }
    Ok(report)
}

/// Sort cells by key, keeping the last of each key in input order (a stable sort), and drop
/// empty cells.
fn last_wins(mut cells: Vec<(u128, i64)>) -> Vec<(u128, i64)> {
    cells.par_sort_by_key(|c| c.0);
    let mut merged: Vec<(u128, i64)> = Vec::with_capacity(cells.len());
    for (n, c) in cells.iter().enumerate() {
        let last = cells.get(n + 1).map_or(true, |d| d.0 != c.0);
        if last && c.1 != 0 {
            merged.push(*c);
        }
    }
    merged
}

/// A data file's header: MOLAPCU2 (24 bytes) or MOLAPCU3, which adds the last segment the
/// file holds (`through`, u64; segments.rs).
pub(crate) struct Header {
    pub nd: usize,
    pub rows: usize,
    pub scale: u32,
    pub through: u64,
    /// Where the coordinate columns start.
    pub at: usize,
}

pub(crate) fn header(bytes: &[u8], path: &Path) -> Result<Header, String> {
    header_of(&bytes[..bytes.len().min(32)], bytes.len(), path)
}

/// A header from a file's first bytes (`head`, up to 32) and its length.
fn header_of(head: &[u8], len: usize, path: &Path) -> Result<Header, String> {
    let bad = || format!("{}: not a current engine data file (re-export it first)", path.display());
    if head.len() < 24 {
        return Err(bad());
    }
    let (through, at) = match &head[..8] {
        b"MOLAPCU2" => (0, 24),
        b"MOLAPCU3" if head.len() >= 32 => (u64::from_le_bytes(head[24..32].try_into().unwrap()), 32),
        _ => return Err(bad()),
    };
    let h = Header {
        nd: u32::from_le_bytes(head[8..12].try_into().unwrap()) as usize,
        rows: u64::from_le_bytes(head[12..20].try_into().unwrap()) as usize,
        scale: u32::from_le_bytes(head[20..24].try_into().unwrap()),
        through,
        at,
    };
    if len < h.at + h.rows * (h.nd * 4 + 8) {
        return Err(format!("{}: the file is shorter than its header says", path.display()));
    }
    Ok(h)
}

/// The cells of one data file as written (a segment's zeros kept), and its header.
/// The reshapes a cube file written at `written` (a base's `through`, a segment's number) is read
/// through (Dec 6), checked against the file's number of dimensions.
pub(crate) fn file_steps<'a>(model: &'a Model, ci: usize, written: u64, nd: usize, path: &Path) -> Result<Vec<&'a crate::structure::Reshape>, String> {
    let steps = crate::structure::reshapes_after(&model.reshapes, ci, written);
    let want = steps.first().map_or(model.ndims(ci), |r| r.old_len());
    if nd != want {
        return Err(format!("{}: header does not match the model", path.display()));
    }
    Ok(steps)
}

/// A cube file's cells, packed in the cube's shape now; `written`: a segment's number (None for
/// a base, whose header says).
fn read_file_cells(path: &Path, model: &Model, ci: usize, packer: &Packer, written: Option<u64>) -> Result<(Vec<(u128, i64)>, Header), String> {
    let mut bytes = Vec::new();
    std::fs::File::open(path).and_then(|mut f| f.read_to_end(&mut bytes)).map_err(|e| format!("{}: {e}", path.display()))?;
    crate::integrity::check_bytes(path, &bytes)?;
    let h = header(&bytes, path)?;
    let nd = h.nd;
    let steps = file_steps(model, ci, written.unwrap_or(h.through), nd, path)?;
    let rows = h.rows;
    let col = |p: usize, r: usize| u32::from_le_bytes(bytes[h.at + (p * rows + r) * 4..][..4].try_into().unwrap());
    let vbase = h.at + nd * rows * 4;
    let cells = (0..rows)
        .into_par_iter()
        .filter_map(|r| {
            let mut c = [0u32; MAXD];
            for (p, slot) in c.iter_mut().enumerate().take(nd) {
                *slot = col(p, r);
            }
            let v = i64::from_le_bytes(bytes[vbase + r * 8..][..8].try_into().unwrap());
            if steps.is_empty() {
                return Some((u128::pack(packer, &c[..nd]), v));
            }
            crate::structure::reshape_forward(&steps, &c[..nd]).map(|t| (u128::pack(packer, &t), v))
        })
        .collect();
    Ok((cells, h))
}

/// The base's `through` and row count, from its header only (0, 0 without a base).
pub(crate) fn base_header(path: &Path) -> Result<(u64, usize), String> {
    let mut head = [0u8; 32];
    let n = match std::fs::File::open(path) {
        Ok(mut f) => f.read(&mut head).map_err(|e| format!("{}: {e}", path.display()))?,
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => return Ok((0, 0)),
        Err(e) => return Err(format!("{}: {e}", path.display())),
    };
    let rows = if n >= 20 { u64::from_le_bytes(head[12..20].try_into().unwrap()) as usize } else { 0 };
    Ok((if n >= 32 && &head[..8] == b"MOLAPCU3" { u64::from_le_bytes(head[24..32].try_into().unwrap()) } else { 0 }, rows))
}

/// A cube's stored numbers: the base, then its segments in order (segments.rs), the last value
/// of each cell kept and empty cells dropped, sorted by key; and the newest segment read (the
/// `through` of a base written from them). Segments up to `upto` (segments::list).
pub fn read_cube(dir: &Path, model: &Model, ci: usize, packer: &Packer, upto: u64) -> Result<(Vec<(u128, i64)>, u64), String> {
    let stem = model.file_stem(ci);
    let path = dir.join(format!("{stem}.bin"));
    let (base, mut through) = if path.exists() {
        let (c, h) = read_file_cells(&path, model, ci, packer, None)?;
        (c, h.through)
    } else {
        (Vec::new(), 0)
    };
    let mut changes = Vec::new();
    for (seq, p) in crate::segments::list(dir, &stem, "bin", through, upto)? {
        changes.extend(read_file_cells(&p, model, ci, packer, Some(seq))?.0);
        through = seq;
    }
    Ok((merge_sorted(base, changes), through))
}

/// A sorted base with changes over it (later changes win, 0 clears a cell): the changes sorted
/// alone, then one pass over both, so a fold costs a sort of the segments, not of the cube. A
/// base that is not sorted (an older export) is sorted first.
fn merge_sorted(mut base: Vec<(u128, i64)>, mut changes: Vec<(u128, i64)>) -> Vec<(u128, i64)> {
    if !base.par_windows(2).all(|w| w[0].0 < w[1].0) {
        base = last_wins(base);
    }
    if changes.is_empty() {
        base.retain(|c| c.1 != 0);
        return base;
    }
    changes.par_sort_by_key(|c| c.0); // stable: the last of each key stays last
    let mut out = Vec::with_capacity(base.len() + changes.len());
    let (mut i, mut j) = (0, 0);
    while i < base.len() || j < changes.len() {
        if j < changes.len() && (i == base.len() || changes[j].0 <= base[i].0) {
            let k = changes[j].0;
            while j + 1 < changes.len() && changes[j + 1].0 == k {
                j += 1;
            }
            if i < base.len() && base[i].0 == k {
                i += 1;
            }
            if changes[j].1 != 0 {
                out.push(changes[j]);
            }
            j += 1;
        } else {
            if base[i].1 != 0 {
                out.push(base[i]);
            }
            i += 1;
        }
    }
    out
}

/// Check a cube's base and its segments up to `upto` (integrity.rs) before a start reads them.
pub fn verify_cube(dir: &Path, model: &Model, ci: usize, upto: u64) -> Result<(), String> {
    let stem = model.file_stem(ci);
    let base = dir.join(format!("{stem}.bin"));
    if base.exists() {
        crate::integrity::verify_once(&base)?;
    }
    for (_, p) in crate::segments::list(dir, &stem, "bin", base_header(&base)?.0, upto)? {
        crate::integrity::verify_once(&p)?;
    }
    Ok(())
}

/// The cells of a cube's segments after its base, in order (a 0 clears a cell): what a start
/// applies over the base (engine.rs). Coordinates flat, `nd` a cell, beside the stored values.
pub fn segment_cells(dir: &Path, model: &Model, ci: usize, upto: u64) -> Result<(Vec<u32>, Vec<i64>), String> {
    let stem = model.file_stem(ci);
    let nd = model.ndims(ci);
    let (through, _) = base_header(&dir.join(format!("{stem}.bin")))?;
    let (mut coords, mut values) = (Vec::new(), Vec::new());
    for (seq, p) in crate::segments::list(dir, &stem, "bin", through, upto)? {
        let mut bytes = Vec::new();
        std::fs::File::open(&p).and_then(|mut f| f.read_to_end(&mut bytes)).map_err(|e| format!("{}: {e}", p.display()))?;
        let h = header(&bytes, &p)?;
        let steps = file_steps(model, ci, seq, h.nd, &p)?; // Dec 6: a segment written before a reshape
        let vbase = h.at + h.nd * h.rows * 4;
        if steps.is_empty() {
            let at = coords.len();
            coords.resize(at + h.rows * nd, 0);
            for q in 0..nd {
                for r in 0..h.rows {
                    coords[at + r * nd + q] = u32::from_le_bytes(bytes[h.at + (q * h.rows + r) * 4..][..4].try_into().unwrap());
                }
            }
            values.extend((0..h.rows).map(|r| i64::from_le_bytes(bytes[vbase + r * 8..][..8].try_into().unwrap())));
            continue;
        }
        let mut c = vec![0u32; h.nd];
        for r in 0..h.rows {
            for (q, slot) in c.iter_mut().enumerate() {
                *slot = u32::from_le_bytes(bytes[h.at + (q * h.rows + r) * 4..][..4].try_into().unwrap());
            }
            if let Some(t) = crate::structure::reshape_forward(&steps, &c) {
                coords.extend_from_slice(&t);
                values.push(i64::from_le_bytes(bytes[vbase + r * 8..][..8].try_into().unwrap()));
            }
        }
    }
    Ok((coords, values))
}

/// Write a cube's base over its segments up to `through` (all read into `cells`), then delete
/// those segments.
fn write_base(dir: &Path, model: &Model, ci: usize, packer: &Packer, cells: &[(u128, i64)], through: u64) -> Result<(), String> {
    let stem = model.file_stem(ci);
    let through = shape_through(model, ci, through);
    write_bin_through(&dir.join(format!("{stem}.bin")), model.ndims(ci), model.cubes[ci].scale, packer, cells, through)?;
    crate::segments::drop_through(dir, &stem, "bin", through)
}

/// A base's `through`, raised to its cube's last reshape (Dec 6): a base is written in the
/// cube's shape now, and its `through` says which shape it has. Segments up to it are in the
/// base (none comes between the newest one read and the reshape: segments are written at
/// checkpoints, which come after).
pub fn shape_through(model: &Model, ci: usize, through: u64) -> u64 {
    model.reshapes.iter().filter(|r| r.cube == ci).map(|r| r.version).fold(through, u64::max)
}

/// A cube's whole file written from memory (Nov 28: link cubes after a fill; their values come
/// from other models, not from commits, so no checkpoint writes them, and every restart refilled
/// them and recalculated the rules that read them).
pub fn write_cube_cells(dir: &Path, model: &Model, ci: usize, cells: &[(Vec<u32>, i64)]) -> Result<(), String> {
    let nd = model.ndims(ci);
    let packer = Packer::new(&(0..nd).map(|p| model.dim(ci, p).n()).collect::<Vec<_>>());
    let mut packed: Vec<(u128, i64)> = cells.iter().map(|(c, v)| (<u128 as crate::key::Key>::pack(&packer, c), *v)).collect();
    packed.par_sort_unstable_by_key(|c| c.0);
    write_base(dir, model, ci, &packer, &packed, crate::segments::confirmed(dir))?;
    crate::manifest::set(dir, &format!("{}.bin", model.file_stem(ci)), true)
}

/// Set cells in a cube's data file (later changes win; 0 clears a cell), rewriting its base with
/// its segments folded in. For structure commits' attribute cells.
pub fn merge_into_bin(dir: &Path, model: &Model, ci: usize, packer: &Packer, changes: Vec<(u128, i64)>) -> Result<(), String> {
    let (cells, through) = read_cube(dir, model, ci, packer, crate::segments::confirmed(dir))?;
    write_base(dir, model, ci, packer, &merge_sorted(cells, changes), through)
}

/// A checkpoint's cells for one cube (later changes win; 0 clears a cell) as segment `seq`, then
/// a fold when the cube's segments pass `MAX_SEGMENTS` or a quarter of its base's cells. True
/// when it folded.
pub fn write_segment(dir: &Path, model: &Model, ci: usize, packer: &Packer, seq: u64, changes: Vec<(u128, i64)>) -> Result<bool, String> {
    let stem = model.file_stem(ci);
    let nd = model.ndims(ci);
    let mut cells = changes;
    cells.par_sort_by_key(|c| c.0); // stable: the last of each key wins
    let mut kept: Vec<(u128, i64)> = Vec::with_capacity(cells.len());
    for (n, c) in cells.iter().enumerate() {
        if cells.get(n + 1).map_or(true, |d| d.0 != c.0) {
            kept.push(*c);
        }
    }
    let bytes = crate::integrity::seal_bin(bin_bytes(b"MOLAPCU2", nd, model.cubes[ci].scale, packer, &kept, None));
    crate::segments::write(dir, &stem, seq, "bin", &bytes)?;
    crash_point("segment-written");
    let (through, base_rows) = base_header(&dir.join(format!("{stem}.bin")))?;
    let segs = crate::segments::list(dir, &stem, "bin", through, seq)?;
    let mut seg_rows = 0usize;
    for (_, p) in &segs {
        seg_rows += base_header(p)?.1;
    }
    if segs.len() > crate::segments::MAX_SEGMENTS || seg_rows * 4 > base_rows {
        fold(dir, model, ci, packer, seq)?;
        return Ok(true);
    }
    Ok(false)
}

/// Fold a cube's segments up to `upto` into a new base (item 5, Dec 13). Streamed from the
/// files when it can be (`fold_streamed`): the whole cube was read into memory, merged into a
/// second copy and written from a third (in the billion-cell load a fold at 230M cells, a
/// 6.4 GB base, peaked at 22.6 GB). Otherwise, and with NIISA_FOLD_IN_MEMORY=1, in memory as
/// before. NIISA_CHECK_FOLD=1 reads the cube both ways and compares.
fn fold(dir: &Path, model: &Model, ci: usize, packer: &Packer, upto: u64) -> Result<(), String> {
    let in_memory = |reason: &str| -> Result<(), String> {
        let (all, through) = read_cube(dir, model, ci, packer, upto)?;
        crate::log::event(crate::log::Level::Debug, "fold", json!({"cube": model.cubes[ci].name, "streamed": false, "why": reason, "cells": all.len()}));
        write_base(dir, model, ci, packer, &all, through)
    };
    if std::env::var("NIISA_FOLD_IN_MEMORY").is_ok_and(|v| v == "1") {
        return in_memory("NIISA_FOLD_IN_MEMORY");
    }
    let check = std::env::var("NIISA_CHECK_FOLD").is_ok_and(|v| v == "1");
    let want = if check { Some(read_cube(dir, model, ci, packer, upto)?) } else { None };
    let start = Instant::now();
    match fold_streamed(dir, model, ci, packer, upto)? {
        Fold::Written { through, rows } => {
            crate::log::event(crate::log::Level::Debug, "fold", json!({"cube": model.cubes[ci].name, "streamed": true, "cells": rows, "seconds": start.elapsed().as_secs_f64()}));
            if let Some(want) = want {
                let got = read_cube(dir, model, ci, packer, upto)?;
                assert!(got.0 == want.0, "NIISA_CHECK_FOLD: {} streamed fold differs ({} cells, in memory {})", model.cubes[ci].name, got.0.len(), want.0.len());
            }
            crate::segments::drop_through(dir, &model.file_stem(ci), "bin", through)
        }
        Fold::Cannot(reason) => in_memory(reason),
    }
}

enum Fold {
    /// The new base is in place, holding segments through `through`.
    Written { through: u64, rows: usize },
    /// Nothing written: a file was written before a reshape of its cube, or is not in key order.
    Cannot(&'static str),
}

/// Rows read from a cube file at a time, per column.
const FOLD_CHUNK: usize = 1 << 16;

/// A cube file's columns read a chunk of rows at a time (item 5, Dec 13): each coordinate
/// column and the values from their own place in the file, so a reader holds a chunk, not the
/// file (the fold and a start read whole bases this way).
pub(crate) struct Chunks {
    cols: Vec<std::fs::File>, // the nd coordinate columns, then the values
    left: usize,
    buf: Vec<u8>,
    /// The chunk's coordinates, nd a row, and its values.
    pub coords: Vec<u32>,
    pub vals: Vec<i64>,
}

impl Chunks {
    /// A file whose columns start at `at` and hold `rows` rows of `nd` coordinates.
    pub(crate) fn open(path: &Path, at: usize, nd: usize, rows: usize) -> Result<Chunks, String> {
        use std::io::{Seek, SeekFrom};
        let io = |e: std::io::Error| format!("{}: {e}", path.display());
        let mut cols = Vec::with_capacity(nd + 1);
        for p in 0..=nd {
            let mut g = std::fs::File::open(path).map_err(io)?;
            g.seek(SeekFrom::Start((at + p * rows * 4) as u64)).map_err(io)?;
            cols.push(g);
        }
        Ok(Chunks { cols, left: rows, buf: Vec::new(), coords: Vec::new(), vals: Vec::new() })
    }

    /// The next chunk into `coords` and `vals`; false when the file is read.
    pub(crate) fn next(&mut self) -> Result<bool, String> {
        if self.left == 0 {
            return Ok(false);
        }
        let n = self.left.min(FOLD_CHUNK);
        let nd = self.cols.len() - 1;
        self.coords.resize(n * nd, 0);
        for p in 0..nd {
            self.buf.resize(n * 4, 0);
            self.cols[p].read_exact(&mut self.buf).map_err(|e| e.to_string())?;
            for (r, b) in self.buf.chunks_exact(4).enumerate() {
                self.coords[r * nd + p] = u32::from_le_bytes(b.try_into().unwrap());
            }
        }
        self.buf.resize(n * 8, 0);
        self.cols[nd].read_exact(&mut self.buf).map_err(|e| e.to_string())?;
        self.vals.clear();
        self.vals.extend(self.buf.chunks_exact(8).map(|b| i64::from_le_bytes(b.try_into().unwrap())));
        self.left -= n;
        Ok(true)
    }
}

/// A file's header from its first bytes (MOLAPCU2 and MOLAPCU3; Err for any other kind).
pub(crate) fn file_header(path: &Path) -> Result<Header, String> {
    let io = |e: std::io::Error| format!("{}: {e}", path.display());
    let mut f = std::fs::File::open(path).map_err(io)?;
    let len = f.metadata().map_err(io)?.len() as usize;
    let mut head = vec![0u8; len.min(32)];
    f.read_exact(&mut head).map_err(io)?;
    header_of(&head, len, path)
}

/// One cube file read in key order a chunk at a time, packed with the cube's packer now (a
/// dimension that grew keeps the order: the last dimension is in the highest bits whatever the
/// widths).
struct FileRows {
    chunks: Chunks,
    keys: Vec<u128>,
    at: usize,
    last: Option<u128>,
    /// Each dimension's elements: a coordinate past them is refused.
    sizes: Vec<u32>,
}

impl FileRows {
    /// The file and its header, or why it cannot be streamed.
    fn open(path: &Path, model: &Model, ci: usize, written: Option<u64>) -> Result<Result<(FileRows, Header), &'static str>, String> {
        let mut magic = [0u8; 8];
        if std::fs::File::open(path).and_then(|mut f| f.read_exact(&mut magic)).is_err() || !matches!(&magic, b"MOLAPCU2" | b"MOLAPCU3") {
            return Ok(Err("an older format"));
        }
        let h = file_header(path)?;
        if !file_steps(model, ci, written.unwrap_or(h.through), h.nd, path)?.is_empty() {
            return Ok(Err("written before a reshape"));
        }
        let chunks = Chunks::open(path, h.at, h.nd, h.rows)?;
        let sizes = (0..model.ndims(ci)).map(|p| model.dim(ci, p).n() as u32).collect();
        Ok(Ok((FileRows { chunks, keys: Vec::new(), at: 0, last: None, sizes }, h)))
    }

    fn val(&self) -> i64 {
        self.chunks.vals[self.at]
    }

    /// The current row's key, reading the next chunk when one is used up; Err(None) when the
    /// file is not in strict key order.
    fn key(&mut self, packer: &Packer) -> Result<Option<u128>, Option<String>> {
        if self.at == self.keys.len() {
            if !self.chunks.next().map_err(Some)? {
                return Ok(None);
            }
            let nd = self.chunks.cols.len() - 1;
            if nd == self.sizes.len() && self.chunks.coords.chunks_exact(nd).any(|c| c.iter().zip(&self.sizes).any(|(x, n)| x >= n)) {
                return Err(Some("a cube file names a cell outside the cube".to_string()));
            }
            self.keys.clear();
            self.keys.extend(self.chunks.coords.chunks_exact(nd).map(|c| u128::pack(packer, c)));
            self.at = 0;
            for &k in &self.keys {
                if self.last.is_some_and(|l| l >= k) {
                    return Err(None);
                }
                self.last = Some(k);
            }
        }
        Ok(Some(self.keys[self.at]))
    }
}

/// One pass of the merge over a base and its segments, oldest first (the latest value of a key
/// wins; a 0 clears it): `emit` gets each kept cell in key order. False when a file is not in
/// strict key order.
fn merge_files(files: &mut [FileRows], packer: &Packer, mut emit: impl FnMut(u128, i64) -> Result<(), String>) -> Result<bool, String> {
    let mut keys: Vec<Option<u128>> = Vec::with_capacity(files.len());
    for f in files.iter_mut() {
        match f.key(packer) {
            Ok(k) => keys.push(k),
            Err(None) => return Ok(false),
            Err(Some(e)) => return Err(e),
        }
    }
    while let Some(min) = keys.iter().flatten().min().copied() {
        // A run: while one file alone holds the smallest key, its rows below every other file's
        // next key go out without looking at the others (a big base and a few small segments).
        if keys.iter().filter(|k| **k == Some(min)).count() == 1 {
            let i = keys.iter().position(|k| *k == Some(min)).unwrap();
            let next = keys.iter().enumerate().filter(|(j, _)| *j != i).filter_map(|(_, k)| *k).min().unwrap_or(u128::MAX);
            let f = &mut files[i];
            loop {
                while f.at < f.keys.len() && f.keys[f.at] < next {
                    let v = f.val();
                    if v != 0 {
                        emit(f.keys[f.at], v)?;
                    }
                    f.at += 1;
                }
                if f.at < f.keys.len() {
                    break;
                }
                match f.key(packer) {
                    Ok(Some(k)) if k < next => continue,
                    Ok(k) => {
                        keys[i] = k;
                        break;
                    }
                    Err(None) => return Ok(false),
                    Err(Some(e)) => return Err(e),
                }
            }
            if f.at < f.keys.len() {
                keys[i] = Some(f.keys[f.at]);
            }
            continue;
        }
        let mut v = 0;
        for (i, f) in files.iter_mut().enumerate() {
            if keys[i] == Some(min) {
                v = f.val(); // a later file overwrites an earlier one
                f.at += 1;
                keys[i] = match f.key(packer) {
                    Ok(k) => k,
                    Err(None) => return Ok(false),
                    Err(Some(e)) => return Err(e),
                };
            }
        }
        if v != 0 {
            emit(min, v)?;
        }
    }
    Ok(true)
}

/// A cube's base and segments opened to be streamed, or why they cannot be.
fn open_files(model: &Model, ci: usize, path: &Path, segs: &[(u64, std::path::PathBuf)]) -> Result<Result<Vec<FileRows>, &'static str>, String> {
    let nd = model.ndims(ci);
    let mut files = Vec::new();
    if path.exists() {
        match FileRows::open(path, model, ci, None)? {
            Ok((f, h)) if h.nd == nd => files.push(f),
            Ok(_) => return Ok(Err("dimensions differ")),
            Err(why) => return Ok(Err(why)),
        }
    }
    for (seq, p) in segs {
        match FileRows::open(p, model, ci, Some(*seq))? {
            Ok((f, h)) if h.nd == nd => files.push(f),
            Ok(_) => return Ok(Err("dimensions differ")),
            Err(why) => return Ok(Err(why)),
        }
    }
    Ok(Ok(files))
}

/// Item 5 (Dec 13): a cube's stored cells, its base and then its segments up to `upto` (the
/// latest value of a cell winning, a 0 clearing it), streamed to `emit` in key order without
/// holding them: a start fills its store from them. Ok(false) when the files cannot be streamed
/// (an older format, written before a reshape, or not in key order; what was emitted is then
/// to be thrown away).
pub(crate) fn stream_cube(dir: &Path, model: &Model, ci: usize, packer: &Packer, upto: u64, emit: impl FnMut(u128, i64) -> Result<(), String>) -> Result<bool, String> {
    let stem = model.file_stem(ci);
    let path = dir.join(format!("{stem}.bin"));
    let (through, _) = base_header(&path)?;
    let segs = crate::segments::list(dir, &stem, "bin", through, upto)?;
    match open_files(model, ci, &path, &segs)? {
        Ok(mut files) => merge_files(&mut files, packer, emit),
        Err(_) => Ok(false),
    }
}

/// The rows of a cube's base and its segments up to `upto`, from their headers: an upper bound on
/// its stored cells (a segment's cell may replace or clear one before it).
pub(crate) fn cube_rows(dir: &Path, model: &Model, ci: usize, upto: u64) -> Result<usize, String> {
    let stem = model.file_stem(ci);
    let (through, mut rows) = base_header(&dir.join(format!("{stem}.bin")))?;
    for (_, p) in crate::segments::list(dir, &stem, "bin", through, upto)? {
        rows += base_header(&p)?.1;
    }
    Ok(rows)
}

/// The fold streamed: a pass counting the cells the new base keeps (the file's columns are laid
/// out by its row count), then a pass writing them, each column at its place in a temporary file
/// a buffer at a time, renamed over the base when complete. Memory stays at buffers whatever the
/// cube's size.
fn fold_streamed(dir: &Path, model: &Model, ci: usize, packer: &Packer, upto: u64) -> Result<Fold, String> {
    use std::os::unix::fs::FileExt;
    let stem = model.file_stem(ci);
    let nd = model.ndims(ci);
    let path = dir.join(format!("{stem}.bin"));
    let (base_through, _) = base_header(&path)?;
    let segs = crate::segments::list(dir, &stem, "bin", base_through, upto)?;
    let through = segs.last().map_or(base_through, |s| s.0);
    // Checked first: what a damaged file holds would be written with a good checksum.
    for p in std::iter::once(&path).filter(|p| p.exists()).chain(segs.iter().map(|s| &s.1)) {
        crate::integrity::verify(p)?;
    }
    let open = || open_files(model, ci, &path, &segs);
    let mut files = match open()? {
        Ok(f) => f,
        Err(why) => return Ok(Fold::Cannot(why)),
    };
    let mut rows = 0usize;
    if !merge_files(&mut files, packer, |_, _| {
        rows += 1;
        Ok(())
    })? {
        return Ok(Fold::Cannot("not in key order"));
    }
    let Ok(mut files) = open()? else { return Ok(Fold::Cannot("files changed")) };

    let through = shape_through(model, ci, through);
    let mut head = bin_bytes(if through == 0 { MAGIC } else { b"MOLAPCU3" }, nd, model.cubes[ci].scale, packer, &[], (through != 0).then_some(through));
    head[12..20].copy_from_slice(&(rows as u64).to_le_bytes());
    let at = head.len() as u64;
    let tmp = path.with_extension("bin.tmp");
    let io = |e: std::io::Error| format!("{}: {e}", tmp.display());
    let out = std::fs::File::create(&tmp).map_err(io)?;
    let end = at + (rows * (nd * 4 + 8)) as u64;
    out.set_len(end + crate::integrity::TRAILER as u64).map_err(io)?;
    out.write_all_at(&head, 0).map_err(io)?;
    // Each column's buffer, where it goes next and the checksum of what it wrote.
    type Column = (Vec<u8>, u64, crc32fast::Hasher);
    let mut cols: Vec<Column> = (0..=nd).map(|p| (Vec::with_capacity(1 << 20), at + (p * rows * 4) as u64, crc32fast::Hasher::new())).collect();
    let flush = |b: &mut Column| -> Result<(), String> {
        out.write_all_at(&b.0, b.1).map_err(io)?;
        b.2.update(&b.0);
        b.1 += b.0.len() as u64;
        b.0.clear();
        Ok(())
    };
    let mut written = 0usize;
    let ordered = merge_files(&mut files, packer, |k, v| {
        written += 1;
        for (p, b) in cols.iter_mut().enumerate().take(nd) {
            b.0.extend_from_slice(&k.get(packer, p).to_le_bytes());
            if b.0.len() >= 1 << 20 {
                flush(b)?;
            }
        }
        let b = &mut cols[nd];
        b.0.extend_from_slice(&v.to_le_bytes());
        if b.0.len() >= 1 << 20 {
            flush(b)?;
        }
        Ok(())
    })?;
    if !ordered || written != rows {
        drop(out);
        let _ = std::fs::remove_file(&tmp);
        return Err(format!("{}: the cube's files changed during a fold ({written} cells, counted {rows})", path.display()));
    }
    let mut crc = crc32fast::Hasher::new();
    crc.update(&head);
    for b in cols.iter_mut() {
        flush(b)?;
        crc.combine(&b.2);
    }
    out.write_all_at(&crate::integrity::trailer(crc.finalize()), end).map_err(io)?;
    out.sync_all().map_err(io)?;
    drop(out);
    std::fs::rename(&tmp, &path).map_err(|e| format!("{}: {e}", path.display()))?;
    crate::persist::sync_dir(dir)?;
    Ok(Fold::Written { through, rows })
}

fn crash_point(point: &str) {
    crate::persist::crash_point(point);
}

pub(crate) fn write_bin(path: &Path, nd: usize, scale: u32, packer: &Packer, cells: &[(u128, i64)]) -> Result<(), String> {
    write_bin_through(path, nd, scale, packer, cells, 0)
}

/// A base at `through` 0 is written as MOLAPCU2, as before segments (and as the Python
/// exporter writes it); otherwise MOLAPCU3.
fn write_bin_through(path: &Path, nd: usize, scale: u32, packer: &Packer, cells: &[(u128, i64)], through: u64) -> Result<(), String> {
    let bytes = if through == 0 { bin_bytes(MAGIC, nd, scale, packer, cells, None) } else { bin_bytes(b"MOLAPCU3", nd, scale, packer, cells, Some(through)) };
    crate::persist::write_atomic(path, &crate::integrity::seal_bin(bytes))
}

fn bin_bytes(magic: &[u8; 8], nd: usize, scale: u32, packer: &Packer, cells: &[(u128, i64)], through: Option<u64>) -> Vec<u8> {
    debug_assert!(nd <= MAXD);
    let mut out = Vec::with_capacity(32 + cells.len() * (nd * 4 + 8));
    out.extend_from_slice(magic);
    out.extend_from_slice(&(nd as u32).to_le_bytes());
    out.extend_from_slice(&(cells.len() as u64).to_le_bytes());
    out.extend_from_slice(&scale.to_le_bytes());
    if let Some(t) = through {
        out.extend_from_slice(&t.to_le_bytes());
    }
    for p in 0..nd {
        for (k, _) in cells {
            out.extend_from_slice(&k.get(packer, p).to_le_bytes());
        }
    }
    for (_, v) in cells {
        out.extend_from_slice(&v.to_le_bytes());
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn merging_over_a_sorted_base() {
        let base = vec![(1u128, 10i64), (3, 30), (5, 50), (7, 70)];
        let changes = vec![(5, 0), (2, 20), (7, 71), (7, 72), (9, 90), (1, 11), (3, 0), (3, 33)];
        assert_eq!(merge_sorted(base.clone(), changes.clone()), vec![(1, 11), (2, 20), (3, 33), (7, 72), (9, 90)]);
        let mut all = base.clone();
        all.extend(changes);
        assert_eq!(merge_sorted(base.clone(), Vec::new()), base);
        assert_eq!(merge_sorted(vec![(7, 70), (1, 10)], vec![(4, 40)]), vec![(1, 10), (4, 40), (7, 70)]);
        assert_eq!(last_wins(all), vec![(1, 11), (2, 20), (3, 33), (7, 72), (9, 90)]);
    }

    #[test]
    fn numbers_at_scale() {
        let at = |t: &str, scale: u32| parse_number(t, scale, scale.max(2), false).map(|(v, _)| v);
        assert!(matches!(at("5.00000000000", 2), Ok(500)));
        assert!(matches!(at("-1.5", 2), Ok(-150)));
        assert!(matches!(at("1.234", 2), Err(Refused::Decimals)));
        assert!(matches!(parse_number("1.235", 2, 2, true), Ok((124, true))));
        assert!(matches!(at("1.5e-3", 4), Ok(15)));
        assert!(matches!(at("2E3", 0), Ok(2000)));
        assert!(matches!(at("0.000", 2), Ok(0)));
        assert!(matches!(at("abc", 2), Err(Refused::NotNumber)));
        assert!(matches!(at("", 2), Err(Refused::NotNumber)));
    }

    #[test]
    fn decimal_commas() {
        assert_eq!(comma_to_point("1.234,5").as_deref(), Some("1234.5"));
        assert_eq!(comma_to_point(" -1.234.567,89 ").as_deref(), Some("-1234567.89"));
        assert_eq!(comma_to_point("+,5").as_deref(), Some("+.5"));
        assert_eq!(comma_to_point("2,5e2").as_deref(), Some("2.5e2"));
        assert_eq!(comma_to_point("1.234").as_deref(), Some("1234"));
        for bad in ["12.5", "1234.567,8", "1.23,4", "1,2,3", "1,5e", "a,5"] {
            assert_eq!(comma_to_point(bad), None, "{bad}");
        }
        assert!(looks_like_comma("1.234,5") && looks_like_comma("12,5"));
        assert!(!looks_like_comma("1.234") && !looks_like_comma(",") && !looks_like_comma("1,2,3"));
    }

    #[test]
    fn csv_fields() {
        let mut out = Vec::new();
        split_csv(r#"a,"b, c","say ""hi""",,d"#, &mut out);
        assert_eq!(out, vec!["a", "b, c", "say \"hi\"", "", "d"]);
    }
}

// ----- export --------------------------------------------------------------------------------

/// Which leaves to export per dimension: all, or those under the elements of `--where Dim=Element`.
pub fn keep_from(model: &Model, meta: &Meta, ci: usize, filters: &[String]) -> Result<Vec<Vec<bool>>, String> {
    let nd = model.ndims(ci);
    let mut keep: Vec<Vec<bool>> = (0..nd).map(|p| model.dim(ci, p).is_leaf.clone()).collect();
    for f in filters {
        let (d, e) = f.split_once('=').ok_or(format!("--where takes Dimension=Element, not {f}"))?;
        let p = (0..nd).find(|&p| normalise(&model.dim(ci, p).name) == normalise(d)).ok_or(format!("the cube has no dimension '{d}'"))?;
        let dm = &meta.dimensions[model.cubes[ci].dims[p]];
        let g = dm.find(e).ok_or(format!("'{e}' is not an element of '{d}'"))?;
        let dim = model.dim(ci, p);
        for (x, k) in keep[p].iter_mut().enumerate() {
            *k = *k && dim.is_under(x as u32, g);
        }
    }
    Ok(keep)
}

/// The cube's stored input cells, straight from its data file (no engine build), filtered and
/// sorted by coordinate. Values at their storage scale.
pub fn stored_cells(dir: &Path, model: &Model, ci: usize, keep: &[Vec<bool>]) -> Result<Vec<(Vec<u32>, i64)>, String> {
    let nd = model.ndims(ci);
    let packer = Packer::new(&(0..nd).map(|p| model.dim(ci, p).n()).collect::<Vec<_>>());
    let mut cells: Vec<(Vec<u32>, i64)> = read_cube(dir, model, ci, &packer, crate::segments::confirmed(dir))?.0
        .into_par_iter()
        .filter_map(|(k, v)| {
            let c: Vec<u32> = (0..nd).map(|p| k.get(&packer, p)).collect();
            (v != 0 && c.iter().enumerate().all(|(p, &e)| keep[p][e as usize])).then_some((c, v))
        })
        .collect();
    cells.par_sort_unstable_by(|a, b| a.0.cmp(&b.0));
    Ok(cells)
}

/// A cube's stored text cells (`<Cube>.text`) inside the filters, with the log's text changes
/// applied on top.
pub fn stored_text(dir: &Path, model: &Model, ci: usize, keep: &[Vec<bool>], changes: &[(Vec<u32>, Option<String>)])
                   -> Result<std::collections::BTreeMap<Vec<u32>, String>, String> {
    let mut cells = crate::text::read_cube(dir, &model.file_stem(ci), crate::segments::confirmed(dir), (&model.reshapes, ci))?.0;
    for (k, v) in changes {
        match v {
            Some(s) => cells.insert(k.clone(), s.clone()),
            None => cells.remove(k),
        };
    }
    cells.retain(|c, _| c.iter().enumerate().all(|(p, &e)| keep[p][e as usize]));
    Ok(cells)
}

fn csv_field(text: &str) -> std::borrow::Cow<'_, str> {
    if text.contains([',', '"', '\n', '\r']) {
        format!("\"{}\"", text.replace('"', "\"\"")).into()
    } else {
        text.into()
    }
}

/// Write cells as CSV in the form `load` reads: one column per dimension, then `value` (at the
/// cell's type scale, or the text), then `source` (input or rule) when `with_source`. Numeric
/// and text cells come out together in coordinate order. `is_input` says whether a cell a rule
/// covers is an input there (its rule stets, 4b.2c); it is asked only with `with_source`.
pub fn write_csv(out: &Path, model: &Model, ci: usize, cells: &[(Vec<u32>, i64)], texts: &std::collections::BTreeMap<Vec<u32>, String>,
                 with_source: bool, is_input: &(dyn Fn(&[u32]) -> bool + Sync)) -> Result<usize, String> {
    let nd = model.ndims(ci);
    let text_line = |c: &Vec<u32>, s: &String| {
        let mut line: Vec<String> = (0..nd).map(|p| csv_field(&model.dim(ci, p).names[c[p] as usize]).into_owned()).collect();
        line.push(csv_field(s).into_owned());
        if with_source {
            line.push("input".into());
        }
        line.join(",")
    };
    let mut lines: Vec<(&Vec<u32>, String)> = cells
        .par_iter()
        .map(|(c, v)| {
            let t = model.cell_type(ci, c);
            let s = model.store_scale(ci, c);
            let f = 10i64.pow(s - t.scale);
            let value = if t.float || v % f != 0 { crate::num::Fixed(*v as i128, s).to_string() } else { crate::num::Fixed((v / f) as i128, t.scale).to_string() };
            let mut line: Vec<String> = (0..nd).map(|p| csv_field(&model.dim(ci, p).names[c[p] as usize]).into_owned()).collect();
            line.push(value);
            if with_source {
                line.push(if model.winning(ci, c, true).is_none() || is_input(c) { "input".into() } else { "rule".into() });
            }
            (c, line.join(","))
        })
        .collect();
    if !texts.is_empty() {
        lines.extend(texts.iter().map(|(c, s)| (c, text_line(c, s))));
        lines.par_sort_by(|a, b| a.0.cmp(b.0));
    }
    let mut header: Vec<String> = (0..nd).map(|p| csv_field(&model.dim(ci, p).name).into_owned()).collect();
    header.push("value".into());
    if with_source {
        header.push("source".into());
    }
    let tmp = out.with_extension("csv.tmp");
    let mut f = std::io::BufWriter::with_capacity(1 << 22, std::fs::File::create(&tmp).map_err(|e| format!("{}: {e}", tmp.display()))?);
    writeln!(f, "{}", header.join(",")).map_err(|e| e.to_string())?;
    for (_, l) in &lines {
        writeln!(f, "{l}").map_err(|e| e.to_string())?;
    }
    f.flush().map_err(|e| e.to_string())?;
    drop(f);
    std::fs::rename(&tmp, out).map_err(|e| e.to_string())?;
    Ok(lines.len())
}
