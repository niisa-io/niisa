// SPDX-License-Identifier: AGPL-3.0-only
//! Text cells: a string pool and a text store beside the numeric leaf store.
//!
//! Text is input only (comments, codes, statuses). It never consolidates and no rule reads or
//! calculates it, so text cells live outside the numeric engine: the engine sees them as float
//! cells that hold nothing. Values are interned in one process-wide pool (identical strings
//! share an id); cells hold ids. The pool only grows: a string written and later replaced keeps
//! its slot until the process ends.
//!
//! Sandboxes follow the numeric overlays: a sandbox holds its own writes, and when the base
//! changes a cell every open sandbox pins the old value, so it goes on seeing the base it
//! branched from.
//!
//! On disk each cube's text cells are `<Cube>.text`: JSON {"format": 1, "cells": [[[element
//! ids], "text"], ...]} in coordinate order, written atomically.

use std::collections::{BTreeMap, HashMap};
use std::path::Path;
use std::sync::{Arc, Mutex, MutexGuard, OnceLock, RwLock};

use serde_json::{json, Value};

/// Text cells hold at most this many bytes of UTF-8.
pub const MAX_TEXT_BYTES: usize = 65_536;

#[derive(Default)]
struct Pool {
    strs: Vec<Arc<str>>,
    ids: HashMap<Arc<str>, u32>,
}

fn pool() -> &'static RwLock<Pool> {
    static POOL: OnceLock<RwLock<Pool>> = OnceLock::new();
    POOL.get_or_init(|| RwLock::new(Pool::default()))
}

/// The id of a string, adding it to the pool if new.
pub fn intern(s: &str) -> u32 {
    if let Some(&id) = pool().read().unwrap().ids.get(s) {
        return id;
    }
    let mut p = pool().write().unwrap();
    if let Some(&id) = p.ids.get(s) {
        return id;
    }
    let id = p.strs.len() as u32;
    let a: Arc<str> = Arc::from(s);
    p.strs.push(a.clone());
    p.ids.insert(a, id);
    id
}

/// The string behind an id.
pub fn get(id: u32) -> Arc<str> {
    pool().read().unwrap().strs[id as usize].clone()
}

type Cells = BTreeMap<Vec<u32>, u32>;

/// One counter for every text store: a base change takes the next number (incremental links).
static TEXT_CHANGES: std::sync::atomic::AtomicU64 = std::sync::atomic::AtomicU64::new(1);

pub struct TextStore {
    /// Per cube: the base's text cells.
    pub base: Vec<Cells>,
    /// Per cube: the number (TEXT_CHANGES) of its base's last change, 0 if none since loaded. A
    /// link mapping an attribute reads its texts, so a change here means a full read.
    changed: Vec<u64>,
    /// Per sandbox overlay, per cube: the sandbox's value where it differs from the base
    /// (None: no text, though the base has some). Each behind its own lock, so a sandbox's
    /// text is written with the model held only shared (concurrency Step E); code holding the
    /// store exclusively takes no lock. A leaf lock: nothing else is locked while it is held.
    overlays: crate::append::OvMap<Mutex<Own>>,
}

/// A sandbox's own text cells, per cube.
pub type Own = Vec<BTreeMap<Vec<u32>, Option<u32>>>;

/// In a sandbox's own cells of a cube, the empty coordinate (no cell has it) says the base's
/// cells of that cube are not seen there: the sandbox holds them itself, at the cube's shape in
/// its model (Dec 6: restructure_cube add gives a cube's cells a longer coordinate, and the
/// sandbox, or a sandbox left on the old model by such a commit, looked the base's text cells
/// up at the wrong one and saw none).
const HIDE: &[u32] = &[];

fn hides(m: Option<&BTreeMap<Vec<u32>, Option<u32>>>) -> bool {
    m.is_some_and(|m| m.contains_key(HIDE))
}

/// Whether `own` holds cube `c`'s cells in place of the base's (HIDE).
pub fn hidden(own: &Own, c: usize) -> bool {
    hides(own.get(c))
}

fn lock(m: &Mutex<Own>) -> MutexGuard<'_, Own> {
    m.lock().unwrap_or_else(|e| e.into_inner())
}

fn own_mut(m: &mut Mutex<Own>) -> &mut Own {
    m.get_mut().unwrap_or_else(|e| e.into_inner())
}

/// What the server's text pool holds (resources.rs): every distinct text once, shared by all
/// models, and its index. Estimated from lengths.
pub fn pool_bytes() -> usize {
    let p = pool().read().unwrap();
    let strs: usize = p.strs.iter().map(|s| s.len() + 16).sum();
    strs + p.strs.capacity() * std::mem::size_of::<Arc<str>>() + crate::resources::std_map_bytes::<Arc<str>, u32>(p.ids.capacity())
}

/// A B-tree's bytes for n entries whose keys hold `key_len` u32s: the entries, the key vectors
/// and the nodes' spare room (about a third), estimated.
fn tree_bytes<V>(n: usize, key_len: usize) -> usize {
    n * ((std::mem::size_of::<Vec<u32>>() + std::mem::size_of::<V>()) * 4 / 3 + key_len * 4)
}

impl TextStore {
    /// A cube's base text cells, in bytes (estimated; the texts themselves are in the pool).
    pub fn cube_bytes(&self, c: usize) -> usize {
        self.base.get(c).map_or(0, |m| tree_bytes::<u32>(m.len(), m.keys().next().map_or(0, |k| k.len())))
    }

    /// The text cells a sandbox's overlay changes, per cube, in bytes (estimated).
    pub fn overlay_bytes(&self, id: u32) -> Vec<usize> {
        let Some(o) = self.overlays.get(&id) else { return vec![0; self.base.len()] };
        let o = lock(o);
        (0..self.base.len()).map(|c| o.get(c).map_or(0, |m| tree_bytes::<Option<u32>>(m.len(), m.keys().next().map_or(0, |k| k.len())))).collect()
    }

    pub fn new(cubes: usize) -> TextStore {
        TextStore { base: vec![Cells::new(); cubes], changed: vec![0; cubes], overlays: crate::append::OvMap::new() }
    }

    /// Read every cube's `<Cube>.text` in `dir` (a missing file means no text cells).
    pub fn load(dir: &Path, cube_names: &[String], reshapes: &[crate::structure::Reshape]) -> Result<TextStore, String> {
        let mut store = TextStore::new(cube_names.len());
        let upto = crate::segments::confirmed(dir);
        for (ci, name) in cube_names.iter().enumerate() {
            for (coord, s) in read_cube(dir, name, upto, (reshapes, ci))?.0 {
                store.base[ci].insert(coord, intern(&s));
            }
        }
        Ok(store)
    }

    pub fn get(&self, overlay: Option<u32>, c: usize, coord: &[u32]) -> Option<u32> {
        if let Some(o) = overlay.and_then(|o| self.overlays.get(&o)) {
            let o = lock(o);
            if let Some(v) = o.get(c).and_then(|m| m.get(coord)) {
                return *v;
            }
            if hides(o.get(c)) {
                return None;
            }
        }
        self.base.get(c).and_then(|m| m.get(coord)).copied()
    }

    /// Room for cube `c` (a cube added through MCP, 8a.4) in the base and every overlay.
    fn grow(&mut self, c: usize) {
        if self.changed.len() <= c {
            self.changed.resize(c + 1, 0);
        }
        if self.base.len() <= c {
            self.base.resize(c + 1, Cells::new());
        }
        for o in self.overlays.values_mut().map(own_mut) {
            if o.len() <= c {
                o.resize(c + 1, BTreeMap::new());
            }
        }
    }

    /// Set a base cell; every open sandbox keeps seeing the old value.
    pub fn set_base(&mut self, c: usize, coord: &[u32], v: Option<u32>) {
        self.grow(c);
        let old = self.base[c].get(coord).copied();
        if old == v {
            return;
        }
        self.changed[c] = TEXT_CHANGES.fetch_add(1, std::sync::atomic::Ordering::Relaxed);
        for o in self.overlays.values_mut().map(own_mut) {
            if !hides(o.get(c)) {
                o[c].entry(coord.to_vec()).or_insert(old);
            }
        }
        match v {
            Some(id) => self.base[c].insert(coord.to_vec(), id),
            None => self.base[c].remove(coord),
        };
    }

    /// The number of the last base change among these cubes (0: none since loaded).
    pub fn last_change(&self, cubes: &[usize]) -> u64 {
        cubes.iter().map(|&c| self.changed.get(c).copied().unwrap_or(0)).max().unwrap_or(0)
    }

    /// Set a sandbox's cell (its overlay made by create_overlay). A cube only the sandbox has
    /// (8a.4) gets room in its overlay alone; the base reads it as having none.
    pub fn set_in(&self, overlay: u32, c: usize, coord: &[u32], v: Option<u32>) {
        let mut o = lock(self.overlays.get(&overlay).expect("a sandbox's text overlay"));
        if o.len() <= c {
            o.resize(c + 1, BTreeMap::new());
        }
        o[c].insert(coord.to_vec(), v);
    }

    /// A sandbox sees the base's value there again (8b: a delete's clear taken back).
    pub fn unset_in(&self, overlay: u32, c: usize, coord: &[u32]) {
        if let Some(o) = self.overlays.get(&overlay) {
            if let Some(m) = lock(o).get_mut(c) {
                m.remove(coord);
            }
        }
    }

    /// `create_overlay` with the model held shared (docs/create-sandbox-alongside.md); it waits
    /// apart until `absorb_fresh`.
    pub fn create_fresh_overlay(&self, overlay: u32) {
        self.overlays.add_fresh(overlay, Mutex::new(vec![BTreeMap::new(); self.base.len()]));
    }

    /// Take in the overlays opened beside other calls (the model held alone).
    pub fn absorb_fresh(&mut self) {
        self.overlays.settle();
    }

    pub fn create_overlay(&mut self, overlay: u32) {
        self.overlays.insert(overlay, Mutex::new(vec![BTreeMap::new(); self.base.len()]));
    }

    pub fn drop_overlay(&mut self, overlay: u32) {
        self.overlays.remove(&overlay);
    }

    /// A sandbox's text cells at its new model's numbers, without moving them (5b.1: a
    /// rebuild beside readers works them out; the install puts them in place).
    /// `cube` gives each cube's new index (for HIDE).
    pub fn moved(&self, overlay: u32, to: impl Fn(usize, &[u32]) -> Option<(usize, Vec<u32>)>, cube: impl Fn(usize) -> Option<usize>)
                 -> Option<Vec<BTreeMap<Vec<u32>, Option<u32>>>> {
        let old = lock(self.overlays.get(&overlay)?);
        let mut moved: Vec<BTreeMap<Vec<u32>, Option<u32>>> = vec![BTreeMap::new(); self.base.len()];
        for (c, cells) in old.iter().enumerate() {
            for (coord, v) in cells {
                let to_cell = if coord.is_empty() { cube(c).map(|c2| (c2, Vec::new())) } else { to(c, coord) };
                if let Some((c2, k2)) = to_cell {
                    if moved.len() <= c2 {
                        moved.resize(c2 + 1, BTreeMap::new());
                    }
                    moved[c2].insert(k2, *v);
                }
            }
        }
        Some(moved)
    }

    /// A sandbox's text cells (None: it has none of its own).
    /// Held locked: take no other lock of this sandbox's text while it is held.
    pub fn overlay(&self, overlay: u32) -> Option<MutexGuard<'_, Own>> {
        self.overlays.get(&overlay).map(lock)
    }

    /// Base cells of cube `c` that `own` (a sandbox's own cells) does not give, put in its cube
    /// `c2` at `to`, and HIDE there: the sandbox holds the cube's cells itself from now on.
    pub fn copy_base(&self, own: &mut Own, c: usize, c2: usize, to: impl Fn(&[u32]) -> Option<Vec<u32>>) {
        if own.len() <= c2 {
            own.resize(c2 + 1, BTreeMap::new());
        }
        for (k, id) in self.base.get(c).into_iter().flatten() {
            if let Some(k2) = to(k) {
                own[c2].entry(k2).or_insert(Some(*id));
            }
        }
        own[c2].insert(HIDE.to_vec(), None);
    }

    /// Cube `c`'s base cells moved by `forward` (a commit's reshape, Dec 6), or dropped where it
    /// gives none; each open sandbox first takes a copy of them where it is (it keeps the old
    /// model until it refreshes).
    pub fn reshape_base(&mut self, c: usize, forward: impl Fn(&[u32]) -> Option<Vec<u32>>) {
        self.grow(c);
        let base = std::mem::take(&mut self.base[c]);
        for o in self.overlays.values_mut().map(own_mut) {
            if !hides(o.get(c)) {
                for (k, id) in &base {
                    o[c].entry(k.clone()).or_insert(Some(*id));
                }
                o[c].insert(HIDE.to_vec(), None);
            }
        }
        self.base[c] = base.into_iter().filter_map(|(k, id)| forward(&k).map(|k2| (k2, id))).collect();
        self.changed[c] = TEXT_CHANGES.fetch_add(1, std::sync::atomic::Ordering::Relaxed);
    }

    /// `cells` with the sandbox's own cells given (`moved`), in place of those it holds.
    pub fn cells_with(&self, own: Option<&Vec<BTreeMap<Vec<u32>, Option<u32>>>>, c: usize) -> Vec<(Vec<u32>, u32)> {
        let mut out: BTreeMap<Vec<u32>, u32> = if hides(own.and_then(|o| o.get(c))) { BTreeMap::new() } else { self.base.get(c).cloned().unwrap_or_default() };
        if let Some(o) = own.and_then(|o| o.get(c)) {
            for (k, v) in o.iter().filter(|(k, _)| !k.is_empty()) {
                match v {
                    Some(id) => out.insert(k.clone(), *id),
                    None => out.remove(k),
                };
            }
        }
        out.into_iter().collect()
    }

    /// A sandbox's text cells as they are, to put back with restore_overlay.
    pub fn overlay_copy(&self, overlay: u32) -> Option<Vec<BTreeMap<Vec<u32>, Option<u32>>>> {
        self.overlays.get(&overlay).map(|o| lock(o).clone())
    }

    pub fn restore_overlay(&mut self, overlay: u32, cells: Own) {
        self.overlays.insert(overlay, Mutex::new(cells));
    }

    /// The text cells a sandbox (or the base) sees in a cube, in coordinate order.
    pub fn cells(&self, overlay: Option<u32>, c: usize) -> Vec<(Vec<u32>, u32)> {
        let own = overlay.and_then(|o| self.overlays.get(&o)).map(lock);
        let mut out: BTreeMap<Vec<u32>, u32> =
            if hides(own.as_ref().and_then(|o| o.get(c))) { BTreeMap::new() } else { self.base.get(c).cloned().unwrap_or_default() };
        if let Some(o) = own {
            for (k, v) in o.get(c).into_iter().flatten().filter(|(k, _)| !k.is_empty()) {
                match v {
                    Some(id) => out.insert(k.clone(), *id),
                    None => out.remove(k),
                };
            }
        }
        out.into_iter().collect()
    }
}

/// The cells of a `<Cube>.text` file; none if it does not exist.
#[cfg(test)]
pub fn read_file(path: &Path) -> Result<Vec<(Vec<u32>, String)>, String> {
    Ok(read_any(path)?.0.into_iter().filter_map(|(k, v)| v.map(|v| (k, v))).collect())
}

/// A text file's cells (a segment's null: a cell cleared) and `through` (segments.rs; 0 when
/// absent).
fn read_any(path: &Path) -> Result<(Vec<(Vec<u32>, Option<String>)>, u64), String> {
    if !path.exists() {
        return Ok((Vec::new(), 0));
    }
    let bytes = crate::integrity::read(path)?;
    // Dec 26: read straight into cells (no tree of values first); anything it refuses goes
    // the old way, for the same message.
    #[derive(serde::Deserialize)]
    struct Doc {
        format: u64,
        #[serde(default)]
        through: u64,
        cells: Vec<(Vec<u32>, Option<String>)>,
    }
    if let Ok(d) = serde_json::from_slice::<Doc>(&bytes) {
        if d.format == 1 {
            return Ok((d.cells, d.through));
        }
    }
    let doc: Value = serde_json::from_slice(&bytes).map_err(|e| format!("{}: {e}", path.display()))?;
    if doc.get("format").and_then(Value::as_u64) != Some(1) {
        return Err(format!("{}: unknown text file format", path.display()));
    }
    let bad = || format!("{}: malformed text cell", path.display());
    let mut out = Vec::new();
    for cell in doc.get("cells").and_then(Value::as_array).ok_or_else(bad)? {
        let coord = cell[0].as_array().ok_or_else(bad)?.iter().map(|x| x.as_u64().map(|e| e as u32)).collect::<Option<Vec<u32>>>().ok_or_else(bad)?;
        let v = match &cell[1] {
            Value::Null => None,
            v => Some(v.as_str().ok_or_else(bad)?.to_string()),
        };
        out.push((coord, v));
    }
    Ok((out, doc.get("through").and_then(Value::as_u64).unwrap_or(0)))
}

/// How many cells a text file holds, and its `through`, without reading the texts.
fn count_any(path: &Path) -> Result<(usize, u64), String> {
    if !path.exists() {
        return Ok((0, 0));
    }
    #[derive(serde::Deserialize)]
    struct Doc {
        #[serde(default)]
        through: u64,
        cells: Vec<serde::de::IgnoredAny>,
    }
    match serde_json::from_slice::<Doc>(&crate::integrity::read(path)?) {
        Ok(d) => Ok((d.cells.len(), d.through)),
        Err(_) => read_any(path).map(|(c, t)| (c.len(), t)),
    }
}

/// A text file's bytes (unsealed): `{"format":1,"through":N,"cells":[[coord,text or null],...]}`,
/// the same bytes as building it from json! values, without building them.
fn encode<'a>(through: Option<u64>, cells: impl Iterator<Item = (&'a [u32], Option<&'a str>)>) -> Vec<u8> {
    #[derive(serde::Serialize)]
    struct Doc<'a> {
        format: u32,
        #[serde(skip_serializing_if = "Option::is_none")]
        through: Option<u64>,
        cells: Vec<(&'a [u32], Option<&'a str>)>,
    }
    serde_json::to_vec(&Doc { format: 1, through, cells: cells.collect() }).unwrap()
}

/// The newest segment a base holds (0 without one).
pub fn through(path: &Path) -> Result<u64, String> {
    Ok(read_any(path)?.1)
}

/// A cube's text cells: `<Cube>.text`, then its segments in order (segments.rs); and the newest
/// segment read. Segments up to `upto` (segments::list).
/// The cube's reshapes (Dec 6) and its index: what was written in an older shape is read through them.
pub type Shape<'a> = (&'a [crate::structure::Reshape], usize);

/// Cells written at `written`, in the cube's shape now (those with nowhere to go dropped).
fn now_shaped(cells: Vec<(Vec<u32>, Option<String>)>, shape: Shape, written: u64) -> Vec<(Vec<u32>, Option<String>)> {
    let steps = crate::structure::reshapes_after(shape.0, shape.1, written);
    if steps.is_empty() {
        return cells;
    }
    cells.into_iter().filter_map(|(k, v)| crate::structure::reshape_forward(&steps, &k).map(|t| (t, v))).collect()
}

pub fn read_cube(dir: &Path, stem: &str, upto: u64, shape: Shape) -> Result<(BTreeMap<Vec<u32>, String>, u64), String> {
    let (base, mut through) = read_any(&dir.join(format!("{stem}.text")))?;
    let mut cells: BTreeMap<Vec<u32>, String> = now_shaped(base, shape, through).into_iter().filter_map(|(k, v)| v.map(|v| (k, v))).collect();
    for (seq, p) in crate::segments::list(dir, stem, "text", through, upto)? {
        for (k, v) in now_shaped(read_any(&p)?.0, shape, seq) {
            match v {
                Some(s) => cells.insert(k, s),
                None => cells.remove(&k),
            };
        }
        through = seq;
    }
    Ok((cells, through))
}

/// Write a cube's `<Cube>.text` over its text segments up to `through`, then delete them. With
/// no cells and no segments the file is removed.
pub fn write_base(dir: &Path, stem: &str, cells: &BTreeMap<Vec<u32>, String>, through: u64, shape: Shape) -> Result<(), String> {
    write_base_from(dir, stem, cells.iter().map(|(k, s)| (k.as_slice(), s.as_str())), cells.is_empty(), through, shape)
}

fn write_base_from<'a>(dir: &Path, stem: &str, cells: impl Iterator<Item = (&'a [u32], &'a str)>, empty: bool, through: u64, shape: Shape) -> Result<(), String> {
    let path = dir.join(format!("{stem}.text"));
    // Dec 6: a base has the cube's shape now; its `through` says which (load::shape_through)
    let through = shape.0.iter().filter(|r| r.cube == shape.1).map(|r| r.version).fold(through, u64::max);
    if through == 0 && empty {
        write_file(&path, &BTreeMap::new())?;
    } else {
        let cells = cells.filter(|(_, s)| !s.is_empty()).map(|(k, s)| (k, Some(s)));
        crate::integrity::write_json(&path, encode((through != 0).then_some(through), cells))?;
    }
    crate::segments::drop_through(dir, stem, "text", through)
}

/// A checkpoint's text changes for one cube (later changes win; None clears) as segment `seq`,
/// folded into the base past `MAX_SEGMENTS` segments or a quarter of the base's cells.
pub fn write_segment(dir: &Path, stem: &str, seq: u64, changes: &[(Vec<u32>, Option<String>)], shape: Shape) -> Result<bool, String> {
    write_segment_with(dir, stem, seq, changes, shape, old_segments())
}

fn write_segment_with(dir: &Path, stem: &str, seq: u64, changes: &[(Vec<u32>, Option<String>)], shape: Shape, old: bool) -> Result<bool, String> {
    let mut last: BTreeMap<&Vec<u32>, &Option<String>> = BTreeMap::new();
    for (k, v) in changes {
        last.insert(k, v);
    }
    // An empty text is a cleared cell (as merge_into_text).
    fn text<'a>(v: &&'a Option<String>) -> Option<&'a str> {
        v.as_deref().filter(|s| !s.is_empty())
    }
    if old {
        let doc = json!({"format": 1, "cells": last.iter().map(|(k, v)| json!([k, text(v)])).collect::<Vec<_>>()});
        crate::segments::write(dir, stem, seq, "text", &crate::integrity::seal_json(serde_json::to_vec(&doc).unwrap()))?;
        let (base, through) = read_any(&dir.join(format!("{stem}.text")))?;
        let segs = crate::segments::list(dir, stem, "text", through, seq)?;
        let mut seg_cells = 0;
        for (_, p) in &segs {
            seg_cells += read_any(p)?.0.len();
        }
        if segs.len() > crate::segments::MAX_SEGMENTS || seg_cells * 4 > base.len() {
            let (cells, through) = read_cube(dir, stem, seq, shape)?;
            write_base(dir, stem, &cells, through, shape)?;
            return Ok(true);
        }
        return Ok(false);
    }
    // Dec 26: whether this segment folds is decided first, from counts alone, so a fold writes
    // the base once and no segment (it wrote the segment, read it back, then wrote the base).
    let (base, through) = count_any(&dir.join(format!("{stem}.text")))?;
    let segs = crate::segments::list(dir, stem, "text", through, seq.saturating_sub(1))?;
    let mut seg_cells = last.len();
    for (_, p) in &segs {
        seg_cells += count_any(p)?.0;
    }
    if segs.len() + 1 > crate::segments::MAX_SEGMENTS || seg_cells * 4 > base {
        if base == 0 && segs.is_empty() {
            // nothing on disk to merge with: the changes are the base
            let cells = last.iter().filter_map(|(k, v)| text(v).map(|s| (k.as_slice(), s)));
            write_base_from(dir, stem, cells, false, seq, shape)?;
        } else {
            let (mut cells, _) = read_cube(dir, stem, seq.saturating_sub(1), shape)?;
            for (k, v) in &last {
                match text(v) {
                    Some(s) => cells.insert((*k).clone(), s.to_string()),
                    None => cells.remove(*k),
                };
            }
            write_base(dir, stem, &cells, seq, shape)?;
        }
        return Ok(true);
    }
    crate::segments::write(dir, stem, seq, "text", &crate::integrity::seal_json(encode(None, last.iter().map(|(k, v)| (k.as_slice(), text(v))))))?;
    Ok(false)
}

/// NIISA_OLD_TEXT_SEGMENTS=1: a checkpoint writes each text segment, reads it back to decide
/// on a fold, then writes the base (before Dec 26).
fn old_segments() -> bool {
    std::env::var("NIISA_OLD_TEXT_SEGMENTS").is_ok_and(|v| v == "1")
}

/// Write a cube's text cells (sorted by coordinate; empty strings are dropped) atomically.
/// With no cells the file is removed.
pub fn write_file(path: &Path, cells: &BTreeMap<Vec<u32>, String>) -> Result<(), String> {
    if cells.is_empty() {
        if let (true, Some(dir), Some(name)) = (path.exists(), path.parent(), path.file_name().and_then(|n| n.to_str())) {
            crate::manifest::set(dir, name, false)?;
        }
        return match std::fs::remove_file(path) {
            Ok(()) => Ok(()),
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => Ok(()),
            Err(e) => Err(format!("{}: {e}", path.display())),
        };
    }
    crate::integrity::write_json(path, encode(None, cells.iter().filter(|(_, s)| !s.is_empty()).map(|(k, s)| (k.as_slice(), Some(s.as_str())))))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn pool_shares_ids() {
        let a = intern("approved");
        assert_eq!(intern("approved"), a);
        assert_ne!(intern("rejected"), a);
        assert_eq!(&*get(a), "approved");
    }

    #[test]
    fn sandboxes_pin_the_base() {
        let mut t = TextStore::new(1);
        let x = intern("x");
        let y = intern("y");
        t.set_base(0, &[1, 2], Some(x));
        t.create_overlay(7);
        t.set_base(0, &[1, 2], Some(y));
        t.set_base(0, &[3, 4], Some(y));
        assert_eq!(t.get(Some(7), 0, &[1, 2]), Some(x));
        assert_eq!(t.get(Some(7), 0, &[3, 4]), None);
        assert_eq!(t.get(None, 0, &[1, 2]), Some(y));
        t.set_in(7, 0, &[1, 2], None);
        assert_eq!(t.cells(Some(7), 0), vec![]);
        t.drop_overlay(7);
        assert_eq!(t.cells(None, 0).len(), 2);
    }

    #[test]
    fn encoding_matches_the_value_tree() {
        let cells: Vec<(Vec<u32>, Option<String>)> = vec![(vec![0, 5], Some("é \"q\"\n".into())), (vec![2, 1], None), (vec![3, 3], Some(String::new()))];
        for through in [None, Some(7)] {
            let mut doc = json!({"format": 1});
            if let Some(t) = through {
                doc["through"] = json!(t);
            }
            doc["cells"] = json!(cells.iter().map(|(k, v)| json!([k, v])).collect::<Vec<_>>());
            assert_eq!(encode(through, cells.iter().map(|(k, v)| (k.as_slice(), v.as_deref()))), serde_json::to_vec(&doc).unwrap());
        }
    }

    #[test]
    fn segments_fold_as_before() {
        // The same checkpoints, written the old way and the new: the same cells at every step,
        // the same base bytes, and the same segments left.
        let root = std::env::temp_dir().join(format!("niisa-textseg-{}", std::process::id()));
        let (a, b) = (root.join("old"), root.join("new"));
        for d in [&a, &b] {
            std::fs::create_dir_all(d).unwrap();
        }
        let shape: Shape = (&Vec::new(), 0);
        let mut seed = 12345u64;
        let mut next = |n: u64| {
            seed = seed.wrapping_mul(6364136223846793005).wrapping_add(1442695040888963407);
            (seed >> 33) % n
        };
        for seq in 1..=40u64 {
            let n = if seq % 9 == 1 { 400 } else { 1 + next(30) };
            let changes: Vec<(Vec<u32>, Option<String>)> = (0..n).map(|_| {
                let v = match next(5) { 0 => None, 1 => Some(String::new()), _ => Some(format!("t{}", next(1000))) };
                (vec![next(20) as u32, next(30) as u32], v)
            }).collect();
            let fa = write_segment_with(&a, "C", seq, &changes, shape, true).unwrap();
            let fb = write_segment_with(&b, "C", seq, &changes, shape, false).unwrap();
            assert_eq!(fa, fb, "fold at {seq}");
            assert_eq!(read_cube(&a, "C", seq, shape).unwrap(), read_cube(&b, "C", seq, shape).unwrap(), "cells at {seq}");
            assert_eq!(std::fs::read(a.join("C.text")).ok(), std::fs::read(b.join("C.text")).ok(), "base at {seq}");
            let names = |d: &Path| crate::segments::list(d, "C", "text", 0, u64::MAX).unwrap().into_iter().map(|x| x.0).collect::<Vec<_>>();
            assert_eq!(names(&a), names(&b), "segments at {seq}");
        }
        std::fs::remove_dir_all(&root).ok();
    }

    #[test]
    fn file_round_trip() {
        let dir = std::env::temp_dir().join(format!("niisa-text-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let path = dir.join("C.text");
        let mut cells = BTreeMap::new();
        cells.insert(vec![2, 1], "line one\nline \"two\"".to_string());
        cells.insert(vec![0, 5], "é".to_string());
        write_file(&path, &cells).unwrap();
        let back: BTreeMap<Vec<u32>, String> = read_file(&path).unwrap().into_iter().collect();
        assert_eq!(back, cells);
        write_file(&path, &BTreeMap::new()).unwrap();
        assert!(!path.exists());
        assert!(read_file(&path).unwrap().is_empty());
    }
}
