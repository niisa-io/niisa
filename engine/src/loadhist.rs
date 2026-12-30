// SPDX-License-Identifier: AGPL-3.0-only
//! A load's history (stage plan 8a.6 part 2): the old and new value of every cell one load_data
//! commit changed, in a file of its own (`loads/v<version>-<cube>.load` in the engine directory) that
//! the commit record names, rather than in the commit log and state.json. So a load of millions
//! of cells keeps commits, checkpoints and restarts fast. The server keeps in memory only every
//! 256th cell's coordinates (at the scale test's half size, Nov 27, every coordinate and offset
//! of 43.6M loaded rows held 1.5 GB), reads a block of coordinates from the file to find a cell,
//! the whole list in one pass for many cells at once, and a value only when explain_cell, a
//! revert or a refresh needs it. A server without a directory keeps everything in memory.
//!
//! The file: `NIISALOAD1\n`, the number of cells (u64) and of dimensions (u32), the coordinates
//! (u32 each, cell after cell, sorted), the end of each cell's entry in the entries part (u64
//! each), then the entries: the old value, then the new one, each a tag byte and its fields
//! (little-endian; see `put_old` and `put_new`).
//!
//! The commits' history (history to disk, Nov 27) uses the same files: at each checkpoint, the
//! history of every commit since the last one goes into one file per cube
//! (`loads/h<version>-<cube>.hist`), and the server drops it from memory. A cell may have several
//! entries there, sorted by coordinate, then version, each with its own version, sandbox and
//! op_id: `NIISAHIST1\n`, the counts as above, the coordinates and ends, then per entry its
//! version (u64), sandbox and op_id (u32 each, positions in the table), and a byte (1 when the
//! entry holds text), then the table's length (u64) and the table, JSON
//! `{"sandboxes": [...], "op_ids": [...]}`, then the entries.

use crate::api::{HistEntry, In, V};
use crate::dec::Dec;
use num_bigint::BigInt;
use num_traits::ToPrimitive;
use rayon::prelude::*;
use serde_json::{json, Value};
use std::io::{Read, Seek, SeekFrom, Write};
use std::path::{Path, PathBuf};

const MAGIC: &[u8] = b"NIISALOAD1\n";
const HIST_MAGIC: &[u8] = b"NIISAHIST1\n";

/// A signed integer in as few bytes as it needs: zigzag, then seven bits a byte.
fn put_int(out: &mut Vec<u8>, v: i128) {
    let mut z = ((v << 1) ^ (v >> 127)) as u128;
    while z >= 0x80 {
        out.push((z as u8) | 0x80);
        z >>= 7;
    }
    out.push(z as u8);
}

fn put_text(out: &mut Vec<u8>, s: &str) {
    put_int(out, s.len() as i128);
    out.extend_from_slice(s.as_bytes());
}

/// An old value: 0 none; 1 fixed (units, scale); 2 float (f64 bits); 3 text. Integers as put_int.
fn put_old(out: &mut Vec<u8>, v: Option<V>) {
    match v {
        None => out.push(0),
        Some(V::Fixed(n, s)) => {
            out.push(1);
            put_int(out, n);
            put_int(out, s as i128);
        }
        Some(V::Float(f)) => {
            out.push(2);
            out.extend_from_slice(&f.to_bits().to_le_bytes());
        }
        Some(V::Text(id)) => {
            out.push(3);
            put_text(out, &crate::text::get(id));
        }
    }
}

/// A new value: 0 none; 1 a decimal whose coefficient fits i128 (coefficient, exponent), 4 the
/// same for negative zero; 2 any other decimal (the coefficient as text, the exponent, a byte for
/// negative zero); 3 text. Integers as put_int.
fn put_new(out: &mut Vec<u8>, v: Option<&In>) {
    match v {
        None => out.push(0),
        Some(In::Num(d)) => {
            match d.coef.to_i128() {
                Some(c) => {
                    out.push(if d.neg_zero { 4 } else { 1 });
                    put_int(out, c);
                    put_int(out, d.exp as i128);
                }
                None => {
                    out.push(2);
                    put_text(out, &d.coef.to_string());
                    put_int(out, d.exp as i128);
                    out.push(d.neg_zero as u8);
                }
            }
        }
        Some(In::Text(id)) => {
            out.push(3);
            put_text(out, &crate::text::get(*id));
        }
    }
}

/// Dec 8 (restructure_cube remove's set-aside, write.rs): a value as an old value is written,
/// and read back from the front of `bytes`.
pub(crate) fn put_value(out: &mut Vec<u8>, v: Option<V>) {
    put_old(out, v)
}

pub(crate) fn take_value(bytes: &mut &[u8]) -> Result<Option<V>, String> {
    let mut r = Reader(bytes);
    let v = r.old()?;
    *bytes = r.0;
    Ok(v)
}

struct LoadFiles {
    dir: PathBuf,
    name: String,
    path: PathBuf,
    main: std::io::BufWriter<std::fs::File>,
    ends: std::io::BufWriter<std::fs::File>,
    body: std::io::BufWriter<std::fs::File>,
}

/// A load's history being written (LoadHist::writer).
pub struct LoadWriter {
    files: Option<LoadFiles>,
    mem: Vec<(Vec<u32>, Entry)>,
    version: u64,
    sandbox: String,
    op_id: Value,
    cube: usize,
    nd: usize,
    pub n: usize,
    body_len: u64,
    last: Option<Vec<u32>>,
    buf: Vec<u8>,
}

impl LoadWriter {
    /// The next cell (after the last in coordinate order) and its old and new value.
    pub fn put(&mut self, coord: &[u32], old: Option<V>, new: Option<In>) -> Result<(), String> {
        if coord.len() != self.nd || self.last.as_deref().is_some_and(|l| l >= coord) {
            return Err(format!("a load history's cells must come once each in coordinate order ({coord:?})"));
        }
        self.last = Some(coord.to_vec());
        self.n += 1;
        let Some(f) = &mut self.files else {
            self.mem.push((coord.to_vec(), (old, new)));
            return Ok(());
        };
        self.buf.clear();
        put_old(&mut self.buf, old);
        put_new(&mut self.buf, new.as_ref());
        self.body_len += self.buf.len() as u64;
        let err = |e: std::io::Error| format!("{}: {e}", f.path.display());
        for x in coord {
            f.main.write_all(&x.to_le_bytes()).map_err(err)?;
        }
        f.ends.write_all(&self.body_len.to_le_bytes()).map_err(err)?;
        f.body.write_all(&self.buf).map_err(err)
    }

    /// The file whole, synced and in place: the history and the log's description of it.
    pub fn finish(self) -> Result<(LoadHist, Value), String> {
        let LoadWriter { files, mem, version, sandbox, op_id, cube, nd, n, .. } = self;
        let Some(f) = files else {
            let refs: Vec<(&[u32], Entry)> = mem.iter().map(|(c, e)| (c.as_slice(), e.clone())).collect();
            return LoadHist::write(None, version, &sandbox, &op_id, cube, nd, &refs);
        };
        let LoadFiles { dir, name, path, main, ends, body } = f;
        let err = |e: std::io::Error| format!("{}: {e}", path.display());
        let tmp = path.with_extension("load.tmp");
        let mut main = main.into_inner().map_err(|e| format!("{}: {e}", tmp.display()))?;
        for (part, w) in [("ends.tmp", ends), ("body.tmp", body)] {
            drop(w.into_inner().map_err(|e| format!("{}: {e}", path.display()))?);
            let p = path.with_extension(part);
            std::io::copy(&mut std::fs::File::open(&p).map_err(err)?, &mut main).map_err(err)?;
            std::fs::remove_file(&p).map_err(err)?;
        }
        let mut head = Vec::with_capacity(12);
        head.extend_from_slice(&(n as u64).to_le_bytes());
        head.extend_from_slice(&(nd as u32).to_le_bytes());
        main.seek(SeekFrom::Start(MAGIC.len() as u64)).and_then(|_| main.write_all(&head)).map_err(err)?;
        let bytes = main.metadata().map_err(err)?.len(); // without its checksum (integrity.rs)
        drop(main);
        crate::integrity::seal_file(&tmp)?;
        std::fs::File::open(&tmp).and_then(|f| f.sync_all()).map_err(err)?;
        std::fs::rename(&tmp, &path).map_err(err)?;
        crate::persist::sync_dir(&dir.join("loads"))?;
        let desc = json!({"v": version, "cube": cube, "cells": n, "sandbox": sandbox, "op_id": op_id, "file": name, "bytes": bytes});
        Ok((LoadHist::open(&dir, &desc)?, desc))
    }
}

/// The checksum at the end of a file of `head` and `body` (integrity.rs).
/// A load history's coordinates, entry ends and body, one cell at a time.
fn encode(cells: &[(&[u32], Option<V>, Option<&In>)], nd: usize) -> (Vec<u32>, Vec<u64>, Vec<u8>) {
    let mut coords = Vec::with_capacity(cells.len() * nd);
    let mut ends = Vec::with_capacity(cells.len());
    let mut body = Vec::new();
    for &(coord, old, new) in cells {
        coords.extend_from_slice(coord);
        put_old(&mut body, old);
        put_new(&mut body, new);
        ends.push(body.len() as u64);
    }
    (coords, ends, body)
}

/// `encode` on every core (Dec 26, 0.2 item 2: 10M cells): parts encoded apart, then joined in
/// order with each part's ends moved by the bytes before it, so the same three vectors.
fn encode_par(cells: &[(&[u32], Option<V>, Option<&In>)], nd: usize) -> (Vec<u32>, Vec<u64>, Vec<u8>) {
    let parts: Vec<(Vec<u8>, Vec<u64>)> = cells
        .par_chunks(1 << 16)
        .map(|part| {
            let (mut body, mut ends) = (Vec::new(), Vec::with_capacity(part.len()));
            for &(_, old, new) in part {
                put_old(&mut body, old);
                put_new(&mut body, new);
                ends.push(body.len() as u64);
            }
            (body, ends)
        })
        .collect();
    let mut body = Vec::with_capacity(parts.iter().map(|p| p.0.len()).sum());
    let mut ends = Vec::with_capacity(cells.len());
    for (b, e) in parts {
        let off = body.len() as u64;
        body.extend_from_slice(&b);
        ends.extend(e.into_iter().map(|x| x + off));
    }
    let mut coords = vec![0u32; cells.len() * nd];
    if nd > 0 {
        coords.par_chunks_mut(nd).zip(cells.par_iter()).for_each(|(to, c)| to.copy_from_slice(c.0));
    }
    (coords, ends, body)
}

/// NIISA_PAR_HIST_MIN: cells from which a load's history is encoded on every core (tests).
fn par_hist_min() -> usize {
    std::env::var("NIISA_PAR_HIST_MIN").ok().and_then(|v| v.parse().ok()).unwrap_or(100_000)
}

/// NIISA_SERIAL_HIST=1: a load's history encoded one cell at a time, as before Dec 26.
fn serial_hist() -> bool {
    std::env::var("NIISA_SERIAL_HIST").is_ok_and(|v| v == "1")
}

fn seal_of(head: &[u8], body: &[u8]) -> [u8; crate::integrity::TRAILER] {
    let mut h = crc32fast::Hasher::new();
    h.update(head);
    h.update(body);
    crate::integrity::trailer(h.finalize())
}

struct Reader<'a>(&'a [u8]);

impl<'a> Reader<'a> {
    fn take(&mut self, n: usize) -> Result<&'a [u8], String> {
        if self.0.len() < n {
            return Err("a load history entry is cut short".into());
        }
        let (a, b) = self.0.split_at(n);
        self.0 = b;
        Ok(a)
    }
    fn byte(&mut self) -> Result<u8, String> {
        Ok(self.take(1)?[0])
    }
    fn int(&mut self) -> Result<i128, String> {
        let (mut z, mut shift) = (0u128, 0u32);
        loop {
            let b = self.byte()?;
            if shift > 127 {
                return Err("a load history entry holds a bad number".into());
            }
            z |= ((b & 0x7f) as u128) << shift;
            if b < 0x80 {
                return Ok(((z >> 1) as i128) ^ -((z & 1) as i128));
            }
            shift += 7;
        }
    }
    fn small<T: TryFrom<i128>>(&mut self) -> Result<T, String> {
        T::try_from(self.int()?).map_err(|_| "a load history entry holds a number out of range".into())
    }
    fn text(&mut self) -> Result<&'a str, String> {
        let n: usize = self.small()?;
        std::str::from_utf8(self.take(n)?).map_err(|_| "a load history entry holds bad text".into())
    }
    fn old(&mut self) -> Result<Option<V>, String> {
        Ok(match self.byte()? {
            0 => None,
            1 => Some(V::Fixed(self.int()?, self.small()?)),
            2 => Some(V::Float(f64::from_bits(u64::from_le_bytes(self.take(8)?.try_into().unwrap())))),
            3 => Some(V::Text(crate::text::intern(self.text()?))),
            t => return Err(format!("a load history entry has an unknown old value kind {t}")),
        })
    }
    fn new(&mut self) -> Result<Option<In>, String> {
        let (coef, exp, neg_zero) = match self.byte()? {
            0 => return Ok(None),
            t @ (1 | 4) => (BigInt::from(self.int()?), self.small()?, t == 4),
            2 => {
                let coef = self.text()?.parse::<BigInt>().map_err(|_| "a load history entry holds a bad number")?;
                (coef, self.small()?, self.byte()? != 0)
            }
            3 => return Ok(Some(In::Text(crate::text::intern(self.text()?)))),
            t => return Err(format!("a load history entry has an unknown new value kind {t}")),
        };
        Ok(Some(In::Num(Dec { coef, exp, neg_zero })))
    }
}

enum Entries {
    /// In the file, from this byte on.
    File(PathBuf, u64),
    /// In memory (a server that keeps nothing on disk).
    Mem(Vec<u8>),
}

/// A history file's entries' own version, sandbox and op_id (a load's are the file's).
struct PerEntry {
    versions: Vec<u64>,
    sandbox: Vec<u32>,
    op: Vec<u32>,
    text: Vec<u8>,
    sandboxes: Vec<String>,
    op_ids: Vec<Value>,
    first: u64,
}

/// Where the cells' coordinates and entry ends are.
enum Index {
    /// All in memory (a server that keeps nothing on disk).
    Mem { coords: Vec<u32>, ends: Vec<u64> },
    /// In the file, from these bytes on; in memory, the coordinates of every BLOCK-th cell.
    File { coords_at: u64, ends_at: u64, sample: Vec<u32> },
}

/// Cells per block of the file's coordinates: one sampled coordinate a block stays in memory.
const BLOCK: usize = 256;

pub struct LoadHist {
    /// A load's version; a history file's latest entry's.
    pub version: u64,
    pub sandbox: String,
    pub op_id: Value,
    pub cube: usize,
    nd: usize,
    n: usize,
    index: Index,
    entries: Entries,
    per: Option<Box<PerEntry>>,
    /// The version the file was written at (its coordinates have the cube's shape then).
    written: u64,
    /// Dec 6: the reshapes of its cube committed since (structure::Reshape): lookups go back
    /// through them, coordinates read come forward.
    steps: Vec<crate::structure::Reshape>,
}

/// Every BLOCK-th coordinate of `coords` (nd each).
fn sample_of(coords: &[u32], nd: usize) -> Vec<u32> {
    coords.chunks(nd * BLOCK).flat_map(|b| b[..nd].iter().copied()).collect()
}

fn u32s(b: &[u8]) -> Vec<u32> {
    b.chunks_exact(4).map(|x| u32::from_le_bytes(x.try_into().unwrap())).collect()
}

fn u64s(b: &[u8]) -> Vec<u64> {
    b.chunks_exact(8).map(|x| u64::from_le_bytes(x.try_into().unwrap())).collect()
}

pub type Entry = (Option<V>, Option<In>);

impl LoadHist {
    /// What this load's history holds in memory (resources.rs): its coordinates and offsets, and
    /// its entries when they are not in a file.
    pub fn bytes(&self) -> usize {
        let body = match &self.entries { Entries::Mem(b) => b.capacity(), Entries::File(..) => 0 };
        let per = self.per.as_ref().map_or(0, |p| {
            p.versions.capacity() * 8 + p.sandbox.capacity() * 4 + p.op.capacity() * 4 + p.text.capacity()
                + p.sandboxes.iter().map(|s| s.len() + 24).sum::<usize>() + p.op_ids.iter().map(|o| o.to_string().len() + 32).sum::<usize>()
        });
        let index = match &self.index {
            Index::Mem { coords, ends } => coords.capacity() * 4 + ends.capacity() * 8,
            Index::File { sample, .. } => sample.capacity() * 4,
        };
        index + body + per + 96
    }

    /// Write a load's history (`cells` sorted by coordinate) to `dir/loads`, synced, or keep it
    /// in memory without a directory. Returns it and the log's description of it.
    pub fn write(dir: Option<&Path>, version: u64, sandbox: &str, op_id: &Value, cube: usize, nd: usize,
                 cells: &[(&[u32], Entry)]) -> Result<(LoadHist, Value), String> {
        let refs: Vec<(&[u32], Option<V>, Option<&In>)> = cells.iter().map(|(c, (old, new))| (*c, *old, new.as_ref())).collect();
        Self::write_refs(dir, version, sandbox, op_id, cube, nd, &refs)
    }

    /// `write` from borrowed entries (item 5, Dec 13: a load's history copied every entry,
    /// about 110 bytes a cell, beside the load's own).
    pub fn write_refs(dir: Option<&Path>, version: u64, sandbox: &str, op_id: &Value, cube: usize, nd: usize,
                      cells: &[(&[u32], Option<V>, Option<&In>)]) -> Result<(LoadHist, Value), String> {
        let (coords, ends, body) = if cells.len() >= par_hist_min() && !serial_hist() { encode_par(cells, nd) } else { encode(cells, nd) };
        let n = cells.len();
        let mut desc = json!({"v": version, "cube": cube, "cells": n, "sandbox": sandbox, "op_id": op_id});
        let head_len = (MAGIC.len() + 12) as u64;
        let index = match dir {
            None => None,
            Some(_) => Some(Index::File { coords_at: head_len, ends_at: head_len + (coords.len() * 4) as u64, sample: sample_of(&coords, nd) }),
        };
        let entries = match dir {
            None => Entries::Mem(body),
            Some(dir) => {
                let folder = dir.join("loads");
                crate::persist::make_dir(&folder)?;
                let name = format!("loads/v{version}-{cube}.load");
                let path = dir.join(&name);
                let mut head = Vec::with_capacity(MAGIC.len() + 12 + coords.len() * 4 + ends.len() * 8);
                head.extend_from_slice(MAGIC);
                head.extend_from_slice(&(n as u64).to_le_bytes());
                head.extend_from_slice(&(nd as u32).to_le_bytes());
                if coords.len() >= par_hist_min() && !serial_hist() {
                    // Dec 26: a big load's index bytes filled on every core, the same bytes.
                    let at = head.len();
                    head.resize(at + coords.len() * 4 + ends.len() * 8, 0);
                    let (c_bytes, e_bytes) = head[at..].split_at_mut(coords.len() * 4);
                    c_bytes.par_chunks_mut(4).zip(coords.par_iter()).for_each(|(b, c)| b.copy_from_slice(&c.to_le_bytes()));
                    e_bytes.par_chunks_mut(8).zip(ends.par_iter()).for_each(|(b, e)| b.copy_from_slice(&e.to_le_bytes()));
                } else {
                    coords.iter().for_each(|c| head.extend_from_slice(&c.to_le_bytes()));
                    ends.iter().for_each(|e| head.extend_from_slice(&e.to_le_bytes()));
                }
                let tmp = path.with_extension("load.tmp");
                let mut f = std::io::BufWriter::new(std::fs::File::create(&tmp).map_err(|e| format!("{}: {e}", tmp.display()))?);
                f.write_all(&head).and_then(|_| f.write_all(&body)).and_then(|_| f.write_all(&seal_of(&head, &body))).map_err(|e| format!("{}: {e}", tmp.display()))?;
                let f = f.into_inner().map_err(|e| format!("{}: {e}", tmp.display()))?;
                f.sync_all().map_err(|e| format!("{}: {e}", tmp.display()))?;
                drop(f);
                std::fs::rename(&tmp, &path).map_err(|e| format!("{}: {e}", path.display()))?;
                crate::persist::sync_dir(&folder)?;
                desc["file"] = json!(name);
                desc["bytes"] = json!(head.len() + body.len());
                Entries::File(path, head.len() as u64)
            }
        };
        let index = index.unwrap_or(Index::Mem { coords, ends });
        Ok((LoadHist { version, sandbox: sandbox.to_string(), op_id: op_id.clone(), cube, nd, n, index, entries, per: None, written: version, steps: Vec::new() }, desc))
    }

    /// Dec 8 (restructure_cube remove, cells brought back): a load's history written as its
    /// cells come (`LoadWriter::put`, in coordinate order), never held whole; the same file as
    /// `write`. Without a directory it is kept in memory (`write`).
    pub fn writer(dir: Option<&Path>, version: u64, sandbox: &str, op_id: &Value, cube: usize, nd: usize) -> Result<LoadWriter, String> {
        let files = match dir {
            None => None,
            Some(dir) => {
                let folder = dir.join("loads");
                crate::persist::make_dir(&folder)?;
                let name = format!("loads/v{version}-{cube}.load");
                let path = dir.join(&name);
                let part = |ext: &str| path.with_extension(ext);
                let open = |p: &Path| std::fs::File::create(p).map(|f| std::io::BufWriter::with_capacity(1 << 20, f)).map_err(|e| format!("{}: {e}", p.display()));
                let mut main = open(&part("load.tmp"))?;
                main.write_all(MAGIC).and_then(|_| main.write_all(&[0u8; 12])).map_err(|e| e.to_string())?;
                Some(LoadFiles { dir: dir.to_path_buf(), name, main, ends: open(&part("ends.tmp"))?, body: open(&part("body.tmp"))?, path })
            }
        };
        Ok(LoadWriter { files, mem: Vec::new(), version, sandbox: sandbox.to_string(), op_id: op_id.clone(), cube, nd, n: 0, body_len: 0,
                        last: None, buf: Vec::new() })
    }

    /// Write a cube's commit history at a checkpoint (`version`) to `dir/loads`, synced: every
    /// entry of `cells`, sorted here by coordinate, then version. Returns the log's description.
    pub fn write_history(dir: &Path, version: u64, cube: usize, nd: usize, cells: &mut [(Vec<u32>, HistEntry)]) -> Result<Value, String> {
        // stable, as before: entries equal in coordinate and version keep their order
        if cells.len() >= par_hist_min() && !serial_hist() {
            cells.par_sort_by(|a, b| a.0.cmp(&b.0).then(a.1.version.cmp(&b.1.version)));
        } else {
            cells.sort_by(|a, b| a.0.cmp(&b.0).then(a.1.version.cmp(&b.1.version)));
        }
        let n = cells.len();
        // Dec 26: an entry's sandbox and op id are nearly always the last entry's, so those are
        // looked up only when they change (each was copied and its op id written out per entry).
        // An op id holding objects or lists is always looked up: equal values can be written in
        // a different order, and the table is keyed by the written form.
        let mut last: Option<(&str, &Value, u32, u32)> = None;
        let (mut sandboxes, mut op_ids): (Vec<String>, Vec<Value>) = (Vec::new(), Vec::new());
        let (mut sb_at, mut op_at): (std::collections::HashMap<String, u32>, std::collections::HashMap<String, u32>) = Default::default();
        let mut head = Vec::with_capacity(HIST_MAGIC.len() + 12 + n * (nd * 4 + 25));
        let (mut ends, mut per) = (Vec::with_capacity(n), Vec::with_capacity(n * 17));
        let mut body = Vec::new();
        head.extend_from_slice(HIST_MAGIC);
        head.extend_from_slice(&(n as u64).to_le_bytes());
        head.extend_from_slice(&(nd as u32).to_le_bytes());
        for (coord, e) in cells.iter() {
            if coord.len() != nd {
                return Err(format!("a history entry of cube {cube} has {} coordinates, not {nd}", coord.len()));
            }
            coord.iter().for_each(|c| head.extend_from_slice(&c.to_le_bytes()));
            put_old(&mut body, e.old);
            put_new(&mut body, e.new.as_ref());
            ends.push(body.len() as u64);
            let (s, o) = match last {
                Some((ls, lo, s, o)) if ls == e.sandbox && !matches!(lo, Value::Object(_) | Value::Array(_)) && *lo == e.op_id => (s, o),
                _ => {
                    let s = match sb_at.get(&e.sandbox) {
                        Some(s) => *s,
                        None => {
                            sandboxes.push(e.sandbox.clone());
                            sb_at.insert(e.sandbox.clone(), sandboxes.len() as u32 - 1);
                            sandboxes.len() as u32 - 1
                        }
                    };
                    let o = *op_at.entry(e.op_id.to_string()).or_insert_with(|| {
                        op_ids.push(e.op_id.clone());
                        op_ids.len() as u32 - 1
                    });
                    (s, o)
                }
            };
            last = Some((&e.sandbox, &e.op_id, s, o));
            per.extend_from_slice(&e.version.to_le_bytes());
            per.extend_from_slice(&s.to_le_bytes());
            per.extend_from_slice(&o.to_le_bytes());
            per.push(crate::activity::is_text(e) as u8);
        }
        ends.iter().for_each(|e| head.extend_from_slice(&e.to_le_bytes()));
        head.extend_from_slice(&per);
        let table = json!({"sandboxes": sandboxes, "op_ids": op_ids}).to_string();
        head.extend_from_slice(&(table.len() as u64).to_le_bytes());
        head.extend_from_slice(table.as_bytes());
        let folder = dir.join("loads");
        crate::persist::make_dir(&folder)?;
        let name = format!("loads/h{version}-{cube}.hist");
        let path = dir.join(&name);
        let tmp = path.with_extension("hist.tmp");
        let mut f = std::io::BufWriter::new(std::fs::File::create(&tmp).map_err(|e| format!("{}: {e}", tmp.display()))?);
        f.write_all(&head).and_then(|_| f.write_all(&body)).and_then(|_| f.write_all(&seal_of(&head, &body))).map_err(|e| format!("{}: {e}", tmp.display()))?;
        let f = f.into_inner().map_err(|e| format!("{}: {e}", tmp.display()))?;
        f.sync_all().map_err(|e| format!("{}: {e}", tmp.display()))?;
        drop(f);
        std::fs::rename(&tmp, &path).map_err(|e| format!("{}: {e}", path.display()))?;
        crate::persist::sync_dir(&folder)?;
        let (first, last) = (cells.iter().map(|c| c.1.version).min().unwrap_or(0), cells.iter().map(|c| c.1.version).max().unwrap_or(0));
        Ok(json!({"kind": "history", "v": version, "cube": cube, "cells": n, "from": first, "to": last, "file": name,
                  "bytes": head.len() + body.len()}))
    }

    /// A load's history from the description the log or state.json holds.
    pub fn open(dir: &Path, desc: &Value) -> Result<LoadHist, String> {
        let bad = || format!("bad load in the log: {desc}");
        let name = desc["file"].as_str().ok_or_else(bad)?;
        let path = dir.join(name);
        let sealed = crate::integrity::verify_once(&path)?;
        let mut f = std::fs::File::open(&path).map_err(|e| format!("{}: {e}", path.display()))?;
        if let Some(bytes) = desc["bytes"].as_u64() {
            let want = bytes + if sealed { crate::integrity::TRAILER as u64 } else { 0 };
            let len = f.metadata().map_err(|e| format!("{}: {e}", path.display()))?.len();
            if len != want {
                return Err(format!("{}: this file is damaged (it has {len} bytes, not {want}). Restore the model's folder from a backup", path.display()));
            }
        }
        let history = desc["kind"] == "history";
        let magic = if history { HIST_MAGIC } else { MAGIC };
        let mut fixed = vec![0u8; MAGIC.len() + 12];
        f.read_exact(&mut fixed).map_err(|e| format!("{}: {e}", path.display()))?;
        if &fixed[..MAGIC.len()] != magic {
            return Err(format!("{}: not a {} history file", path.display(), if history { "commit" } else { "load" }));
        }
        let n = u64::from_le_bytes(fixed[MAGIC.len()..MAGIC.len() + 8].try_into().unwrap()) as usize;
        let nd = u32::from_le_bytes(fixed[MAGIC.len() + 8..].try_into().unwrap()) as usize;
        if desc["cells"].as_u64() != Some(n as u64) {
            return Err(format!("{}: holds {n} cells, the log says {}", path.display(), desc["cells"]));
        }
        // every BLOCK-th coordinate: one block of the coordinates read at a time
        let coords_at = fixed.len() as u64;
        let ends_at = coords_at + (n * nd * 4) as u64;
        let mut sample = Vec::with_capacity(n.div_ceil(BLOCK) * nd);
        let mut block = vec![0u8; BLOCK * nd * 4];
        for b in 0..n.div_ceil(BLOCK) {
            let len = (n - b * BLOCK).min(BLOCK) * nd * 4;
            f.read_exact(&mut block[..len]).map_err(|e| format!("{}: {e}", path.display()))?;
            sample.extend(u32s(&block[..nd * 4]));
        }
        let mut at = ends_at + (n * 8) as u64;
        f.seek(SeekFrom::Start(at)).map_err(|e| format!("{}: {e}", path.display()))?;
        let index = Index::File { coords_at, ends_at, sample };
        if history {
            let mut raw = vec![0u8; n * 17 + 8];
            f.read_exact(&mut raw).map_err(|e| format!("{}: {e}", path.display()))?;
            let mut table = vec![0u8; u64::from_le_bytes(raw[n * 17..].try_into().unwrap()) as usize];
            f.read_exact(&mut table).map_err(|e| format!("{}: {e}", path.display()))?;
            let table_len = table.len();
            let table: Value = serde_json::from_slice(&table).map_err(|e| format!("{}: {e}", path.display()))?;
            let row = |i: usize| &raw[i * 17..(i + 1) * 17];
            let per = PerEntry {
                versions: (0..n).map(|i| u64::from_le_bytes(row(i)[..8].try_into().unwrap())).collect(),
                sandbox: (0..n).map(|i| u32::from_le_bytes(row(i)[8..12].try_into().unwrap())).collect(),
                op: (0..n).map(|i| u32::from_le_bytes(row(i)[12..16].try_into().unwrap())).collect(),
                text: (0..n).map(|i| row(i)[16]).collect(),
                sandboxes: table["sandboxes"].as_array().ok_or_else(bad)?.iter().map(|s| s.as_str().unwrap_or_default().to_string()).collect(),
                op_ids: table["op_ids"].as_array().ok_or_else(bad)?.clone(),
                first: desc["from"].as_u64().ok_or_else(bad)?,
            };
            if per.sandbox.iter().any(|&s| s as usize >= per.sandboxes.len()) || per.op.iter().any(|&o| o as usize >= per.op_ids.len()) {
                return Err(format!("{}: an entry names a sandbox or op_id its table does not hold", path.display()));
            }
            at += (raw.len() + table_len) as u64;
            return Ok(LoadHist {
                version: desc["to"].as_u64().ok_or_else(bad)?,
                sandbox: String::new(),
                op_id: Value::Null,
                cube: desc["cube"].as_u64().ok_or_else(bad)? as usize,
                nd,
                n,
                index,
                entries: Entries::File(path, at),
                per: Some(Box::new(per)),
                written: desc["v"].as_u64().ok_or_else(bad)?,
                steps: Vec::new(),
            });
        }
        Ok(LoadHist {
            version: desc["v"].as_u64().ok_or_else(bad)?,
            sandbox: desc["sandbox"].as_str().ok_or_else(bad)?.to_string(),
            op_id: desc["op_id"].clone(),
            cube: desc["cube"].as_u64().ok_or_else(bad)? as usize,
            nd,
            n,
            index,
            entries: Entries::File(path, at),
            per: None,
            written: desc["v"].as_u64().ok_or_else(bad)?,
            steps: Vec::new(),
        })
    }

    /// Read through the reshapes of its cube committed after it was written (Dec 6).
    /// Whether this is the file state.json names so (`loads/...`).
    pub fn is_file(&self, name: &str) -> bool {
        matches!(&self.entries, Entries::File(p, _) if p.ends_with(name))
    }

    pub fn reshaped(mut self, all: &[crate::structure::Reshape]) -> LoadHist {
        self.reshape(all);
        self
    }

    pub fn reshape(&mut self, all: &[crate::structure::Reshape]) {
        self.steps = crate::structure::reshapes_after(all, self.cube, self.written).into_iter().cloned().collect();
    }

    /// Its cube's number of dimensions now.
    fn nd_now(&self) -> usize {
        self.steps.last().map_or(self.nd, |r| r.forward_len())
    }

    /// A coordinate now, as the file holds it.
    fn back(&self, coord: &[u32]) -> Option<Vec<u32>> {
        if self.steps.is_empty() {
            return Some(coord.to_vec());
        }
        crate::structure::reshape_inverse(&self.steps.iter().collect::<Vec<_>>(), coord)
    }

    /// A coordinate the file holds, now; None: the cell has nowhere to go.
    fn forth(&self, coord: Vec<u32>) -> Option<Vec<u32>> {
        if self.steps.is_empty() {
            return Some(coord);
        }
        crate::structure::reshape_forward(&self.steps.iter().collect::<Vec<_>>(), &coord)
    }

    /// A commit history file (not a load's).
    pub fn is_history(&self) -> bool {
        self.per.is_some()
    }

    /// The earliest version an entry has.
    pub fn first_version(&self) -> u64 {
        self.per.as_ref().map_or(self.version, |p| p.first)
    }

    pub fn version_at(&self, i: usize) -> u64 {
        self.per.as_ref().map_or(self.version, |p| p.versions[i])
    }

    pub fn sandbox_at(&self, i: usize) -> &str {
        self.per.as_ref().map_or(&self.sandbox, |p| &p.sandboxes[p.sandbox[i] as usize])
    }

    pub fn op_id_at(&self, i: usize) -> &Value {
        self.per.as_ref().map_or(&self.op_id, |p| &p.op_ids[p.op[i] as usize])
    }

    /// Whether the entry holds text (counted apart by activity); a load's never does.
    pub fn text_at(&self, i: usize) -> bool {
        self.per.as_ref().is_some_and(|p| p.text[i] != 0)
    }

    /// The positions of entries with this version.
    pub fn at_version(&self, v: u64) -> Vec<usize> {
        if v < self.first_version() || v > self.version {
            return Vec::new();
        }
        (0..self.len()).filter(|&i| self.version_at(i) == v).collect()
    }

    /// A cell's entries, in version order (a load has one at most).
    pub fn range(&self, cube: usize, coord: &[u32]) -> Result<std::ops::Range<usize>, String> {
        if cube != self.cube || coord.len() != self.nd_now() || self.n == 0 {
            return Ok(0..0);
        }
        let Some(coord) = self.back(coord) else { return Ok(0..0) };
        let coord = coord.as_slice();
        let nd = self.nd;
        match &self.index {
            Index::Mem { coords, .. } => {
                let at = |i: usize| &coords[i * nd..(i + 1) * nd];
                Ok(partition(self.n, |i| at(i) < coord)..partition(self.n, |i| at(i) <= coord))
            }
            Index::File { sample, .. } => {
                // the first position past `before` lies in the block before the first block
                // whose sampled (first) coordinate is past it: read that block alone
                let blocks = sample.len() / nd;
                let first = |b: usize| &sample[b * nd..(b + 1) * nd];
                let edge = |before: &dyn Fn(&[u32]) -> bool| -> Result<usize, String> {
                    let b = partition(blocks, |b| before(first(b)));
                    if b == 0 {
                        return Ok(0);
                    }
                    let lo = (b - 1) * BLOCK;
                    let hi = (lo + BLOCK).min(self.n);
                    let block = self.coords_in(lo, hi)?;
                    Ok(lo + partition(hi - lo, |j| before(&block[j * nd..(j + 1) * nd])))
                };
                Ok(edge(&|c| c < coord)?..edge(&|c| c <= coord)?)
            }
        }
    }

    /// The coordinates of entries lo..hi, nd each.
    fn coords_in(&self, lo: usize, hi: usize) -> Result<Vec<u32>, String> {
        let nd = self.nd;
        match &self.index {
            Index::Mem { coords, .. } => Ok(coords[lo * nd..hi * nd].to_vec()),
            Index::File { coords_at, .. } => Ok(u32s(&self.read_at(coords_at + (lo * nd * 4) as u64, (hi - lo) * nd * 4)?)),
        }
    }

    /// Where entry i's bytes start and end in the entries part.
    fn span(&self, i: usize) -> Result<(u64, u64), String> {
        match &self.index {
            Index::Mem { ends, .. } => Ok((if i == 0 { 0 } else { ends[i - 1] }, ends[i])),
            Index::File { ends_at, .. } => {
                let from = if i == 0 { 0 } else { i - 1 };
                let e = u64s(&self.read_at(ends_at + (from * 8) as u64, (i + 1 - from) * 8)?);
                Ok(if i == 0 { (0, e[0]) } else { (e[0], e[1]) })
            }
        }
    }

    /// Every entry's end, read once for work on many entries.
    fn all_ends(&self) -> Result<std::borrow::Cow<'_, [u64]>, String> {
        match &self.index {
            Index::Mem { ends, .. } => Ok(std::borrow::Cow::Borrowed(ends)),
            Index::File { ends_at, .. } => Ok(std::borrow::Cow::Owned(u64s(&self.read_at(*ends_at, self.n * 8)?))),
        }
    }

    fn read_at(&self, at: u64, len: usize) -> Result<Vec<u8>, String> {
        let Entries::File(path, _) = &self.entries else { return Err("a history kept in memory has no file".into()) };
        let mut f = std::fs::File::open(path).map_err(|e| format!("{}: {e}", path.display()))?;
        f.seek(SeekFrom::Start(at)).map_err(|e| format!("{}: {e}", path.display()))?;
        let mut buf = vec![0u8; len];
        f.read_exact(&mut buf).map_err(|e| format!("{}: {e}", path.display()))?;
        Ok(buf)
    }

    /// For each of `keys` (sorted by cube, then coordinate), the version of the last entry this
    /// history holds for it. Many keys at once: one pass over the coordinates, not a lookup each.
    pub fn last_versions(&self, keys: &[crate::api::CellKey]) -> Result<Vec<Option<u64>>, String> {
        let mine: Vec<usize> = (0..keys.len()).filter(|&k| keys[k].0 == self.cube && keys[k].1.len() == self.nd_now()).collect();
        let mut out = vec![None; keys.len()];
        if mine.is_empty() || self.n == 0 {
            return Ok(out);
        }
        if mine.len() * 64 < self.n || !self.steps.is_empty() {
            for k in mine {
                if let Some(i) = self.range(keys[k].0, &keys[k].1)?.last() {
                    out[k] = Some(self.version_at(i));
                }
            }
            return Ok(out);
        }
        let nd = self.nd;
        let coords = self.coords_in(0, self.n)?;
        let at = |i: usize| &coords[i * nd..(i + 1) * nd];
        let mut i = 0;
        for k in mine {
            let key = keys[k].1.as_slice();
            while i < self.n && at(i) < key {
                i += 1;
            }
            let mut last = None;
            while i < self.n && at(i) == key {
                last = Some(i);
                i += 1;
            }
            out[k] = last.map(|j| self.version_at(j));
        }
        Ok(out)
    }

    /// The coordinates of the entries at these positions (ascending): read one at a time for a
    /// few, the whole list once for many.
    /// None for a cell a later reshape left nowhere to go (its history goes with it).
    pub fn coords_of(&self, at: &[usize]) -> Result<Vec<Option<Vec<u32>>>, String> {
        let nd = self.nd;
        if at.len() * 64 < self.n {
            return at.iter().map(|&i| self.coord(i)).collect();
        }
        let all = self.coords_in(0, self.n)?;
        Ok(at.iter().map(|&i| self.forth(all[i * nd..(i + 1) * nd].to_vec())).collect())
    }

    /// Entry i as a history entry.
    pub fn hist_entry(&self, i: usize) -> Result<HistEntry, String> {
        let (old, new) = self.entry(i)?;
        Ok(HistEntry { version: self.version_at(i), sandbox: self.sandbox_at(i).to_string(), op_id: self.op_id_at(i).clone(), old, new })
    }

    /// The old and new values of the entries at these positions, read with one pass over the file.
    pub fn entries_of(&self, at: &[usize]) -> Result<Vec<Entry>, String> {
        if at.is_empty() {
            return Ok(Vec::new());
        }
        if at.len() == self.len() {
            return self.entries();
        }
        let (body, ends) = (self.body()?, self.all_ends()?);
        at.iter().map(|&i| Self::parse(&body[if i == 0 { 0 } else { ends[i - 1] as usize }..ends[i] as usize])).collect()
    }

    fn body(&self) -> Result<std::borrow::Cow<'_, [u8]>, String> {
        match &self.entries {
            Entries::Mem(b) => Ok(std::borrow::Cow::Borrowed(b)),
            Entries::File(path, at) => {
                let mut f = std::fs::File::open(path).map_err(|e| format!("{}: {e}", path.display()))?;
                f.seek(SeekFrom::Start(*at)).map_err(|e| format!("{}: {e}", path.display()))?;
                let mut buf = Vec::new();
                f.read_to_end(&mut buf).map_err(|e| format!("{}: {e}", path.display()))?;
                Ok(std::borrow::Cow::Owned(buf))
            }
        }
    }

    pub fn len(&self) -> usize {
        self.n
    }

    /// Entry i's coordinates now (None: a later reshape left the cell nowhere to go).
    pub fn coord(&self, i: usize) -> Result<Option<Vec<u32>>, String> {
        Ok(self.forth(self.coords_in(i, i + 1)?))
    }

    /// The position of a cell of this load's cube, if the load changed it (a history file's last).
    pub fn find(&self, cube: usize, coord: &[u32]) -> Result<Option<usize>, String> {
        Ok(self.range(cube, coord)?.last())
    }

    fn parse(bytes: &[u8]) -> Result<Entry, String> {
        let mut r = Reader(bytes);
        let entry = (r.old()?, r.new()?);
        if !r.0.is_empty() {
            return Err("a load history entry is longer than its values".into());
        }
        Ok(entry)
    }

    /// One cell's old and new value.
    pub fn entry(&self, i: usize) -> Result<Entry, String> {
        let (start, end) = self.span(i)?;
        let len = (end - start) as usize;
        match &self.entries {
            Entries::Mem(b) => Self::parse(&b[start as usize..start as usize + len]),
            Entries::File(path, at) => {
                let mut f = std::fs::File::open(path).map_err(|e| format!("{}: {e}", path.display()))?;
                f.seek(SeekFrom::Start(at + start)).map_err(|e| format!("{}: {e}", path.display()))?;
                let mut buf = vec![0u8; len];
                f.read_exact(&mut buf).map_err(|e| format!("{}: {e}", path.display()))?;
                Self::parse(&buf)
            }
        }
    }

    /// Dec 8 (restructure_cube remove): every entry, a block of them at a time (never the whole
    /// history held), with its coordinate now (None: a later reshape left the cell nowhere), its
    /// version and its old value.
    pub fn each_old(&self, mut f: impl FnMut(Option<Vec<u32>>, u64, Option<V>) -> Result<(), String>) -> Result<(), String> {
        const CHUNK: usize = 1 << 20;
        let nd = self.nd;
        let mut lo = 0;
        while lo < self.n {
            let hi = (lo + CHUNK).min(self.n);
            let coords = self.coords_in(lo, hi)?;
            let ends: Vec<u64> = match &self.index {
                Index::Mem { ends, .. } => ends[lo..hi].to_vec(),
                Index::File { ends_at, .. } => u64s(&self.read_at(ends_at + (lo * 8) as u64, (hi - lo) * 8)?),
            };
            let start = if lo == 0 { 0 } else { self.span(lo)?.0 };
            let end = *ends.last().unwrap_or(&start);
            let body: std::borrow::Cow<'_, [u8]> = match &self.entries {
                Entries::Mem(b) => std::borrow::Cow::Borrowed(&b[start as usize..end as usize]),
                Entries::File(_, at) => std::borrow::Cow::Owned(self.read_at(at + start, (end - start) as usize)?),
            };
            let mut from = start;
            for i in lo..hi {
                let to = ends[i - lo];
                let (old, _) = Self::parse(&body[(from - start) as usize..(to - start) as usize])?;
                from = to;
                f(self.forth(coords[(i - lo) * nd..(i - lo + 1) * nd].to_vec()), self.version_at(i), old)?;
            }
            lo = hi;
        }
        Ok(())
    }

    /// Every cell's old and new value, in coordinate order.
    pub fn entries(&self) -> Result<Vec<Entry>, String> {
        let (body, ends) = (self.body()?, self.all_ends()?);
        let bytes: &[u8] = &body;
        use rayon::prelude::*;
        (0..self.len())
            .into_par_iter()
            .map(|i| Self::parse(&bytes[if i == 0 { 0 } else { ends[i - 1] as usize }..ends[i] as usize]))
            .collect()
    }
}

/// The first position in 0..n where `before` is false (`before` true, then false).
fn partition(n: usize, before: impl Fn(usize) -> bool) -> usize {
    let (mut lo, mut hi) = (0, n);
    while lo < hi {
        let mid = (lo + hi) / 2;
        if before(mid) { lo = mid + 1 } else { hi = mid }
    }
    lo
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn encoding_on_every_core_gives_the_same_bytes() {
        let nd = 3;
        let n = 200_003; // parts of 65,536 and a short last one
        let texts: Vec<u32> = ["a", "said, then", ""].iter().map(|t| crate::text::intern(t)).collect();
        let coords: Vec<Vec<u32>> = (0..n as u32).map(|i| vec![i, i % 12, i % 3]).collect();
        let news: Vec<Option<In>> = (0..n).map(|i| match i % 4 {
            0 => None,
            1 => Some(In::Num(Dec::scaled(i as i128 * 7 - 300_000, 2))),
            2 => Some(In::Text(texts[i % 3])),
            _ => Some(In::Num(Dec::scaled(-(i as i128), 0))),
        }).collect();
        let olds: Vec<Option<V>> = (0..n).map(|i| match i % 5 {
            0 => None,
            1 => Some(V::Fixed(i as i128 * 13, 2)),
            2 => Some(V::Float(i as f64 / 3.0)),
            3 => Some(V::Text(texts[i % 3])),
            _ => Some(V::Fixed(-(i as i128), 0)),
        }).collect();
        let cells: Vec<(&[u32], Option<V>, Option<&In>)> = (0..n).map(|i| (coords[i].as_slice(), olds[i], news[i].as_ref())).collect();
        assert!(encode_par(&cells, nd) == encode(&cells, nd));
        assert!(encode_par(&cells[..5], nd) == encode(&cells[..5], nd));
        assert!(encode_par(&[], nd) == encode(&[], nd));
    }

    #[test]
    fn written_and_read_back() {
        let dir = std::env::temp_dir().join(format!("niisa-loadhist-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let big = Dec { coef: "123456789012345678901234567890123456789012".parse().unwrap(), exp: -3, neg_zero: false };
        let cells: Vec<(Vec<u32>, Entry)> = vec![
            (vec![0, 1], (None, Some(In::Num(Dec { coef: BigInt::from(-5), exp: -2, neg_zero: false })))),
            (vec![0, 5], (Some(V::Fixed(150, 2)), Some(In::Num(Dec { coef: BigInt::from(0), exp: 0, neg_zero: true })))),
            (vec![1, 0], (Some(V::Fixed(i128::MIN, 6)), Some(In::Num(Dec { coef: BigInt::from(i128::MAX), exp: i64::MIN, neg_zero: false })))),
            (vec![2, 2], (Some(V::Float(0.5)), Some(In::Num(big.clone())))),
            (vec![3, 0], (Some(V::Text(crate::text::intern("was"))), Some(In::Text(crate::text::intern("now"))))),
        ];
        let refs: Vec<(&[u32], Entry)> = cells.iter().map(|(c, e)| (c.as_slice(), e.clone())).collect();
        for d in [None, Some(dir.as_path())] {
            let (h, desc) = LoadHist::write(d, 7, "sb3", &json!("op"), 2, 2, &refs).unwrap();
            let h = match d {
                Some(dir) => LoadHist::open(dir, &desc).unwrap(),
                None => h,
            };
            assert_eq!((h.version, h.cube, h.len(), h.sandbox.as_str()), (7, 2, 5, "sb3"));
            assert_eq!(h.find(2, &[0, 5]).unwrap(), Some(1));
            assert_eq!((h.find(2, &[0, 4]).unwrap(), h.find(1, &[0, 5]).unwrap()), (None, None));
            assert!(matches!(h.entry(1).unwrap(), (Some(V::Fixed(150, 2)), Some(In::Num(_)))));
            let all = h.entries().unwrap();
            assert!(matches!(&all[0].1, Some(In::Num(d)) if d.coef == BigInt::from(-5) && d.exp == -2));
            assert!(matches!(&all[1].1, Some(In::Num(d)) if d.neg_zero && d.coef == BigInt::from(0)));
            assert!(matches!(&all[2], (Some(V::Fixed(n, 6)), Some(In::Num(d))) if *n == i128::MIN && d.coef == BigInt::from(i128::MAX) && d.exp == i64::MIN));
            assert!(matches!(&all[3], (Some(V::Float(f)), Some(In::Num(d))) if *f == 0.5 && d.coef == big.coef && d.exp == -3));
            assert!(matches!(&all[4], (Some(V::Text(a)), Some(In::Text(b))) if &*crate::text::get(*a) == "was" && &*crate::text::get(*b) == "now"));
        }
        std::fs::remove_dir_all(&dir).unwrap();
    }

    /// Dec 8: a load written as it comes (LoadWriter) is the same file as one written whole,
    /// across many blocks, and refuses cells out of order.
    #[test]
    fn streamed_is_the_same_file() {
        let dir = std::env::temp_dir().join(format!("niisa-loadhist-stream-{}", std::process::id()));
        let (a, b) = (dir.join("a"), dir.join("b"));
        std::fs::create_dir_all(&a).unwrap();
        std::fs::create_dir_all(&b).unwrap();
        let cells: Vec<(Vec<u32>, Entry)> = (0..3000u32).map(|i| (vec![i / 7, i % 7, 3], (
            if i % 3 == 0 { None } else { Some(V::Fixed(i as i128, 2)) },
            if i % 5 == 0 { None } else { Some(In::Num(Dec { coef: BigInt::from(i), exp: -1, neg_zero: false })) }))).collect();
        let refs: Vec<(&[u32], Entry)> = cells.iter().map(|(c, e)| (c.as_slice(), e.clone())).collect();
        let (_, whole) = LoadHist::write(Some(&a), 4, "sb", &json!("op"), 1, 3, &refs).unwrap();
        for d in [Some(b.as_path()), None] {
            let mut w = LoadHist::writer(d, 4, "sb", &json!("op"), 1, 3).unwrap();
            for (c, (o, n)) in &cells {
                w.put(c, *o, n.clone()).unwrap();
            }
            let (h, desc) = w.finish().unwrap();
            assert_eq!(h.len(), 3000);
            assert_eq!(h.find(1, &[100, 3, 3]).unwrap(), Some(703));
            assert!(matches!(h.entry(703).unwrap(), (Some(V::Fixed(703, 2)), Some(In::Num(_)))));
            if d.is_some() {
                assert_eq!(desc, whole);
                assert_eq!(std::fs::read(a.join("loads/v4-1.load")).unwrap(), std::fs::read(b.join("loads/v4-1.load")).unwrap());
                assert_eq!(std::fs::read_dir(b.join("loads")).unwrap().count(), 1, "no parts left behind");
            }
        }
        let mut w = LoadHist::writer(None, 4, "sb", &json!("op"), 1, 2).unwrap();
        w.put(&[1, 1], None, None).unwrap();
        assert!(w.put(&[1, 0], None, None).is_err());
        std::fs::remove_dir_all(&dir).unwrap();
    }

    /// Many blocks: a load's cells found from the sampled index and the file as from memory,
    /// one at a time and all at once, and a commit history whose entries for one cell cross
    /// a block boundary.
    #[test]
    fn found_across_blocks() {
        let dir = std::env::temp_dir().join(format!("niisa-loadhist-blocks-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let cells: Vec<(Vec<u32>, Entry)> = (0..2000u32)
            .map(|i| (vec![i / 40, (i % 40) * 2], (Some(V::Fixed(i as i128, 0)), Some(In::Num(Dec { coef: BigInt::from(i + 1), exp: 0, neg_zero: false })))))
            .collect();
        let refs: Vec<(&[u32], Entry)> = cells.iter().map(|(c, e)| (c.as_slice(), e.clone())).collect();
        let (mem, _) = LoadHist::write(None, 9, "sb", &json!(null), 0, 2, &refs).unwrap();
        let (_, desc) = LoadHist::write(Some(&dir), 9, "sb", &json!(null), 0, 2, &refs).unwrap();
        let file = LoadHist::open(&dir, &desc).unwrap();
        assert!(file.bytes() * 20 < mem.bytes(), "{} {}", file.bytes(), mem.bytes());
        let mut keys: Vec<crate::api::CellKey> = Vec::new();
        for (i, (c, _)) in cells.iter().enumerate() {
            assert_eq!(file.find(0, c).unwrap(), Some(i));
            assert_eq!(file.coord(i).unwrap(), Some(c.clone())); // no reshape: every cell has its place
            let odd = vec![c[0], c[1] + 1]; // between two cells: in neither
            assert_eq!(file.find(0, &odd).unwrap(), None);
            keys.push((0, c.clone()));
            keys.push((0, odd));
        }
        keys.push((0, vec![99, 0])); // past the last
        keys.sort();
        let want: Vec<Option<u64>> = keys.iter().map(|k| mem.find(0, &k.1).unwrap().map(|_| 9)).collect();
        assert_eq!(file.last_versions(&keys).unwrap(), want); // all at once
        assert_eq!(file.last_versions(&keys[..10]).unwrap(), want[..10].to_vec()); // one at a time
        let at: Vec<usize> = (0..2000).step_by(7).collect();
        assert_eq!(file.coords_of(&at).unwrap(), mem.coords_of(&at).unwrap());
        assert_eq!(format!("{:?}", file.entries_of(&at).unwrap()), format!("{:?}", mem.entries_of(&at).unwrap()));

        // a commit history: 300 entries for one cell, from position 100 on, crossing block 1
        let mut hist: Vec<(Vec<u32>, HistEntry)> = (0..700u32)
            .map(|i| {
                let coord = if (100..400).contains(&i) { vec![5, 5] } else if i < 100 { vec![0, i] } else { vec![9, i] };
                (coord, HistEntry { version: 10 + i as u64, sandbox: "s".into(), op_id: json!(null), old: None, new: Some(In::Num(Dec { coef: BigInt::from(i), exp: 0, neg_zero: false })) })
            })
            .collect();
        let desc = LoadHist::write_history(&dir, 800, 0, 2, &mut hist).unwrap();
        let h = LoadHist::open(&dir, &desc).unwrap();
        assert_eq!(h.range(0, &[5, 5]).unwrap(), 100..400);
        assert_eq!(h.last_versions(&[(0, vec![5, 5])]).unwrap(), vec![Some(409)]);
        assert_eq!(h.range(0, &[0, 99]).unwrap(), 99..100);
        assert_eq!(h.range(0, &[9, 400]).unwrap(), 400..401);
        assert_eq!(h.range(0, &[5, 4]).unwrap(), 100..100);

        // Dec 26: sandboxes and op ids looked up only when they change. Runs of the same, a
        // return to an earlier one, and objects equal in value but written in another order
        // (each its own table entry, keyed by the written form) all read back as written.
        let ops = [json!("a"), json!(7), json!(null), json!({"x": 1, "y": 2}), json!({"y": 2, "x": 1}), json!([1, {"b": 1, "a": 2}]), json!("a")];
        let mut hist: Vec<(Vec<u32>, HistEntry)> = (0..300u32)
            .map(|i| {
                let k = (i / 5) as usize % ops.len();
                (vec![i / 3, i % 3], HistEntry { version: 1 + (i % 4) as u64, sandbox: ["", "s1", "s2", ""][(i / 7) as usize % 4].into(), op_id: ops[k].clone(), old: None, new: None })
            })
            .collect();
        let want: Vec<(Vec<u32>, u64, String, String)> = {
            let mut w: Vec<_> = hist.iter().map(|(c, e)| (c.clone(), e.version, e.sandbox.clone(), e.op_id.to_string())).collect();
            w.sort_by(|a, b| a.0.cmp(&b.0).then(a.1.cmp(&b.1)));
            w
        };
        let desc = LoadHist::write_history(&dir, 801, 0, 2, &mut hist).unwrap();
        let h = LoadHist::open(&dir, &desc).unwrap();
        for (i, (c, v, sb, op)) in want.iter().enumerate() {
            let e = h.hist_entry(i).unwrap();
            assert_eq!((h.coord(i).unwrap().as_ref(), e.version, &e.sandbox, e.op_id.to_string()), (Some(c), *v, sb, op.clone()), "entry {i}");
        }
        std::fs::remove_dir_all(&dir).unwrap();
    }
}
