// SPDX-License-Identifier: AGPL-3.0-only
//! Chunked columnar leaf store.
//!
//! Cells are grouped into chunks keyed by a few dimensions (by default the dimensions that
//! cross-cube rule references match on, such as Currency and Time for FX translation), found by
//! direct index from their element IDs. A change that affects one currency and month scans one
//! chunk, and reads of totals skip chunks whose key elements fall outside the total.
//!
//! Inside a chunk, cells are sorted columns of local keys (the packed key without the chunk's own
//! dimensions) and values: 16 bytes per cell when local keys fit 64 bits, else 20.
//! - Changing an existing cell writes the value column in place.
//! - New cells go to a small hash buffer, which is merged in once it passes a share of the chunk.
//! - Removing a cell marks it with a tombstone, so the columns only move on a merge.
//!
//! A key is in the columns or the buffer, never both.

use std::sync::Arc;
use crate::engine::Map;
use crate::key::{Key, Packer};
use rayon::prelude::*;

const MAX_CHUNKS: usize = 1 << 16;
const MAX_LOCAL_BITS: u32 = 96;
const MIN_BUFFER: usize = 4096;
/// The most cells a chunk's buffer holds before it merges (item 5, Dec 13).
const MAX_BUFFER: usize = 16 << 20;
/// Item 5 (Dec 13): a chunk's columns past this many cells are given room to grow by half again
/// (reserved, not written: no resident memory until used). The allocator grows a block by
/// copying it, so every merge into a 760M-cell chunk held two copies of a 6 GB column for a
/// moment (4.3 GB peaks every fourth 5M-row load in the billion-cell test).
const HEADROOM_MIN: usize = if cfg!(test) { 1 << 12 } else { 64 << 20 };

/// Cells to reserve for `n` in a chunk's columns: `n`, or half again past HEADROOM_MIN.
fn with_headroom(n: usize) -> usize {
    if n >= HEADROOM_MIN { n + n / 2 } else { n }
}
const PAR_CELLS: usize = 4096;
/// Batches smaller than this are applied cell by cell: sorting and visiting every chunk costs
/// more than it saves.
const BATCH_MIN: usize = 1024;

/// NIISA_BULK_APPLY_MIN: changes to one chunk from which they are applied in bulk (tests).
fn bulk_apply_min() -> usize {
    static MIN: std::sync::OnceLock<usize> = std::sync::OnceLock::new();
    *MIN.get_or_init(|| std::env::var("NIISA_BULK_APPLY_MIN").ok().and_then(|v| v.parse().ok()).unwrap_or(65_536))
}

/// NIISA_SERIAL_APPLY=1: every change goes through the waiting map, as before Dec 26.
fn serial_apply() -> bool {
    static ON: std::sync::OnceLock<bool> = std::sync::OnceLock::new();
    *ON.get_or_init(|| std::env::var("NIISA_SERIAL_APPLY").is_ok_and(|v| v == "1"))
}
/// Marks a removed cell in the value column. Stored values never take this value.
const TOMBSTONE: i64 = i64::MIN;
/// Chunks with fewer column cells than this have no prefix index.
const INDEX_MIN: usize = 64;
/// Target column cells per prefix-index bucket.
const BUCKET_CELLS: usize = 8;
/// Most key-prefix ranges a weighted scan searches in one chunk.
const MAX_RANGES: usize = 1024;
/// A weighted scan searches ranges only when each range would average at least this many cells.
const RANGE_MIN_CELLS: usize = 16;
/// Scan pieces are split to at most this many cells, so one chunk can use several threads.
const SCAN_PIECE: usize = 32 * 1024;

/// One run of non-chunk key bits, and where it sits in the local key.
#[derive(Clone, PartialEq)]
struct Segment {
    shift: u32,
    mask: u128,
    local_shift: u32,
}

/// Weights of one dimension for a weighted scan.
pub struct DimWeights<'a> {
    /// Weight per element id (0 = excluded).
    pub table: &'a [i32],
    /// Every leaf weighs 1, so the dimension needs no work per cell.
    pub all_ones: bool,
    /// Leaves with a non-zero weight, ascending.
    pub nonzero: &'a [u32],
    /// Leaves in the dimension.
    pub leaves: usize,
}

/// A planned restricted scan (see `LeafStore::plan`).
#[derive(Default)]
struct Plan<'a> {
    pieces: Vec<(usize, usize, usize, i128, bool)>,
    buffered: Vec<(usize, i128)>,
    all: Vec<(u32, u128, &'a [i32])>,
    rest: Vec<(u32, u128, &'a [i32])>,
}

/// A change that altered the store: key, old value, new value.
pub type Applied<K> = (K, Option<i64>, Option<i64>);

#[derive(Clone)]
struct Chunk<K> {
    lo: Vec<u64>,
    hi: Vec<u32>, // empty unless local keys need more than 64 bits
    values: Vec<i64>,
    buffer: Map<K>,
    tombstones: usize,
    /// Prefix index over the columns: column cells whose local key, shifted right by
    /// `index_shift`, equals p sit at positions `index[p]..index[p + 1]`. Empty for small chunks.
    index: Vec<u32>,
    index_shift: u32,
}

impl<K: Key> Chunk<K> {
    fn new() -> Chunk<K> {
        Chunk { lo: Vec::new(), hi: Vec::new(), values: Vec::new(), buffer: Map::default(), tombstones: 0, index: Vec::new(), index_shift: 0 }
    }

    /// Rebuild the prefix index after the columns changed.
    fn build_index(&mut self) {
        let n = self.lo.len();
        self.index = Vec::new();
        if n < INDEX_MIN {
            return;
        }
        let bits = (n / BUCKET_CELLS).ilog2();
        let max = self.local_at(n - 1);
        let top = 128 - max.leading_zeros();
        self.index_shift = top.saturating_sub(bits);
        let buckets = (max >> self.index_shift) as usize + 1;
        let mut index = Vec::with_capacity(buckets + 1);
        let mut i = 0;
        for p in 0..buckets {
            while i < n && ((self.local_at(i) >> self.index_shift) as usize) < p {
                i += 1;
            }
            index.push(i as u32);
        }
        index.push(n as u32);
        self.index = index;
    }

    /// Column positions that can hold a local key, from the prefix index.
    #[inline]
    fn bounds(&self, local: u128) -> (usize, usize) {
        let n = self.lo.len();
        if self.index.is_empty() {
            return (0, n);
        }
        let p = local >> self.index_shift;
        let buckets = self.index.len() - 1;
        if p >= buckets as u128 {
            return (n, n);
        }
        (self.index[p as usize] as usize, self.index[p as usize + 1] as usize)
    }

    #[inline]
    fn local_at(&self, i: usize) -> u128 {
        let hi = if self.hi.is_empty() { 0 } else { self.hi[i] as u128 };
        (hi << 64) | self.lo[i] as u128
    }

    /// Position of a local key in the sorted columns.
    #[inline]
    fn find(&self, local: u128) -> Option<usize> {
        self.search(local, 0).ok()
    }

    /// Binary search of the columns from position `from` on: `Ok` where the key is, else
    /// `Err` where it would go.
    #[inline]
    fn search(&self, local: u128, from: usize) -> Result<usize, usize> {
        let (a, b) = self.bounds(local);
        // Keys at or after `from` are not smaller than earlier ones, so the key's place is never
        // before `from`, and never after the end of its bucket.
        let (from, to) = (a.max(from).min(b), b);
        if self.hi.is_empty() {
            if local > u64::MAX as u128 {
                return Err(to);
            }
            return self.lo[from..to].binary_search(&(local as u64)).map(|i| i + from).map_err(|i| i + from);
        }
        let (mut low, mut high) = (from, to);
        while low < high {
            let mid = low + (high - low) / 2;
            if self.local_at(mid) < local {
                low = mid + 1;
            } else {
                high = mid;
            }
        }
        if low < to && self.local_at(low) == local {
            Ok(low)
        } else {
            Err(low)
        }
    }

    /// Apply changes sorted by local key, each key at most once. Returns the changes that
    /// altered the chunk as (key, old, new), and the change in cell count.
    fn apply_sorted(&mut self, changes: &[(K, Option<i64>)], to_local: impl Fn(K) -> u128) -> (Vec<Applied<K>>, isize) {
        let mut out = Vec::new();
        let mut grown = 0isize;
        let mut from = 0;
        for &(k, new) in changes {
            let old = match self.search(to_local(k), from) {
                Ok(i) => {
                    from = i;
                    let old = Some(self.values[i]).filter(|&v| v != TOMBSTONE);
                    if old == new {
                        continue;
                    }
                    match new {
                        Some(v) => {
                            assert_ne!(v, TOMBSTONE, "value outside the stored range");
                            self.values[i] = v;
                            if old.is_none() {
                                self.tombstones -= 1;
                            }
                        }
                        None => {
                            self.values[i] = TOMBSTONE;
                            self.tombstones += 1;
                        }
                    }
                    old
                }
                Err(i) => {
                    from = i;
                    let old = self.buffer.get(&k).copied();
                    if old == new {
                        continue;
                    }
                    match new {
                        Some(v) => {
                            assert_ne!(v, TOMBSTONE, "value outside the stored range");
                            self.buffer.insert(k, v);
                        }
                        None => {
                            self.buffer.remove(&k);
                        }
                    }
                    old
                }
            };
            grown += new.is_some() as isize - old.is_some() as isize;
            out.push((k, old, new));
        }
        (out, grown)
    }

    /// `apply_sorted` for a big batch into a chunk with no cells waiting (Dec 26, 0.2 item 2: 10M
    /// new cells went one by one into the waiting map, then were sorted out of it again, on one
    /// core when the cube is one chunk). Each change's place in the columns is found on every
    /// core; cells already there change in place; new cells, already in key order, merge into the
    /// columns as `merge` would take them from the waiting map, or wait there when they are
    /// fewer than a merge takes. The same cells, the same changes reported, in the same order.
    fn apply_sorted_bulk(&mut self, changes: &[(K, Option<i64>)], to_local: impl Fn(K) -> u128 + Sync, wide: bool) -> (Vec<Applied<K>>, isize) {
        debug_assert!(self.buffer.is_empty());
        let found: Vec<Result<usize, usize>> = changes.par_iter().map(|&(k, _)| self.search(to_local(k), 0)).collect();
        let mut out = Vec::with_capacity(changes.len());
        let mut added: Vec<(K, u128, i64)> = Vec::new();
        let mut grown = 0isize;
        for (&(k, new), f) in changes.iter().zip(found) {
            let old = match f {
                Ok(i) => {
                    let old = Some(self.values[i]).filter(|&v| v != TOMBSTONE);
                    if old == new {
                        continue;
                    }
                    match new {
                        Some(v) => {
                            assert_ne!(v, TOMBSTONE, "value outside the stored range");
                            self.values[i] = v;
                            if old.is_none() {
                                self.tombstones -= 1;
                            }
                        }
                        None => {
                            self.values[i] = TOMBSTONE;
                            self.tombstones += 1;
                        }
                    }
                    old
                }
                Err(_) => {
                    let Some(v) = new else { continue }; // not stored, and stays so
                    assert_ne!(v, TOMBSTONE, "value outside the stored range");
                    added.push((k, to_local(k), v));
                    None
                }
            };
            grown += new.is_some() as isize - old.is_some() as isize;
            out.push((k, old, new));
        }
        let limit = MIN_BUFFER.max((self.values.len() / 4).min(MAX_BUFFER));
        if added.len() >= limit {
            self.merge_added(added.into_iter().map(|(_, l, v)| (l, v)).collect(), wide);
        } else {
            for (k, _, v) in added {
                self.buffer.insert(k, v);
            }
        }
        (out, grown)
    }

    /// Whether `merge` has work: cells waiting or removed, or spare room past the headroom.
    fn compact_due(&self) -> bool {
        let keep = with_headroom(self.values.len());
        !self.buffer.is_empty() || self.tombstones > 0 || self.values.capacity() > keep || self.lo.capacity() > keep
            || self.hi.capacity() > if self.hi.is_empty() { 0 } else { keep }
    }

    fn needs_merge(&self) -> bool {
        // Item 5 (Dec 13): at most MAX_BUFFER cells waiting, whatever the chunk's size.
        let limit = MIN_BUFFER.max((self.values.len() / 4).min(MAX_BUFFER));
        self.buffer.len() >= limit || self.tombstones >= limit
    }

    /// Merge the buffer into the columns and drop tombstones.
    fn merge(&mut self, to_local: impl Fn(K) -> u128, wide: bool) {
        if self.buffer.is_empty() && self.tombstones == 0 {
            // Item 5 (Dec 13): spare room past the headroom only (`with_headroom`; all of it for
            // a small chunk). Shrunk to fit, a big chunk lost the room a start had reserved, and
            // its next merge grew it by copying a column (7 GB at 905M cells: 16.4 -> 23.2 GB).
            let keep = with_headroom(self.values.len());
            if self.values.capacity() > keep {
                self.lo.shrink_to(keep);
                self.values.shrink_to(keep);
            }
            if self.hi.capacity() > keep || (self.hi.is_empty() && self.hi.capacity() > 0) {
                self.hi.shrink_to(if self.hi.is_empty() { 0 } else { keep });
            }
            self.build_index();
            return;
        }
        // Item 5 (Dec 13): merged in place. Built anew, the columns, the old columns, the
        // buffer and its sorted copy were all held at once (two and a half times a chunk: a
        // billion-cell cube is one chunk when no other cube's rules read it). Now the buffer
        // goes first, the columns drop their tombstones where they are, grow by the new cells
        // only, and take them from the back. NIISA_MERGE_COPY=1: built anew, as before.
        if std::env::var("NIISA_MERGE_COPY").is_ok_and(|v| v == "1") {
            return self.merge_copy(to_local, wide);
        }
        let mut added: Vec<(u128, i64)> = self.buffer.iter().map(|(k, v)| (to_local(*k), *v)).collect();
        self.buffer = Map::default();
        added.sort_unstable_by_key(|e| e.0);
        self.merge_added(added, wide);
    }

    /// `merge`'s work once the waiting cells are sorted by local key (none of them in the
    /// columns): the tombstones dropped where they are, then the cells taken in from the back.
    fn merge_added(&mut self, added: Vec<(u128, i64)>, wide: bool) {
        if self.tombstones > 0 {
            let mut w = 0;
            for i in 0..self.values.len() {
                if self.values[i] != TOMBSTONE {
                    self.lo[w] = self.lo[i];
                    if wide {
                        self.hi[w] = self.hi[i];
                    }
                    self.values[w] = self.values[i];
                    w += 1;
                }
            }
            self.lo.truncate(w);
            if wide {
                self.hi.truncate(w);
            }
            self.values.truncate(w);
            self.tombstones = 0;
        }
        let (old, m) = (self.values.len(), added.len());
        if old + m > self.values.capacity() {
            // Growing copies the columns once; past HEADROOM_MIN they get room for the next merges.
            let more = with_headroom(old + m) - old;
            self.lo.reserve_exact(more);
            if wide {
                self.hi.reserve_exact(more);
            }
            self.values.reserve_exact(more);
        }
        self.lo.resize(old + m, 0);
        if wide {
            self.hi.resize(old + m, 0);
        }
        self.values.resize(old + m, 0);
        // From the back: a buffered key is never in the columns (insert updates those in place).
        let (mut i, mut j, mut w) = (old, m, old + m);
        while j > 0 {
            w -= 1;
            if i > 0 && self.local_at(i - 1) > added[j - 1].0 {
                i -= 1;
                self.lo[w] = self.lo[i];
                if wide {
                    self.hi[w] = self.hi[i];
                }
                self.values[w] = self.values[i];
            } else {
                j -= 1;
                let (l, v) = added[j];
                self.lo[w] = l as u64;
                if wide {
                    self.hi[w] = (l >> 64) as u32;
                }
                self.values[w] = v;
            }
        }
        self.build_index();
    }

    /// The merge as it was before Dec 13: the columns built anew (NIISA_MERGE_COPY=1).
    fn merge_copy(&mut self, to_local: impl Fn(K) -> u128, wide: bool) {
        let mut added: Vec<(u128, i64)> = self.buffer.iter().map(|(k, v)| (to_local(*k), *v)).collect();
        added.sort_unstable_by_key(|e| e.0);
        let n = self.values.len() - self.tombstones + added.len();
        let mut lo = Vec::with_capacity(n);
        let mut hi = Vec::with_capacity(if wide { n } else { 0 });
        let mut values = Vec::with_capacity(n);
        let mut put = |local: u128, v: i64| {
            lo.push(local as u64);
            if wide {
                hi.push((local >> 64) as u32);
            }
            values.push(v);
        };
        let mut next = added.iter().copied().peekable();
        for i in 0..self.values.len() {
            let local = self.local_at(i);
            while let Some((l, v)) = next.next_if(|e| e.0 < local) {
                put(l, v);
            }
            if self.values[i] != TOMBSTONE {
                put(local, self.values[i]);
            }
        }
        for (l, v) in next {
            put(l, v);
        }
        self.lo = lo;
        self.hi = hi;
        self.values = values;
        self.buffer = Map::default();
        self.tombstones = 0;
        self.build_index();
    }

    fn allocation_size(&self) -> usize {
        self.lo.capacity() * 8
            + self.hi.capacity() * 4
            + self.values.capacity() * 8
            + self.index.capacity() * 4
            + self.buffer.allocation_size()
    }

    /// Weighted sum of column cells `a..b`: value × `base` × the weight of each active dimension.
    fn sum_range(&self, a: usize, b: usize, base: i128, active: &[(u32, u128, &[i32])]) -> i128 {
        let mut total = 0i128;
        if active.is_empty() {
            let s: i128 = self.values[a..b].iter().filter(|&&v| v != TOMBSTONE).map(|&v| v as i128).sum();
            return s * base;
        }
        if self.hi.is_empty() {
            let narrow: Vec<(u32, u64, &[i32])> = active.iter().map(|&(s, m, t)| (s, m as u64, t)).collect();
            'cells: for i in a..b {
                let v = self.values[i];
                if v == TOMBSTONE {
                    continue;
                }
                let l = self.lo[i];
                let mut w = v as i128;
                for &(s, m, t) in &narrow {
                    let x = t[((l >> s) & m) as usize];
                    if x == 0 {
                        continue 'cells;
                    }
                    w *= x as i128;
                }
                total += w;
            }
        } else {
            'wide: for i in a..b {
                let v = self.values[i];
                if v == TOMBSTONE {
                    continue;
                }
                let l = self.local_at(i);
                let mut w = v as i128;
                for &(s, m, t) in active {
                    let x = t[((l >> s) & m) as usize];
                    if x == 0 {
                        continue 'wide;
                    }
                    w *= x as i128;
                }
                total += w;
            }
        }
        total * base
    }
}

#[derive(Clone)]
pub struct LeafStore<K> {
    pub chunk_pos: Vec<usize>,
    shifts: Vec<u32>,
    masks: Vec<u128>,
    strides: Vec<usize>,
    segments: Vec<Segment>,
    /// Non-chunk dimensions in local-key order: (dimension position, local shift, mask).
    locals: Vec<(usize, u32, u128)>,
    wide: bool,
    /// Shared between copies of the store (Dec 13): a clone shares every chunk, and a chunk is
    /// copied only when one copy changes it (`Arc::make_mut`), so a sandbox's engine derived for
    /// a structure change holds no second copy of a cube that keeps its cells (+5.5 GB a copy at
    /// a billion cells, and a second one ran the 23 GB server out of memory).
    chunks: Vec<Arc<Chunk<K>>>,
    elems: Vec<Vec<u32>>, // chunk index -> element id per chunk position
    base: Vec<u128>,      // chunk index -> the chunk dimensions' bits of every key in it
    len: usize,
}

impl<K: Key> LeafStore<K> {
    /// `sizes` are the element counts of every dimension of the cube.
    pub fn new(packer: &Packer, sizes: &[usize], mut chunk_pos: Vec<usize>) -> Result<LeafStore<K>, String> {
        let total: usize = chunk_pos.iter().map(|&p| sizes[p]).product();
        if total > MAX_CHUNKS {
            chunk_pos.clear();
        }
        let mut strides = Vec::new();
        let mut count = 1usize;
        for &p in chunk_pos.iter().rev() {
            strides.push(count);
            count *= sizes[p];
        }
        strides.reverse();
        let elems: Vec<Vec<u32>> = (0..count)
            .map(|i| chunk_pos.iter().zip(&strides).map(|(&p, &s)| ((i / s) % sizes[p]) as u32).collect())
            .collect();
        let base = elems
            .iter()
            .map(|e: &Vec<u32>| chunk_pos.iter().zip(e).fold(0u128, |acc, (&p, &x)| acc | (x as u128) << packer.shifts[p]))
            .collect();

        let mut segments: Vec<Segment> = Vec::new();
        let mut locals = Vec::new();
        let mut local_bits = 0u32;
        for p in (0..sizes.len()).filter(|p| !chunk_pos.contains(p)) {
            let bits = packer.masks[p].count_ones();
            locals.push((p, local_bits, packer.masks[p]));
            match segments.last_mut() {
                Some(s) if s.shift + s.mask.count_ones() == packer.shifts[p] => {
                    s.mask = (s.mask << bits) | packer.masks[p];
                }
                _ => segments.push(Segment { shift: packer.shifts[p], mask: packer.masks[p], local_shift: local_bits }),
            }
            local_bits += bits;
        }
        if local_bits > MAX_LOCAL_BITS {
            return Err(format!("local keys need {local_bits} bits, and the store supports {MAX_LOCAL_BITS}"));
        }
        Ok(LeafStore {
            shifts: chunk_pos.iter().map(|&p| packer.shifts[p]).collect(),
            masks: chunk_pos.iter().map(|&p| packer.masks[p]).collect(),
            strides,
            segments,
            locals,
            wide: local_bits > 64,
            chunks: (0..count).map(|_| Arc::new(Chunk::new())).collect(),
            elems,
            base,
            chunk_pos,
            len: 0,
        })
    }

    /// Dec 11: whether `other` lays keys out as this store does (the same chunks, local keys and
    /// widths): a copy of this one then holds the same cells as `other` would after a fill.
    pub fn same_layout(&self, other: &LeafStore<K>) -> bool {
        self.chunk_pos == other.chunk_pos && self.shifts == other.shifts && self.masks == other.masks && self.strides == other.strides
            && self.segments == other.segments && self.locals == other.locals && self.wide == other.wide
            && self.chunks.len() == other.chunks.len() && self.elems == other.elems
    }

    /// Chunk index of a key (also of any key masked to include the chunk dimensions).
    #[inline]
    pub fn chunk_id(&self, k: K) -> usize {
        let raw = k.to_u128();
        let mut id = 0;
        for i in 0..self.strides.len() {
            id += ((raw >> self.shifts[i]) & self.masks[i]) as usize * self.strides[i];
        }
        id
    }

    #[inline]
    fn to_local(&self, k: K) -> u128 {
        to_local(&self.segments, k)
    }

    #[inline]
    fn key_at(&self, id: usize, i: usize) -> K {
        let local = self.chunks[id].local_at(i);
        let mut raw = self.base[id];
        for s in &self.segments {
            raw |= ((local >> s.local_shift) & s.mask) << s.shift;
        }
        K::from_u128(raw)
    }

    #[inline]
    pub fn get(&self, k: &K) -> Option<i64> {
        let c = &self.chunks[self.chunk_id(*k)];
        match c.find(self.to_local(*k)) {
            Some(i) => Some(c.values[i]).filter(|&v| v != TOMBSTONE),
            None => c.buffer.get(k).copied(),
        }
    }

    #[inline]
    pub fn contains_key(&self, k: &K) -> bool {
        self.get(k).is_some()
    }

    pub fn insert(&mut self, k: K, v: i64) -> Option<i64> {
        assert_ne!(v, TOMBSTONE, "value outside the stored range");
        let id = self.chunk_id(k);
        let local = self.to_local(k);
        let c = Arc::make_mut(&mut self.chunks[id]);
        let old = match c.find(local) {
            Some(i) => {
                let old = std::mem::replace(&mut c.values[i], v);
                if old == TOMBSTONE {
                    c.tombstones -= 1;
                    None
                } else {
                    Some(old)
                }
            }
            None => c.buffer.insert(k, v),
        };
        if old.is_none() {
            self.len += 1;
        }
        self.merge_if_needed(id);
        old
    }

    pub fn remove(&mut self, k: &K) -> Option<i64> {
        let id = self.chunk_id(*k);
        let local = self.to_local(*k);
        let c = Arc::make_mut(&mut self.chunks[id]);
        let old = match c.find(local) {
            Some(i) if c.values[i] == TOMBSTONE => None,
            Some(i) => {
                c.tombstones += 1;
                Some(std::mem::replace(&mut c.values[i], TOMBSTONE))
            }
            None => c.buffer.remove(k),
        };
        if old.is_some() {
            self.len -= 1;
        }
        self.merge_if_needed(id);
        old
    }

    /// Set or remove (`None`) many cells at once, each key at most once, in parallel by chunk.
    /// Each chunk walks its changes in key order, so every search starts where the last ended.
    /// Returns the changes that altered the store, as (key, old, new), in no particular order.
    pub fn apply_batch(&mut self, mut changes: Vec<(K, Option<i64>)>) -> Vec<Applied<K>> {
        if changes.len() < BATCH_MIN {
            return changes
                .into_iter()
                .filter_map(|(k, new)| {
                    let old = self.get(&k);
                    if old == new {
                        return None;
                    }
                    match new {
                        Some(v) => self.insert(k, v),
                        None => self.remove(&k),
                    };
                    Some((k, old, new))
                })
                .collect();
        }
        // Inside a chunk the chunk dimensions' bits are all equal, so key order is local key order.
        changes.par_sort_unstable_by_key(|c| (self.chunk_id(c.0), c.0));
        let mut groups: Vec<&[(K, Option<i64>)]> = Vec::with_capacity(self.chunks.len());
        let mut rest = changes.as_slice();
        for id in 0..self.chunks.len() {
            let n = rest.partition_point(|c| self.chunk_id(c.0) == id);
            let (group, tail) = rest.split_at(n);
            groups.push(group);
            rest = tail;
        }
        let (segments, wide) = (&self.segments, self.wide);
        let results: Vec<(Vec<Applied<K>>, isize)> = self
            .chunks
            .par_iter_mut()
            .zip(groups.into_par_iter())
            .filter(|(_, g)| !g.is_empty())
            .map(|(c, g)| {
                let c = Arc::make_mut(c);
                let r = if g.len() >= bulk_apply_min() && c.buffer.is_empty() && !serial_apply() {
                    c.apply_sorted_bulk(g, |k| to_local(segments, k), wide)
                } else {
                    c.apply_sorted(g, |k| to_local(segments, k))
                };
                if c.needs_merge() {
                    c.merge(|k| to_local(segments, k), wide);
                }
                r
            })
            .collect();
        let mut out = Vec::with_capacity(results.iter().map(|r| r.0.len()).sum());
        for (applied, grown) in results {
            self.len = (self.len as isize + grown) as usize;
            out.extend(applied);
        }
        out
    }

    /// An empty store filled with `cells` (each key once), every chunk's columns written from
    /// the cells sorted once (Dec 6: apply_batch put each of them in its chunk's buffer and
    /// listed it as a change: 72 s and about 10 GB above the cells for 87M of them, when a
    /// sandbox's engine was derived at full size). A store holding cells takes them as changes.
    pub fn fill(&mut self, mut cells: Vec<(K, i64)>) {
        if !self.is_empty() || self.chunks.iter().any(|c| !c.buffer.is_empty() || !c.values.is_empty()) {
            self.apply_batch(cells.into_iter().map(|(k, v)| (k, Some(v))).collect());
            return;
        }
        // Inside a chunk the chunk dimensions' bits are all equal, so key order is local key order.
        cells.par_sort_unstable_by_key(|c| (self.chunk_id(c.0), c.0));
        cells.dedup_by_key(|c| c.0);
        let mut groups: Vec<&[(K, i64)]> = Vec::with_capacity(self.chunks.len());
        let mut rest = cells.as_slice();
        for id in 0..self.chunks.len() {
            let n = rest.partition_point(|c| self.chunk_id(c.0) == id);
            let (group, tail) = rest.split_at(n);
            groups.push(group);
            rest = tail;
        }
        let (segments, wide) = (&self.segments, self.wide);
        self.chunks.par_iter_mut().zip(groups.into_par_iter()).for_each(|(c, g)| {
            let c = Arc::make_mut(c);
            c.lo = g.iter().map(|&(k, _)| to_local(segments, k) as u64).collect();
            c.hi = if wide { g.iter().map(|&(k, _)| (to_local(segments, k) >> 64) as u32).collect() } else { Vec::new() };
            c.values = g.iter().map(|&(_, v)| {
                assert_ne!(v, TOMBSTONE, "value outside the stored range");
                v
            }).collect();
            c.tombstones = 0;
            c.build_index();
        });
        self.len = cells.len();
    }

    /// Item 5 (Dec 13): an empty store filled from cells in key order (a start reading a base),
    /// each chunk's columns sized once from `counts` (cells per chunk) and appended to: no
    /// buffer, no merge. Inserting a billion-cell base one cell at a time peaked at two and a half
    /// times the store (the buffer up to a quarter of the columns, then old columns, buffer,
    /// sorted copy and new columns at once). Then `push_sorted` each cell, then `finish_sorted`.
    pub fn reserve_sorted(&mut self, counts: &[usize]) {
        let wide = self.wide;
        for (c, &n) in self.chunks.iter_mut().zip(counts) {
            let c = Arc::make_mut(c);
            let n = with_headroom(n);
            c.lo.reserve_exact(n);
            c.values.reserve_exact(n);
            if wide {
                c.hi.reserve_exact(n);
            }
        }
    }

    /// Append a cell after the last one in its chunk: false (nothing changed) when it is not
    /// after it (a file not in key order, or a duplicate); `insert` then takes the rest.
    pub fn push_sorted(&mut self, k: K, v: i64) -> bool {
        assert_ne!(v, TOMBSTONE, "value outside the stored range");
        let id = self.chunk_id(k);
        let local = self.to_local(k);
        let c = Arc::make_mut(&mut self.chunks[id]);
        if !c.buffer.is_empty() || c.lo.last().is_some_and(|_| c.local_at(c.lo.len() - 1) >= local) {
            return false;
        }
        c.lo.push(local as u64);
        if self.wide {
            c.hi.push((local >> 64) as u32);
        }
        c.values.push(v);
        self.len += 1;
        true
    }

    /// The chunks' indexes, after the last `push_sorted`.
    pub fn finish_sorted(&mut self) {
        self.chunks.par_iter_mut().for_each(|c| Arc::make_mut(c).build_index());
    }

    fn merge_if_needed(&mut self, id: usize) {
        if self.chunks[id].needs_merge() {
            let segments = &self.segments;
            Arc::make_mut(&mut self.chunks[id]).merge(|k| to_local(segments, k), self.wide);
        }
    }

    /// Merge every chunk's buffer and release spare capacity, for example after a bulk build.
    pub fn compact(&mut self) {
        let (segments, wide) = (&self.segments, self.wide);
        // A chunk with nothing to merge or give back is left as it is, so one a copy shares
        // stays shared.
        self.chunks.par_iter_mut().filter(|c| c.compact_due()).for_each(|c| Arc::make_mut(c).merge(|k| to_local(segments, k), wide));
    }

    pub fn len(&self) -> usize {
        self.len
    }

    pub fn is_empty(&self) -> bool {
        self.len == 0
    }

    /// Chunks the store is divided into, empty or not; chunk ids run from 0 to this.
    pub fn chunk_slots(&self) -> usize {
        self.chunks.len()
    }

    /// Cells in one chunk.
    pub fn chunk_len(&self, id: usize) -> usize {
        let c = &self.chunks[id];
        c.values.len() - c.tombstones + c.buffer.len()
    }

    pub fn chunk_count(&self) -> usize {
        self.chunks.iter().filter(|c| c.values.len() > c.tombstones || !c.buffer.is_empty()).count()
    }

    pub fn iter(&self) -> impl Iterator<Item = (K, i64)> + '_ {
        self.chunks.iter().enumerate().flat_map(move |(id, c)| {
            let columns = (0..c.values.len()).filter(move |&i| c.values[i] != TOMBSTONE).map(move |i| (self.key_at(id, i), c.values[i]));
            columns.chain(c.buffer.iter().map(|(k, v)| (*k, *v)))
        })
    }

    pub fn par_iter(&self) -> impl ParallelIterator<Item = (K, i64)> + '_ {
        self.par_iter_chunks(|_, _| true)
    }

    /// Cells of the chunks that pass `keep(chunk id, chunk elements)`, in parallel.
    pub fn par_iter_chunks<'a, F>(&'a self, keep: F) -> impl ParallelIterator<Item = (K, i64)> + 'a
    where
        F: Fn(usize, &[u32]) -> bool + Sync + Send + 'a,
    {
        self.chunks.par_iter().enumerate().filter(move |(id, _)| keep(*id, &self.elems[*id])).flat_map(move |(id, c)| {
            let columns = (0..c.values.len())
                .into_par_iter()
                .with_min_len(PAR_CELLS)
                .filter(move |&i| c.values[i] != TOMBSTONE)
                .map(move |i| (self.key_at(id, i), c.values[i]));
            columns.chain(c.buffer.par_iter().map(|(k, v)| (*k, *v)))
        })
    }

    /// Leading local dimensions (from the most significant) that a weighted scan turns into key
    /// ranges, and the number of ranges per chunk: each restricts to under half its leaves.
    fn range_dims(&self, w: &[DimWeights]) -> (usize, usize) {
        let (mut k, mut ranges) = (0, 1usize);
        for &(p, _, _) in self.locals.iter().rev() {
            let n = w[p].nonzero.len();
            if w[p].leaves == 1 && n == 1 {
                // One leaf: every key holds it, so it splits nothing; the dimensions below it
                // still give ranges (Dec 6: a dimension added to a cube takes the top bits, and
                // stopping there made every total scan whole chunks, 50-80x slower).
                k += 1;
                continue;
            }
            if w[p].all_ones || n * 2 > w[p].leaves || ranges * n.max(1) > MAX_RANGES {
                break;
            }
            k += 1;
            ranges *= n.max(1);
        }
        (k, ranges)
    }

    /// Weight of a chunk's own dimensions.
    fn chunk_weight(&self, id: usize, w: &[DimWeights]) -> i128 {
        self.chunk_pos.iter().zip(&self.elems[id]).map(|(&p, &e)| w[p].table[e as usize] as i128).product()
    }

    /// Cells a weighted scan is expected to visit, assuming cells spread evenly over the leaves
    /// of the dimensions it turns into key ranges.
    pub fn scan_estimate(&self, w: &[DimWeights]) -> usize {
        let (k, ranges) = self.range_dims(w);
        let share: f64 = self.locals.iter().rev().take(k).map(|&(p, _, _)| w[p].nonzero.len() as f64 / w[p].leaves.max(1) as f64).product();
        let mut cells = 0.0;
        for (id, c) in self.chunks.iter().enumerate() {
            if self.chunk_weight(id, w) == 0 {
                continue;
            }
            let n = c.values.len();
            cells += if k > 0 && n >= ranges * RANGE_MIN_CELLS { n as f64 * share } else { n as f64 };
            cells += c.buffer.len() as f64;
        }
        cells as usize
    }

    /// Sum over all cells of value × the weight of each of its elements, `w[p].table[e]`,
    /// computed from local keys without rebuilding full keys. Chunks whose own elements weigh 0
    /// are skipped, and the most significant local dimensions that exclude most leaves become
    /// key ranges found through the prefix index. Returns the sum and the cells visited.
    /// The work a scan restricted by `w` does: column pieces (chunk, from, to, base weight,
    /// ranged) and chunks with buffered cells, skipping chunks whose own elements weigh 0 and
    /// turning the most significant local dimensions that exclude most leaves into key ranges.
    /// `all` and `rest` are the per-cell checks for unranged and ranged pieces.
    fn plan<'a>(&self, w: &'a [DimWeights]) -> Plan<'a> {
        let (k, ranges) = self.range_dims(w);
        let prefix: Vec<(usize, u32)> = self.locals.iter().rev().take(k).map(|&(p, s, _)| (p, s)).collect();
        let low_shift = prefix.last().map_or(0, |x| x.1);
        let all: Vec<(u32, u128, &[i32])> = self.locals.iter().filter(|&&(p, _, _)| !w[p].all_ones).map(|&(p, s, m)| (s, m, w[p].table)).collect();
        let rest: Vec<(u32, u128, &[i32])> =
            self.locals[..self.locals.len() - k].iter().filter(|&&(p, _, _)| !w[p].all_ones).map(|&(p, s, m)| (s, m, w[p].table)).collect();
        // Work pieces: (chunk, from, to, base weight, ranged).
        let mut pieces: Vec<(usize, usize, usize, i128, bool)> = Vec::new();
        let mut buffered = Vec::new();
        for (id, c) in self.chunks.iter().enumerate() {
            let cw = self.chunk_weight(id, w);
            if cw == 0 {
                continue;
            }
            if !c.buffer.is_empty() {
                buffered.push((id, cw));
            }
            let n = c.values.len();
            let mut push = |a: usize, b: usize, base: i128, ranged: bool| {
                let mut x = a;
                while x < b {
                    let y = (x + SCAN_PIECE).min(b);
                    pieces.push((id, x, y, base, ranged));
                    x = y;
                }
            };
            if k == 0 || n < ranges * RANGE_MIN_CELLS {
                push(0, n, cw, false);
                continue;
            }
            // Every combination of allowed elements of the prefix dimensions, in key order.
            let mut idx = vec![0usize; k];
            let mut from = 0;
            'combos: loop {
                let mut low = 0u128;
                let mut base = cw;
                for (j, &(p, s)) in prefix.iter().enumerate() {
                    let e = w[p].nonzero[idx[j]];
                    low |= (e as u128) << s;
                    base *= w[p].table[e as usize] as i128;
                }
                let a = c.search(low, from).unwrap_or_else(|i| i);
                let b = c.search(low + (1u128 << low_shift), a).unwrap_or_else(|i| i);
                from = b;
                if b > a {
                    push(a, b, base, true);
                }
                let mut j = k;
                loop {
                    if j == 0 {
                        break 'combos;
                    }
                    j -= 1;
                    idx[j] += 1;
                    if idx[j] < w[prefix[j].0].nonzero.len() {
                        break;
                    }
                    idx[j] = 0;
                }
            }
        }
        Plan { pieces, buffered, all, rest }
    }

    /// Cells whose every element has a non-zero weight in `w`, found with the same chunk
    /// skipping and key ranges as `weighted_sum`, in parallel and in no particular order.
    pub fn matching<'a>(&'a self, w: &'a [DimWeights]) -> impl ParallelIterator<Item = (K, i64)> + 'a {
        let empty = w.iter().any(|d| d.nonzero.is_empty());
        let Plan { pieces, buffered, all, rest } = if empty { Plan::default() } else { self.plan(w) };
        let (all, rest) = (std::sync::Arc::new(all), std::sync::Arc::new(rest));
        let all2 = all.clone();
        let columns = pieces.into_par_iter().flat_map_iter(move |(id, a, b, _, ranged)| {
            let c = &self.chunks[id];
            let checks = if ranged { rest.clone() } else { all.clone() };
            (a..b).filter_map(move |i| {
                let v = c.values[i];
                if v == TOMBSTONE {
                    return None;
                }
                let l = c.local_at(i);
                checks.iter().all(|&(s, m, t)| t[((l >> s) & m) as usize] != 0).then(|| (self.key_at(id, i), v))
            })
        });
        let segments = &self.segments;
        let buffers = buffered.into_par_iter().flat_map_iter(move |(id, _)| {
            let checks = all2.clone();
            self.chunks[id].buffer.iter().filter_map(move |(key, &v)| {
                let l = to_local(segments, *key);
                checks.iter().all(|&(s, m, t)| t[((l >> s) & m) as usize] != 0).then_some((*key, v))
            })
        });
        columns.chain(buffers)
    }

    pub fn weighted_sum(&self, w: &[DimWeights]) -> (i128, usize) {
        if w.iter().any(|d| d.nonzero.is_empty()) {
            return (0, 0);
        }
        let Plan { pieces, buffered, all, rest } = self.plan(w);
        let visited = pieces.iter().map(|p| p.2 - p.1).sum::<usize>() + buffered.iter().map(|&(id, _)| self.chunks[id].buffer.len()).sum::<usize>();
        let columns: i128 = pieces
            .par_iter()
            .map(|&(id, a, b, base, ranged)| self.chunks[id].sum_range(a, b, base, if ranged { &rest } else { &all }))
            .sum();
        let segments = &self.segments;
        let buffers: i128 = buffered
            .iter()
            .map(|&(id, cw)| {
                let mut t = 0i128;
                'cells: for (key, &v) in self.chunks[id].buffer.iter() {
                    let l = to_local(segments, *key);
                    let mut x = v as i128 * cw;
                    for &(s, m, tab) in &all {
                        let y = tab[((l >> s) & m) as usize];
                        if y == 0 {
                            continue 'cells;
                        }
                        x *= y as i128;
                    }
                    t += x;
                }
                t
            })
            .sum();
        (columns + buffers, visited)
    }

    pub fn allocation_size(&self) -> usize {
        self.chunks.iter().map(|c| c.allocation_size()).sum::<usize>()
            + self.chunks.capacity() * (std::mem::size_of::<Arc<Chunk<K>>>() + std::mem::size_of::<Chunk<K>>())
            + self.base.capacity() * std::mem::size_of::<u128>()
            + self.elems.iter().map(|e| e.capacity() * 4 + std::mem::size_of::<Vec<u32>>()).sum::<usize>()
    }
}

#[inline]
fn to_local<K: Key>(segments: &[Segment], k: K) -> u128 {
    let raw = k.to_u128();
    let mut local = 0;
    for s in segments {
        local |= ((raw >> s.shift) & s.mask) << s.local_shift;
    }
    local
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_bulk_apply_matches_the_waiting_map() {
        // Dec 26: big batches into a chunk skip the waiting map; the cells, the changes reported
        // and the count must be what one change at a time gives, round after round.
        let sizes = [1usize << 12, 16];
        let packer = Packer::new(&sizes);
        let mut rng = 0x9e3779b97f4a7c15u64;
        let mut next = || {
            rng ^= rng << 13;
            rng ^= rng >> 7;
            rng ^= rng << 17;
            rng
        };
        let (mut a, mut b) = (Chunk::<u64>::new(), Chunk::<u64>::new());
        let local = |k: u64| k as u128;
        for round in 0..6 {
            let n = [70_000usize, 20, 90_000, 3000, 65_536, 1][round];
            let mut changes: Vec<(u64, Option<i64>)> = (0..n)
                .map(|_| {
                    let k = u64::pack(&packer, &[(next() % 4096) as u32, (next() % 16) as u32]);
                    let v = match next() % 5 {
                        0 => None,
                        1 => Some(7), // often unchanged in later rounds
                        _ => Some((next() % 1000) as i64 - 500),
                    };
                    (k, v)
                })
                .collect();
            changes.sort_unstable_by_key(|c| c.0);
            changes.dedup_by_key(|c| c.0);
            let ra = a.apply_sorted(&changes, local);
            if a.needs_merge() {
                a.merge(local, false);
            }
            let rb = if b.buffer.is_empty() { b.apply_sorted_bulk(&changes, local, false) } else { b.apply_sorted(&changes, local) };
            if b.needs_merge() {
                b.merge(local, false);
            }
            assert_eq!(ra, rb, "round {round}: the changes reported");
            let cells = |c: &Chunk<u64>| {
                let mut v: Vec<(u128, i64)> = (0..c.values.len()).filter(|&i| c.values[i] != TOMBSTONE).map(|i| (c.local_at(i), c.values[i])).collect();
                v.extend(c.buffer.iter().map(|(k, v)| (*k as u128, *v)));
                v.sort_unstable();
                v
            };
            assert_eq!(cells(&a), cells(&b), "round {round}: the cells");
            for &(k, _) in &changes {
                let get = |c: &Chunk<u64>| c.search(k as u128, 0).ok().map(|i| c.values[i]).filter(|&v| v != TOMBSTONE).or(c.buffer.get(&k).copied());
                assert_eq!(get(&a), get(&b));
            }
        }
    }

    #[test]
    fn a_clone_shares_its_chunks_until_one_copy_changes_one() {
        // Dec 13: a sandbox's derived engine clones the base's store; at a billion cells a copy
        // was 5.5 GB and the second ran the server out of memory.
        let sizes = [64usize, 8, 4];
        let packer = Packer::new(&sizes);
        let mut base = LeafStore::<u64>::new(&packer, &sizes, vec![2]).unwrap();
        let cells: Vec<(u64, i64)> = (0..64u32).flat_map(|a| (0..8u32).flat_map(move |b| (0..4u32).map(move |c| (a, b, c))))
            .map(|(a, b, c)| (u64::pack(&packer, &[a, b, c]), (a * 100 + b * 10 + c) as i64 + 1)).collect();
        base.fill(cells.clone());
        base.compact();
        let mut copy = base.clone();
        copy.compact();
        assert!(base.chunks.iter().zip(&copy.chunks).all(|(a, b)| Arc::ptr_eq(a, b)), "a clone (and its compact) shares every chunk");
        let k = u64::pack(&packer, &[3, 2, 1]);
        copy.insert(k, -7);
        let id = copy.chunk_id(k);
        for (i, (a, b)) in base.chunks.iter().zip(&copy.chunks).enumerate() {
            assert_eq!(Arc::ptr_eq(a, b), i != id, "only the written chunk is copied (chunk {i})");
        }
        assert_eq!(copy.get(&k), Some(-7));
        assert_eq!(base.get(&k), Some(321 + 1), "the original keeps its value");
        let mut a: Vec<(u64, i64)> = base.iter().collect();
        a.sort_unstable();
        let mut want = cells;
        want.sort_unstable();
        assert_eq!(a, want);
    }

    #[test]
    fn a_compact_keeps_the_headroom_a_start_reserved() {
        // Item 5 (Dec 13): the build's compact after a start shrank a big chunk to fit, so the
        // next merge copied its columns (+7 GB at 905M cells).
        let sizes = [1usize << 16, 1 << 4];
        let packer = Packer::new(&sizes);
        let mut s = LeafStore::<u64>::new(&packer, &sizes, vec![]).unwrap();
        let n = 1usize << 14; // past HEADROOM_MIN under test
        s.reserve_sorted(&[n]);
        for i in 0..n {
            assert!(s.push_sorted((2 * i) as u64, 1));
        }
        s.finish_sorted();
        s.compact();
        let c = &s.chunks[0];
        assert!(c.values.capacity() >= n + n / 2 && c.lo.capacity() >= n + n / 2, "capacity {}", c.values.capacity());
        let (lo, vals) = (c.lo.as_ptr(), c.values.as_ptr());
        for i in 0..n / 4 {
            s.insert((2 * i + 1) as u64, 2);
        }
        s.compact();
        let c = &s.chunks[0];
        assert_eq!(c.values.len(), n + n / 4);
        assert!(std::ptr::eq(lo, c.lo.as_ptr()) && std::ptr::eq(vals, c.values.as_ptr()), "the merge moved the columns");
        // A small chunk still gives its spare room back.
        let mut t = LeafStore::<u64>::new(&packer, &sizes, vec![]).unwrap();
        t.reserve_sorted(&[100]);
        Arc::make_mut(&mut t.chunks[0]).values.reserve(10_000);
        t.compact();
        assert!(t.chunks[0].values.capacity() < 1000);
    }
    use std::collections::HashMap;

    struct Rng(u64);

    impl Rng {
        fn next(&mut self, below: usize) -> usize {
            self.0 ^= self.0 << 13;
            self.0 ^= self.0 >> 7;
            self.0 ^= self.0 << 17;
            (self.0 % below as u64) as usize
        }
    }

    /// Random inserts, overwrites and removes must match a plain map at every step, across merges.
    fn matches_a_map<K: Key>(sizes: &[usize], chunk_pos: Vec<usize>, keys: usize, ops: usize, wide: bool) {
        let packer = Packer::new(sizes);
        let mut store = LeafStore::<K>::new(&packer, sizes, chunk_pos).unwrap();
        assert_eq!(store.wide, wide);
        let mut rng = Rng(0x9E37_79B9_7F4A_7C15);
        let pool: Vec<K> = (0..keys)
            .map(|_| {
                let coord: Vec<u32> = sizes.iter().map(|&n| rng.next(n) as u32).collect();
                K::pack(&packer, &coord)
            })
            .collect();
        let mut model: HashMap<K, i64> = HashMap::new();
        for op in 0..ops {
            let k = pool[rng.next(keys)];
            if rng.next(3) == 0 {
                assert_eq!(store.remove(&k), model.remove(&k), "remove, op {op}");
            } else {
                // Zero is a real stored value: a fed rule cell that is currently empty.
                let v = rng.next(1000) as i64 - 500;
                assert_eq!(store.insert(k, v), model.insert(k, v), "insert, op {op}");
            }
            let probe = pool[rng.next(keys)];
            assert_eq!(store.get(&probe), model.get(&probe).copied(), "get, op {op}");
            assert_eq!(store.len(), model.len(), "len, op {op}");
        }
        let check = |store: &LeafStore<K>| {
            let mut got: Vec<(K, i64)> = store.iter().collect();
            let mut par: Vec<(K, i64)> = store.par_iter().collect();
            let mut want: Vec<(K, i64)> = model.iter().map(|(k, v)| (*k, *v)).collect();
            got.sort_unstable();
            par.sort_unstable();
            want.sort_unstable();
            assert_eq!(got, want);
            assert_eq!(par, want);
        };
        check(&store);
        store.compact();
        assert!(store.chunks.iter().all(|c| c.buffer.is_empty() && c.tombstones == 0));
        check(&store);
    }

    #[test]
    fn narrow_local_keys_with_chunks_between_other_dimensions() {
        matches_a_map::<u64>(&[50, 5, 300, 24, 1000], vec![1, 3], 40_000, 150_000, false);
    }

    #[test]
    fn wide_local_keys() {
        // 20 bits each: 100 key bits, 80 once two dimensions are chunk keys.
        let n = 1 << 20;
        matches_a_map::<u128>(&[n, 8, n, n, 8, n], vec![1, 4], 40_000, 150_000, true);
    }

    #[test]
    fn no_chunk_dimensions() {
        matches_a_map::<u64>(&[50, 300, 1000], vec![], 40_000, 150_000, false);
    }

    /// Batches of sets and removes must report exactly the cells they changed and leave the
    /// store equal to a plain map, including across merges.
    fn batches_match_a_map<K: Key>(sizes: &[usize], chunk_pos: Vec<usize>) {
        let packer = Packer::new(sizes);
        let mut store = LeafStore::<K>::new(&packer, sizes, chunk_pos).unwrap();
        let mut rng = Rng(0x2545_F491_4F6C_DD1D);
        let pool: Vec<K> = (0..30_000)
            .map(|_| {
                let coord: Vec<u32> = sizes.iter().map(|&n| rng.next(n) as u32).collect();
                K::pack(&packer, &coord)
            })
            .collect();
        let mut model: HashMap<K, i64> = HashMap::new();
        for round in 0..40 {
            let size = [1, 50, 5_000, 20_000][round % 4];
            let mut batch: HashMap<K, Option<i64>> = HashMap::new();
            for _ in 0..size {
                let v = if rng.next(4) == 0 { None } else { Some(rng.next(5) as i64 - 2) };
                batch.insert(pool[rng.next(pool.len())], v);
            }
            let mut want: Vec<(K, Option<i64>, Option<i64>)> = Vec::new();
            for (&k, &v) in &batch {
                let old = model.get(&k).copied();
                if old != v {
                    want.push((k, old, v));
                }
                match v {
                    Some(x) => model.insert(k, x),
                    None => model.remove(&k),
                };
            }
            let mut got = store.apply_batch(batch.into_iter().collect());
            got.sort_unstable();
            want.sort_unstable();
            assert_eq!(got, want, "round {round}");
            assert_eq!(store.len(), model.len(), "round {round}");
            for k in pool.iter().step_by(7) {
                assert_eq!(store.get(k), model.get(k).copied(), "round {round}");
            }
        }
    }

    /// `fill` of an empty store holds what inserting the same cells does: every cell, lookups,
    /// lengths and weighted sums; then writes work on it as on any store.
    fn fill_matches_inserts<K: Key>(sizes: &[usize], chunk_pos: Vec<usize>, cells: usize) {
        let packer = Packer::new(sizes);
        let mut rng = Rng(0x51_7CC1_B727_220A);
        let mut model: HashMap<K, i64> = HashMap::new();
        for _ in 0..cells {
            let coord: Vec<u32> = sizes.iter().map(|&n| rng.next(n) as u32).collect();
            model.insert(K::pack(&packer, &coord), rng.next(1000) as i64 - 500);
        }
        let mut filled = LeafStore::<K>::new(&packer, sizes, chunk_pos.clone()).unwrap();
        filled.fill(model.iter().map(|(k, v)| (*k, *v)).collect());
        let mut inserted = LeafStore::<K>::new(&packer, sizes, chunk_pos).unwrap();
        for (k, v) in &model {
            inserted.insert(*k, *v);
        }
        inserted.compact();
        assert_eq!(filled.len(), model.len());
        let all = |s: &LeafStore<K>| {
            let mut v: Vec<(K, i64)> = s.par_iter().collect();
            v.sort_unstable();
            v
        };
        assert_eq!(all(&filled), all(&inserted));
        for k in model.keys().step_by(5) {
            assert_eq!(filled.get(k), model.get(k).copied());
        }
        for probe in 0..50 {
            let tables: Vec<Vec<i32>> = sizes.iter()
                .map(|&n| if n > 4096 { vec![1; n] } else if rng.next(2) == 0 { vec![1; n] } else { (0..n).map(|_| rng.next(3) as i32 - 1).collect() })
                .collect();
            let nonzero: Vec<Vec<u32>> = tables.iter().map(|t| (0..t.len() as u32).filter(|&i| t[i as usize] != 0).collect()).collect();
            let w: Vec<DimWeights> = tables.iter().zip(&nonzero)
                .map(|(t, nz)| DimWeights { table: t, all_ones: t.iter().all(|&x| x == 1), nonzero: nz, leaves: t.len() })
                .collect();
            assert_eq!(filled.weighted_sum(&w).0, inserted.weighted_sum(&w).0, "sum {probe}");
        }
        let k = *model.keys().next().unwrap();
        filled.insert(k, 7);
        assert_eq!(filled.get(&k), Some(7));
        filled.remove(&k);
        assert_eq!(filled.get(&k), None);
        assert_eq!(filled.len(), model.len() - 1);
    }

    #[test]
    fn fill_with_narrow_local_keys() {
        fill_matches_inserts::<u64>(&[50, 5, 300, 24, 7], vec![1, 3], 60_000);
        fill_matches_inserts::<u64>(&[50, 300, 1000], vec![], 60_000);
    }

    #[test]
    fn fill_with_wide_local_keys() {
        let n = 1 << 20;
        fill_matches_inserts::<u128>(&[n, 8, n, n, 8, n], vec![1, 4], 30_000);
    }

    #[test]
    fn batches_with_narrow_local_keys() {
        batches_match_a_map::<u64>(&[50, 5, 300, 24, 1000], vec![1, 3]);
    }

    #[test]
    fn batches_with_wide_local_keys() {
        let n = 1 << 20;
        batches_match_a_map::<u128>(&[n, 8, n, n, 8, n], vec![1, 4]);
    }

    /// Weighted sums from local keys, with key ranges, must equal a sum over full keys, for
    /// random weights that exclude many, few or no leaves, with buffers and tombstones present.
    fn weighted_sums_match<K: Key>(sizes: &[usize], chunk_pos: Vec<usize>) {
        let packer = Packer::new(sizes);
        let mut store = LeafStore::<K>::new(&packer, sizes, chunk_pos).unwrap();
        let mut rng = Rng(0x1234_5678_9ABC_DEF1);
        for round in 0..3 {
            for _ in 0..60_000 {
                let coord: Vec<u32> = sizes.iter().map(|&n| rng.next(n) as u32).collect();
                let k = K::pack(&packer, &coord);
                if rng.next(5) == 0 {
                    store.remove(&k);
                } else {
                    store.insert(k, rng.next(1000) as i64 - 500);
                }
            }
            if round == 1 {
                store.compact();
            }
            for _ in 0..30 {
                let tables: Vec<Vec<i32>> = sizes
                    .iter()
                    .map(|&n| match rng.next(4) {
                        0 => vec![1; n],
                        1 => (0..n).map(|_| if rng.next(8) == 0 { rng.next(5) as i32 - 2 } else { 0 }).collect(),
                        2 => (0..n).map(|i| if i == rng.next(n) { 1 } else { 0 }).collect(),
                        _ => (0..n).map(|_| rng.next(3) as i32 - 1).collect(),
                    })
                    .collect();
                let nonzero: Vec<Vec<u32>> = tables.iter().map(|t| (0..t.len() as u32).filter(|&i| t[i as usize] != 0).collect()).collect();
                let w: Vec<DimWeights> = tables
                    .iter()
                    .zip(&nonzero)
                    .map(|(t, nz)| DimWeights { table: t, all_ones: t.iter().all(|&x| x == 1), nonzero: nz, leaves: t.len() })
                    .collect();
                let want: i128 = store
                    .iter()
                    .map(|(k, v)| (0..sizes.len()).fold(v as i128, |acc, p| acc * tables[p][k.get(&packer, p) as usize] as i128))
                    .sum();
                assert_eq!(store.weighted_sum(&w).0, want, "round {round}");
            }
        }
    }

    #[test]
    fn weighted_sums_with_narrow_local_keys() {
        weighted_sums_match::<u64>(&[50, 5, 300, 24, 7], vec![1, 3]);
    }

    #[test]
    fn weighted_sums_with_one_leaf_dimensions_on_top() {
        // restructure_cube add appends a dimension: its bits are the key's highest
        weighted_sums_match::<u64>(&[50, 5, 300, 24, 7, 1], vec![1, 3]);
        weighted_sums_match::<u64>(&[50, 5, 300, 24, 1, 7, 1], vec![1]);
    }

    #[test]
    fn a_one_leaf_dimension_on_top_keeps_the_key_ranges() {
        // The same cells with and without a one-leaf dimension on top (an added dimension):
        // a sum over one element of the next dimension visits the same cells.
        let visited = |sizes: &[usize]| {
            let packer = Packer::new(sizes);
            let mut store = LeafStore::<u64>::new(&packer, sizes, vec![]).unwrap();
            let mut rng = Rng(0x0BAD_5EED_1234_5678);
            for _ in 0..200_000 {
                let mut coord: Vec<u32> = sizes[..4].iter().map(|&n| rng.next(n) as u32).collect();
                coord.resize(sizes.len(), 0); // the added dimension's one element
                store.insert(<u64 as Key>::pack(&packer, &coord), 1);
            }
            store.compact();
            let tables: Vec<Vec<i32>> = sizes.iter().enumerate().map(|(p, &n)| if p == 3 { (0..n).map(|i| (i == 2) as i32).collect() } else { vec![1; n] }).collect();
            let nonzero: Vec<Vec<u32>> = tables.iter().map(|t| (0..t.len() as u32).filter(|&i| t[i as usize] != 0).collect()).collect();
            let w: Vec<DimWeights> = tables.iter().zip(&nonzero)
                .map(|(t, nz)| DimWeights { table: t, all_ones: t.iter().all(|&x| x == 1), nonzero: nz, leaves: t.len() }).collect();
            store.weighted_sum(&w)
        };
        let (sum, before) = visited(&[40, 30, 20, 50]);
        let (sum_added, after) = visited(&[40, 30, 20, 50, 1]);
        assert!(before < 200_000 / 10, "{before}");
        assert_eq!((sum_added, after), (sum, before));
    }

    #[test]
    fn weighted_sums_with_wide_local_keys() {
        let n = 1 << 20;
        weighted_sums_match::<u128>(&[n, 8, 40, n, 8, n, 30], vec![1, 4]);
    }

    #[test]
    fn too_many_chunks_falls_back_to_one() {
        let sizes = [1000, 1000, 50];
        let packer = Packer::new(&sizes);
        let store = LeafStore::<u64>::new(&packer, &sizes, vec![0, 1]).unwrap();
        assert!(store.chunk_pos.is_empty());
        assert_eq!(store.chunks.len(), 1);
    }

    #[test]
    fn rejects_local_keys_too_wide_for_the_columns() {
        let sizes = [1 << 20; 5];
        let packer = Packer::new(&sizes);
        assert!(LeafStore::<u128>::new(&packer, &sizes, vec![]).is_err());
    }
}
