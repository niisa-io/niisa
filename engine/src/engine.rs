// SPDX-License-Identifier: AGPL-3.0-only
//! The engine: leaf store, stored aggregate views, materialised rule cells and propagation.
//!
//! Design, following the design doc and the Python incremental prototype:
//! - Leaf store: inputs and materialised rule-driven base cells, keyed by packed element IDs.
//!   A stored 0 marks a rule cell that is fed (a driver input is non-empty) but currently empty.
//! - Views: stored aggregates at chosen levels per dimension, maintained by deltas on every leaf
//!   change. Report views serve reads; rule views are created automatically for every rule
//!   reference that reads a total, so a rule-driven base cell reads its consolidated inputs with
//!   one hash lookup.
//! - Writes: validated, applied, then propagated. Rule cells that read a changed cell are found
//!   per rule reference (by enumeration when the fan-out is small, otherwise by one batched
//!   parallel scan), recomputed in parallel one rule at a time in global rank order, and every
//!   cell that changes is propagated the same way until nothing is left.
//! - Reads: leaf lookups, rule evaluation for ratios, and totals summed from the smallest view
//!   that can answer them (or the leaf store), in parallel. Public reads are cached and the
//!   cache is invalidated by any change (coarse, deliberately simple for the spike).

use crate::hll::Hll;
use crate::key::{Key, Packer};
use crate::model::*;
use crate::dec::Dec;
use crate::num::{pow10, Q};
use crate::store::{DimWeights, LeafStore};
use hashbrown::HashMap;
use rayon::prelude::*;
use rustc_hash::{FxBuildHasher, FxHashMap, FxHashSet};
use serde::Serialize;
use std::collections::BTreeMap;
use std::io::Read;
use std::path::Path;
use std::sync::atomic::{AtomicI64, AtomicU64, Ordering};
use std::sync::Mutex;
use std::time::Instant;

pub type Map<K> = HashMap<K, i64, FxBuildHasher>;
const ENUM_LIMIT: usize = 4096;
const PAR_MIN: usize = 32_768;
/// Cells an export sorts at a time (`base_cells_sorted_iter`); NIISA_SORTED_BATCH sets another.
const SORTED_BATCH: usize = 16 << 20;
/// Report views whose leaves' scales differ by more than this are not built: converting every
/// value to the largest scale would cost too many of a 64-bit value's digits. Totals they
/// would serve are summed from the leaf store one scale group at a time.
const MAX_SCALE_SPREAD: u32 = 6;
const POW10: [i64; 19] = {
    let mut t = [1i64; 19];
    let mut i = 1;
    while i < 19 {
        t[i] = t[i - 1] * 10;
        i += 1;
    }
    t
};
/// Testing only (NIISA_PREFER_VIEWS=1 in verify): serve every total a view can answer from a
/// view, however small the leaf scan, so differential tests check view values on every read.
pub static PREFER_VIEWS: std::sync::atomic::AtomicBool = std::sync::atomic::AtomicBool::new(false);
/// Testing only (NIISA_ENUM_LIMIT): find rule cells by scan for fan-outs above this
/// many cells instead of `ENUM_LIMIT`, so small models exercise the scan path.
pub static ENUM_LIMIT_OVERRIDE: std::sync::atomic::AtomicUsize = std::sync::atomic::AtomicUsize::new(ENUM_LIMIT);
/// Scan cost per cell until enough reads have been timed to measure it.
const DEFAULT_NS_PER_CELL: f64 = 5.0;
/// View update cost until enough large batches have been timed to measure it.
const DEFAULT_NS_PER_UPDATE: f64 = 100.0;

pub struct View<K> {
    pub name: String,
    pub report: bool,
    pub levels: Vec<Level>,
    filter: Vec<Option<Vec<bool>>>,
    map: Vec<Option<Vec<Option<(u32, i32)>>>>,
    /// Scale every value in `data` is stored at, and the smallest leaf scale it includes.
    pub scale: u32,
    /// Store scale of the cube's untyped cells (its default type).
    default_scale: u32,
    min_scale: u32,
    /// Per type dimension, each element's scale (None: untyped), when the view mixes scales.
    typing: Option<Vec<(usize, Vec<Option<u32>>)>>,
    pub data: Map<K>,
    /// A total outgrew 64 bits: the view holds no data and is not read; totals it would
    /// serve are summed from the leaf store, in 128 bits.
    pub broken: bool,
    usage: ViewUsage,
    history: History,
}

/// Views of an engine a new one is derived from that the new one may copy (8a.5e), and the
/// rule cells calculated since, which a copied view must add.
pub(crate) struct Reuse<'a, K> {
    offered: Vec<&'a View<K>>,
    pushed: Vec<(K, i64)>,
}

impl<K> Default for Reuse<'_, K> {
    fn default() -> Self {
        Reuse { offered: Vec::new(), pushed: Vec::new() }
    }
}

/// What a view cost and saved since the last adaptation (see `Engine::adapt_plan`).
#[derive(Default)]
struct ViewUsage {
    pushes: u64,
    timed_pushes: u64,
    timed_ns: u64,
    served: AtomicU64,
    saved_ns: AtomicI64,
}

/// A view's usage over past windows, each window weighted by `decay` more than the next.
#[derive(Default, Clone, Debug)]
struct History {
    reads: f64,
    saved_ms: f64,
    cost_ms: f64,
    windows: u32,
}

/// Reads of one shape that no report view answered, over past windows (decayed like `History`).
struct SeenMiss {
    reads: f64,
    ns: f64,
    sample: Vec<u32>,
}

/// A view being built in the background, chunk by chunk. Chunks below `next_chunk` are
/// already in it, so writes to them are pushed into it as into any view; writes to later
/// chunks are picked up when those chunks are read.
struct Pending<K> {
    view: View<K>,
    next_chunk: usize,
    cells_read: usize,
    decision: ViewDecision,
    reads: f64,
    ns: f64,
    estimate: usize,
    sample: Vec<u32>,
}

/// Bytes a view map of this many cells allocates (hashbrown: power-of-two buckets at 7/8 load,
/// one control byte per bucket).
fn map_bytes<K>(cells: usize) -> usize {
    if cells == 0 {
        return 0;
    }
    let buckets = if cells < 4 {
        4
    } else if cells < 8 {
        8
    } else {
        (cells * 8 / 7).next_power_of_two()
    };
    buckets * (std::mem::size_of::<(K, i64)>() + 1) + 16
}

impl<K: Key> View<K> {
    fn new(model: &Model, cube: usize, name: String, report: bool, levels: Vec<Level>, filter: Vec<Option<Vec<bool>>>) -> View<K> {
        let map = levels
            .iter()
            .enumerate()
            .map(|(p, l)| match l {
                Level::Leaf => None,
                Level::Depth(h, d) => {
                    let dim = model.dim(cube, p);
                    Some((0..dim.n() as u32).map(|x| if dim.is_leaf[x as usize] { dim.at_depth(x, *h, *d) } else { None }).collect())
                }
            })
            .collect();
        let mut view = View {
            name,
            report,
            levels,
            filter,
            map,
            scale: DEFAULT_TYPE.scale,
            min_scale: DEFAULT_TYPE.scale,
            default_scale: DEFAULT_TYPE.scale,
            typing: None,
            data: Map::default(),
            broken: false,
            usage: ViewUsage::default(),
            history: History::default(),
        };
        view.set_scale(model, cube);
        view
    }

    /// Whether `old` (a view of an engine this one was derived from, whose cells kept their
    /// coordinates) sums the same leaves the same way: the same definition, weights, filter
    /// and scales for every element the old engine had. Elements added since hold no cells.
    fn same_as(&self, old: &View<K>) -> bool {
        fn prefix<T: PartialEq>(new: &[T], old: &[T]) -> bool {
            new.len() >= old.len() && new[..old.len()] == *old
        }
        fn opt<T: PartialEq>(new: &Option<Vec<T>>, old: &Option<Vec<T>>) -> bool {
            match (new, old) {
                (None, None) => true,
                (Some(n), Some(o)) => prefix(n, o),
                _ => false,
            }
        }
        self.name == old.name
            && self.report == old.report
            && self.levels == old.levels
            && (self.scale, self.min_scale, self.default_scale) == (old.scale, old.min_scale, old.default_scale)
            && self.filter.len() == old.filter.len()
            && self.filter.iter().zip(&old.filter).all(|(n, o)| opt(n, o))
            && self.map.len() == old.map.len()
            && self.map.iter().zip(&old.map).all(|(n, o)| opt(n, o))
            && match (&self.typing, &old.typing) {
                (None, None) => true,
                (Some(n), Some(o)) => n.len() == o.len() && n.iter().zip(o).all(|(a, b)| a.0 == b.0 && prefix(&a.1, &b.1)),
                _ => false,
            }
    }

    /// Fill from the leaf store, or copy the data of a matching view `reuse` offers and add the
    /// cells calculated since (8a.5e).
    fn fill_or_reuse(&mut self, packer: &Packer, leaf: &LeafStore<K>, n: usize, reuse: &mut Reuse<'_, K>) -> bool {
        if let Some(i) = reuse.offered.iter().position(|old| self.same_as(old)) {
            let old = reuse.offered.swap_remove(i);
            self.data = old.data.clone();
            self.broken = old.broken;
            let mut c = [0u32; MAXD];
            for &(k, delta) in &reuse.pushed {
                k.unpack(packer, &mut c[..n]);
                self.push(packer, &c[..n], delta);
            }
            return true;
        }
        self.fill(packer, leaf, n);
        false
    }

    /// The same view with no data: a sandbox's delta view.
    fn empty_like(&self) -> View<K> {
        View {
            name: self.name.clone(),
            report: self.report,
            levels: self.levels.clone(),
            filter: self.filter.clone(),
            map: self.map.clone(),
            scale: self.scale,
            min_scale: self.min_scale,
            default_scale: self.default_scale,
            typing: self.typing.clone(),
            data: Map::default(),
            broken: false,
            usage: ViewUsage::default(),
            history: History::default(),
        }
    }

    /// The view stores every cell at one scale: the largest scale of the leaves it includes.
    /// When those leaves have more than one scale, each value is converted on the way in.
    fn set_scale(&mut self, model: &Model, cube: usize) {
        let mut mask = 0u32;
        let mut done = false;
        for &p in &model.cubes[cube].type_dims {
            let dim = model.dim(cube, p);
            let (mut m, mut untyped) = (0u32, false);
            for &x in &dim.leaves {
                let included = self.filter[p].as_ref().map_or(true, |f| f[x as usize])
                    && self.map[p].as_ref().map_or(true, |m| matches!(m[x as usize], Some((_, w)) if w != 0));
                if included {
                    match dim.ntype[x as usize] {
                        Some(t) if t.float => {}
                        Some(t) => m |= 1 << t.store_scale(),
                        None => untyped = true,
                    }
                }
            }
            mask |= m;
            if !untyped {
                done = true;
                break;
            }
        }
        if !done {
            mask |= 1 << model.cubes[cube].default_type.store_scale();
        }
        self.default_scale = model.cubes[cube].default_type.store_scale();
        if mask == 0 {
            return;
        }
        self.scale = 31 - mask.leading_zeros();
        self.min_scale = mask.trailing_zeros();
        if mask.count_ones() > 1 {
            let float_scale = model.cubes[cube].scale;
            self.typing = Some(
                model.cubes[cube]
                    .type_dims
                    .iter()
                    .map(|&p| (p, model.dim(cube, p).ntype.iter().map(|t| t.map(|t| if t.float { float_scale } else { t.store_scale() })).collect()))
                    .collect(),
            );
        }
    }

    /// How far apart the scales of the leaves it includes are (0 for a single scale).
    fn scale_spread(&self) -> u32 {
        self.scale - self.min_scale
    }

    /// Factor that brings a value stored at a leaf's scale to the view's scale.
    #[inline]
    fn factor(&self, coord: &[u32]) -> i64 {
        match &self.typing {
            None => 1,
            Some(typing) => {
                let s = typing.iter().find_map(|(p, t)| t[coord[*p] as usize]).unwrap_or(self.default_scale);
                POW10[(self.scale - s) as usize]
            }
        }
    }

    /// Map a leaf coordinate to this view's key elements; returns the weight (0 = not included).
    #[inline]
    fn project(&self, coord: &[u32], out: &mut [u32]) -> i64 {
        let mut w: i64 = 1;
        for (p, &e) in coord.iter().enumerate() {
            if let Some(f) = &self.filter[p] {
                if !f[e as usize] {
                    return 0;
                }
            }
            match &self.map[p] {
                None => out[p] = e,
                Some(m) => match m[e as usize] {
                    Some((a, ww)) if ww != 0 => {
                        out[p] = a;
                        w *= ww as i64;
                    }
                    _ => return 0,
                },
            }
        }
        w
    }

    #[inline]
    fn push(&mut self, packer: &Packer, coord: &[u32], delta: i64) -> bool {
        self.usage.pushes += 1;
        let mut out = [0u32; MAXD];
        let w = self.project(coord, &mut out);
        if w == 0 {
            return false;
        }
        if self.broken {
            return true;
        }
        let key = K::pack(packer, &out[..coord.len()]);
        let add = delta as i128 * w as i128 * if self.typing.is_some() { self.factor(coord) as i128 } else { 1 };
        let next = self.data.get(&key).copied().unwrap_or(0) as i128 + add;
        match i64::try_from(next) {
            Ok(0) => {
                self.data.remove(&key);
            }
            Ok(v) => {
                self.data.insert(key, v);
            }
            Err(_) => self.break_view(),
        }
        true
    }

    /// Add another view of the same shape into this one (merging two steps of the history).
    fn absorb(&mut self, other: View<K>) {
        if other.broken {
            self.break_view();
        }
        if self.broken {
            return;
        }
        for (k, x) in other.data.iter() {
            let next = self.data.get(k).copied().unwrap_or(0) as i128 + *x as i128;
            match i64::try_from(next) {
                Ok(0) => {
                    self.data.remove(k);
                }
                Ok(v) => {
                    self.data.insert(*k, v);
                }
                Err(_) => return self.break_view(),
            }
        }
    }

    /// A total outgrew 64 bits: drop the data and stop serving reads.
    fn break_view(&mut self) {
        self.broken = true;
        self.data = Map::default();
    }

    fn fill(&mut self, packer: &Packer, leaf: &LeafStore<K>, n: usize) {
        self.data = Map::default();
        self.broken = false;
        self.fill_chunks(packer, leaf, n, 0..leaf.chunk_slots());
        self.data.retain(|_, v| *v != 0);
    }

    /// Add the cells of chunks `range` of the leaf store into the view.
    fn fill_chunks(&mut self, packer: &Packer, leaf: &LeafStore<K>, n: usize, range: std::ops::Range<usize>) {
        let this = &*self;
        // Checked once per build: a view whose leaves share one scale (the usual case) adds
        // values as they are, with no per-cell conversion.
        let mixed = this.typing.is_some();
        let overflow = std::sync::atomic::AtomicBool::new(false);
        let add_to = |slot: &mut i64, add: i128| match i64::try_from(*slot as i128 + add) {
            Ok(v) => *slot = v,
            Err(_) => overflow.store(true, Ordering::Relaxed),
        };
        let part = leaf
            .par_iter_chunks(move |id, _| range.contains(&id))
            .fold(Map::<K>::default, |mut acc, (k, v)| {
                if v != 0 {
                    let mut c = [0u32; MAXD];
                    k.unpack(packer, &mut c[..n]);
                    let mut out = [0u32; MAXD];
                    let w = this.project(&c[..n], &mut out);
                    if w != 0 {
                        let add = v as i128 * w as i128 * if mixed { this.factor(&c[..n]) as i128 } else { 1 };
                        add_to(acc.entry(K::pack(packer, &out[..n])).or_insert(0), add);
                    }
                }
                acc
            })
            .reduce(Map::<K>::default, |a, b| {
                let (mut big, small) = if a.len() >= b.len() { (a, b) } else { (b, a) };
                for (k, v) in small {
                    add_to(big.entry(k).or_insert(0), v as i128);
                }
                big
            });
        if self.broken {
            return;
        }
        if self.data.is_empty() {
            self.data = part;
        } else {
            for (k, v) in part {
                add_to(self.data.entry(k).or_insert(0), v as i128);
            }
        }
        if overflow.load(Ordering::Relaxed) {
            self.break_view();
        }
    }

    fn can_answer(&self, model: &Model, cube: usize, g: &[u32]) -> bool {
        self.levels.iter().enumerate().all(|(p, l)| match l {
            Level::Leaf => self.filter[p].is_none(),
            Level::Depth(h, d) => matches!(model.dim(cube, p).depth_in(g[p], *h), Some(x) if x <= *d),
        })
    }
}

/// A candidate view's counted size against its exact size (see `Engine::size_check`).
#[derive(Serialize)]
pub struct SizeCheck {
    pub cube: String,
    pub shape: String,
    pub counted: usize,
    pub exact: usize,
    pub count_ms: f64,
}

pub struct CubeState<K> {
    pub packer: Packer,
    pub leaf: LeafStore<K>,
    pub views: Vec<View<K>>,
    pub rule_views: FxHashMap<(usize, usize), usize>,
    pub input_sample: Vec<K>,
    reads: ReadStats,
    base_changes: u64,
    /// Base changes over past windows, decayed like view history: what a new view would
    /// have had to absorb.
    changes_seen: f64,
    misses_seen: FxHashMap<Vec<Level>, SeenMiss>,
    /// Real sizes of views built for a shape, so later decisions do not rely on the estimate.
    known_cells: FxHashMap<Vec<Level>, usize>,
    /// Distinct-count sizes of candidate views not yet built, with the leaf-store size they
    /// were counted at; recounted once the store has grown or shrunk by a tenth.
    counted_cells: FxHashMap<Vec<Level>, (usize, usize)>,
    pending: Vec<Pending<K>>,
}

/// Read costs, for adaptive view selection. Scan rates persist across adaptations as
/// calibration; misses (reads no report view could answer, by shape) reset each time.
#[derive(Default)]
struct ReadStats {
    view_ns: AtomicU64,
    view_cells: AtomicU64,
    leaf_ns: AtomicU64,
    leaf_cells: AtomicU64,
    misses: Mutex<FxHashMap<Vec<Level>, Miss>>,
}

/// Reads of one shape that no report view could answer.
struct Miss {
    reads: u64,
    ns: u64,
    sample: Vec<u32>, // one such read, to check a new view would serve it
}

impl ReadStats {
    fn rate(ns: &AtomicU64, cells: &AtomicU64) -> f64 {
        let c = cells.load(Ordering::Relaxed);
        if c < 10_000 {
            DEFAULT_NS_PER_CELL
        } else {
            ns.load(Ordering::Relaxed) as f64 / c as f64
        }
    }
    fn view_rate(&self) -> f64 {
        Self::rate(&self.view_ns, &self.view_cells)
    }
    fn leaf_rate(&self) -> f64 {
        Self::rate(&self.leaf_ns, &self.leaf_cells)
    }
}

/// How `Engine::adapt_plan` weighs views.
#[derive(Clone, Debug)]
pub struct AdaptPolicy {
    /// Reads of one shape (decayed) needed before it is a candidate view.
    pub min_reads: f64,
    /// Candidate views queued per adaptation.
    pub max_builds: usize,
    /// Report views kept per cube.
    pub max_report_views: usize,
    /// Weight on update cost against read savings; 0 keeps every view that saved anything.
    pub write_weight: f64,
    /// Weight of each past window relative to the one after it (0 remembers one window only).
    pub decay: f64,
    /// Hysteresis around break-even: a view is added only when it saves `1 + margin` times
    /// its cost, and dropped only when it saves less than `1 - margin` times its cost.
    pub margin: f64,
    /// Windows a view is observed before it can be dropped.
    pub min_windows: u32,
    /// Bytes all report views together may hold.
    pub view_budget_bytes: usize,
}

impl Default for AdaptPolicy {
    fn default() -> AdaptPolicy {
        AdaptPolicy {
            min_reads: 3.0,
            max_builds: 4,
            max_report_views: 16,
            write_weight: 1.0,
            decay: 0.5,
            margin: 0.25,
            min_windows: 2,
            view_budget_bytes: usize::MAX,
        }
    }
}

#[derive(Serialize, Debug, Default, Clone)]
pub struct ViewDecision {
    pub name: String,
    pub cells: usize,
    pub bytes: usize,
    pub reads: f64,
    pub saved_ms: f64,
    pub cost_ms: f64,
    pub note: String,
}

#[derive(Serialize, Debug, Default)]
pub struct AdaptReport {
    pub kept: Vec<ViewDecision>,
    pub dropped: Vec<ViewDecision>,
    /// Candidates whose build was started, finished by `adapt_step`.
    pub queued: Vec<ViewDecision>,
    pub added: Vec<ViewDecision>,
    pub rejected: Vec<ViewDecision>,
    pub report_views: usize,
    pub report_view_bytes: usize,
    pub ns_per_update: f64,
    pub seconds: f64,
}

/// What one `Engine::adapt_step` did.
#[derive(Serialize, Debug, Default)]
pub struct AdaptStep {
    pub cells: usize,
    pub added: Vec<ViewDecision>,
    pub rejected: Vec<ViewDecision>,
    /// Views still being built.
    pub pending: usize,
    pub seconds: f64,
}

/// A batch of rule results at least this big is stored in a sandbox in bulk (`overlay_set_bulk`);
/// NIISA_BULK_STORE_MIN sets it (tests: 1, so every batch takes the bulk path).
fn bulk_store_min() -> usize {
    static MIN: std::sync::OnceLock<usize> = std::sync::OnceLock::new();
    *MIN.get_or_init(|| std::env::var("NIISA_BULK_STORE_MIN").ok().and_then(|v| v.parse().ok()).unwrap_or(4096))
}

/// Per (rule cube, rule, reference): the mask of the positions a change fixes, whether the scan
/// can skip chunks, the masked keys wanted, and whether to discover new cells too (`schedule`).
type Scans<K> = FxHashMap<(usize, usize, usize), (K, bool, FxHashSet<K>, bool)>;

/// Changed cells one core schedules at a time when they are scheduled on every core.
const SCHEDULE_PART: usize = 16_384;

/// NIISA_PAR_SCHEDULE_MIN: changed cells from which they are scheduled on every core (tests).
fn par_schedule_min() -> usize {
    static MIN: std::sync::OnceLock<usize> = std::sync::OnceLock::new();
    *MIN.get_or_init(|| std::env::var("NIISA_PAR_SCHEDULE_MIN").ok().and_then(|v| v.parse().ok()).unwrap_or(PAR_MIN))
}

/// NIISA_SERIAL_SCHEDULE=1: changed cells scheduled one at a time, as before Dec 26.
fn serial_schedule() -> bool {
    static ON: std::sync::OnceLock<bool> = std::sync::OnceLock::new();
    *ON.get_or_init(|| std::env::var("NIISA_SERIAL_SCHEDULE").is_ok_and(|v| v == "1"))
}

/// NIISA_PAR_STORE_MIN: the batch size from which a batch is checked and keyed on every core (tests).
fn par_store_min() -> usize {
    static MIN: std::sync::OnceLock<usize> = std::sync::OnceLock::new();
    *MIN.get_or_init(|| std::env::var("NIISA_PAR_STORE_MIN").ok().and_then(|v| v.parse().ok()).unwrap_or(PAR_MIN))
}

/// NIISA_SERIAL_STORE=1: a big batch's checks, keys and records one cell at a time, as before Dec 26.
fn serial_store() -> bool {
    static ON: std::sync::OnceLock<bool> = std::sync::OnceLock::new();
    *ON.get_or_init(|| std::env::var("NIISA_SERIAL_STORE").is_ok_and(|v| v == "1"))
}

/// NIISA_BULK_STORE=0: store every batch cell by cell, as before (a reference for tests).
fn no_bulk_store() -> bool {
    static OFF: std::sync::OnceLock<bool> = std::sync::OnceLock::new();
    *OFF.get_or_init(|| std::env::var("NIISA_BULK_STORE").is_ok_and(|v| v == "0"))
}

#[derive(Default, Serialize, Clone, Debug)]
pub struct PropStats {
    pub changed_inputs: usize,
    pub rule_cells_recomputed: usize,
    pub rule_cells_changed: usize,
    pub batches: usize,
    pub scans: usize,
    pub micros: u128,
    pub schedule_us: u128,
    pub eval_us: u128,
    pub store_us: u128,
    pub views_us: u128,
}

/// Each engine built gets its own number (incremental links: a pin belongs to one engine's
/// history, and a structure commit builds a new engine).
static ENGINE_IDS: AtomicU64 = AtomicU64::new(1);

/// NIISA_TEST_SKIP_RULE=<rule>: propagation leaves that rule's cells stale (a planted bug, tests only).
fn test_skip_rule() -> Option<&'static str> {
    static SKIP: std::sync::OnceLock<Option<String>> = std::sync::OnceLock::new();
    SKIP.get_or_init(|| std::env::var("NIISA_TEST_SKIP_RULE").ok().filter(|v| !v.is_empty())).as_deref()
}

/// NIISA_NO_TOTAL_MEMO=1 turns the batch totals cache off (comparisons, and a way back).
fn no_total_memo() -> bool {
    static OFF: std::sync::OnceLock<bool> = std::sync::OnceLock::new();
    *OFF.get_or_init(|| std::env::var("NIISA_NO_TOTAL_MEMO").is_ok_and(|v| v == "1"))
}


/// A batch's totals (see `Engine::total_memo`): sum, scale and denominator by cube and
/// coordinate, in shards so the batch's threads rarely wait for each other.
struct TotalMemo {
    shards: Vec<parking_lot::Mutex<FxHashMap<(usize, Vec<u32>), (i128, u32, i128)>>>,
}

impl TotalMemo {
    fn new() -> TotalMemo {
        TotalMemo { shards: (0..64).map(|_| parking_lot::Mutex::new(FxHashMap::default())).collect() }
    }

    fn shard(&self, cube: usize, coord: &[u32]) -> &parking_lot::Mutex<FxHashMap<(usize, Vec<u32>), (i128, u32, i128)>> {
        let mut h = cube as u64;
        for &c in coord {
            h = h.wrapping_mul(0x9E37_79B9_7F4A_7C15).wrapping_add(c as u64);
        }
        &self.shards[(h >> 58) as usize]
    }
}

/// Whether an engine's rules are worked out (docs/texts-before-rules.md).
#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub enum Worked {
    /// Built by `load_waiting`: cells and views, no rule worked out; it answers nothing until
    /// `give_texts`.
    Waiting,
    /// In `give_texts`: its text cells given, its rules being worked out (text cells drive).
    Working,
    Ready,
}

pub struct Engine<K> {
    /// This engine's number (ENGINE_IDS); a widened engine keeps it, as it keeps its pins.
    pub id: u64,
    /// Whether its rules are worked out (`load_waiting`, `give_texts`).
    pub worked: Worked,
    pub model: Model,
    pub cubes: Vec<CubeState<K>>,
    refs_into: Vec<Vec<(usize, usize, usize, bool)>>,
    pub epoch: u64,
    cache: Mutex<FxHashMap<(usize, K), (u64, Option<Q>)>>,
    pub cache_hits: AtomicU64,
    pub build_log: Vec<(String, f64)>,
    /// The policy of the last `adapt_plan`, which background builds finish under.
    policy: AdaptPolicy,
    /// Open sandboxes, by id.
    /// Open sandboxes' overlays, each behind its own lock (concurrency Step E): a sandbox's call
    /// locks only its own; base writes, with the model exclusive, lock each as they visit it.
    /// A plain sandbox opened beside other calls adds its overlay through `&self`; it waits apart
    /// until the model is next held alone (`absorb_fresh`, docs/create-sandbox-alongside.md).
    pub overlays: crate::append::OvMap<OvLock<K>>,
    next_overlay: std::sync::atomic::AtomicU32,
    /// Old values of the base's cells, for the versions pinned (versions.rs).
    versions: crate::versions::Versions<K>,
    /// Per pinned version, its step's corrections in each view's shape (per cube, parallel to
    /// the cube's views): the value at the version less the value at the next pinned one (the
    /// newest: less the value now). So the base now plus the steps from V on is the base at V.
    /// A commit pushes each change once, into the newest step, however many sandboxes are open.
    steps: BTreeMap<u64, Vec<Vec<View<K>>>>,
    /// NIISA_OLD_PINS=1: sandboxes made from now on keep their own copy of each change to the
    /// base instead (`pin_overlays`), as before the shared history; for comparison.
    pub(crate) old_pins: bool,
    /// Why the last write refused with RULE_TOO_LARGE failed (taken by the caller).
    pub overflow: Option<Overflow>,
    /// Totals read during one batch of rule cells (`propagate`), each worked out once: the batch
    /// is evaluated against one state and applied after, so every cell of it reads the same
    /// total (Nov 30: an allocation rule dividing by a key account's total re-summed it for each
    /// of millions of cells). None outside a batch.
    total_memo: Option<TotalMemo>,
    /// Propagation may stop for the work budget here: the caller puts its write back, or the
    /// engine is new and dropped on an error (`budget`).
    abortable: bool,
    /// Text cells rules read through lookups and text comparisons (4b.3a), per cube: only the
    /// cubes `reads_text` marks hold any. The text store (crate::text) keeps every text cell;
    /// the Api copies the ones read here (Engine::write_texts).
    texts: Vec<FxHashMap<Vec<u32>, u32>>,
    pub reads_text: Vec<bool>,
    /// Every rule cell came over from an engine that read the same text cells and none was
    /// worked out (Engine::derive with same_values): the first give_texts only stores them.
    carried: bool,
    /// Derived with every value kept (Engine::derive with same_values, no rule worked out): each
    /// cell, input or rule, holds what the engine it came from held at its place there.
    pub kept_values: bool,
    /// Dec 8: for a sandbox's own engine, per cube, whether any of its rules was worked out
    /// again since the base (Api::derive_side sets it: the derives' dirty rules, carried over
    /// each derive); None when unknown (a rebuild): every cube's rule cells may differ from the
    /// base's. Read by rule_warnings to scan only cubes whose rule cells can have changed.
    pub rules_changed: Option<Vec<bool>>,
    /// Dec 11 (link caches kept across a structure commit): per cube of a derived engine, whether
    /// the derive took its store over as it was, at the same cube and keys, with no sandbox
    /// write in it (Engine::derive). Api::derive_side turns it into `cells_as_base`.
    pub copied_clean: Vec<bool>,
    /// Dec 11: for a sandbox's own engine, per cube, whether it holds the base's cells exactly,
    /// at the same keys (copied clean by every derive since the base, no rule worked out again);
    /// None when unknown (a rebuild). The commit tells the links which cubes stayed so.
    pub cells_as_base: Option<Vec<bool>>,
    /// Per dimension: element names normalised, then alias values (set by the Api from the
    /// committed alias attributes), for text that names an element.
    names: Vec<FxHashMap<String, u32>>,
    aliases: Vec<FxHashMap<String, u32>>,
}

/// A sandbox: the leaf cells whose value differs from the base at its version, and for each of
/// the base's views a delta view holding the sandbox's differences. A read in the sandbox is the
/// base's answer at its version (the base now, corrected by the shared history's steps from its
/// version on) plus the overlay's, so it goes on seeing the base it branched from. A sandbox
/// with no version (NIISA_OLD_PINS=1) instead keeps the old value of each cell the base changes.
pub struct Overlay<K> {
    /// The pinned version of the base it reads (None: it keeps its own copy of changes).
    pub version: Option<u64>,
    /// Per cube: the cell's value in the sandbox (None: no cell, though the base has one).
    pub cells: Vec<FxHashMap<K, Option<i64>>>,
    /// Per cube, parallel to the cube's views: sandbox minus base, in each view's shape.
    deltas: Vec<Vec<View<K>>>,
    /// Text cells read by rules (4b.3a) whose text differs from the base's (None: none here).
    texts: FxHashMap<(usize, Vec<u32>), Option<u32>>,
    /// A batch's totals while the sandbox propagates (`TotalMemo`): the sandbox's own, so a
    /// sandbox's call changes nothing of the engine's (concurrency Step E).
    memo: Option<TotalMemo>,
}

/// The base changed a cell from `old` to `new`: every open sandbox without a version keeps
/// seeing `old` (the others read it through the shared history).
/// An open sandbox's overlay and its lock.
pub type OvLock<K> = std::sync::Arc<parking_lot::Mutex<Overlay<K>>>;

/// One thread's share of the cells `Engine::derive` carries over, per target cube: inputs, kept
/// rule cells, and clashes (key and the rule that now wins the cell).
type Sorted<K> = Vec<(usize, Vec<(K, i64)>, Vec<(K, i64)>, Vec<(K, usize)>)>;

/// An overlay taken out of the map for good (dropped or folded), the model held exclusive.
fn owned<K>(o: OvLock<K>) -> Overlay<K> {
    std::sync::Arc::try_unwrap(o).ok().expect("no call holds a sandbox being dropped").into_inner()
}

fn pin_overlays<K: Key>(overlays: &crate::append::OvMap<OvLock<K>>, packer: &Packer, ci: usize, k: K, coord: &[u32], old: Option<i64>, new: Option<i64>) {
    let d = new.unwrap_or(0) - old.unwrap_or(0);
    for ov in overlays.values() {
        let mut ov = ov.lock();
        if ov.version.is_some() {
            continue;
        }
        ov.cells[ci].entry(k).or_insert(old);
        if d != 0 {
            for v in ov.deltas[ci].iter_mut() {
                v.push(packer, coord, -d);
            }
        }
    }
}

/// The base changed a cell by `d`: the newest pinned version's step takes it back, once.
fn push_steps<K: Key>(steps: &mut BTreeMap<u64, Vec<Vec<View<K>>>>, packer: &Packer, ci: usize, coord: &[u32], d: i64) {
    if d == 0 {
        return;
    }
    if let Some(mut s) = steps.last_entry() {
        for v in s.get_mut()[ci].iter_mut() {
            v.push(packer, coord, -d);
        }
    }
}

/// The leaf cells of a cube a sandbox sees other than as the base now holds them: its own cells,
/// then (reading through the shared history) the base's old values at its version.
pub(crate) struct Seen<'a, K> {
    own: &'a FxHashMap<K, Option<i64>>,
    old: Option<(&'a crate::versions::Versions<K>, u64, usize)>,
}

impl<K: Key> Seen<'_, K> {
    #[inline]
    fn get(&self, k: &K) -> Option<Option<i64>> {
        if let Some(v) = self.own.get(k) {
            return Some(*v);
        }
        self.old.and_then(|(vs, v, ci)| vs.old_at(v, ci, k))
    }

    #[inline]
    fn contains_key(&self, k: &K) -> bool {
        self.get(k).is_some()
    }

    fn is_empty(&self) -> bool {
        self.own.is_empty() && self.old.is_none_or(|(vs, v, ci)| vs.changed_since(v, ci).next().is_none())
    }

    fn iter(&self) -> impl Iterator<Item = (K, Option<i64>)> + '_ {
        let own = self.own;
        own.iter().map(|(k, v)| (*k, *v)).chain(self.old.into_iter().flat_map(move |(vs, v, ci)| vs.changed_since(v, ci).filter(move |(k, _)| !own.contains_key(k))))
    }
}

fn for_each_combo(fans: &[(usize, &[u32])], base: &mut [u32], f: &mut dyn FnMut(&[u32])) {
    if fans.iter().any(|(_, v)| v.is_empty()) {
        return;
    }
    let mut idx = vec![0usize; fans.len()];
    loop {
        for (i, (p, v)) in fans.iter().enumerate() {
            base[*p] = v[idx[i]];
        }
        f(base);
        let mut i = 0;
        loop {
            if i == fans.len() {
                return;
            }
            idx[i] += 1;
            if idx[i] < fans[i].1.len() {
                break;
            }
            idx[i] = 0;
            i += 1;
        }
    }
}

/// Whether q lies exactly halfway between two multiples of 10^-scale (its scaled value, in
/// lowest terms, has denominator 2). None (too large to tell) counts as a tie, so the caller
/// takes the decimal path.
fn on_tie(q: Q, scale: u32) -> bool {
    q.try_mul(Q::new(pow10(scale), 1)).map_or(true, |x| x.d == 2)
}

/// A fraction as a 50-digit decimal (exact when it terminates within 50 digits).
fn q_to_dec(q: Q) -> Dec {
    Dec::from_big(q.n.into(), 0).div(&Dec::from_big(q.d.into(), 0))
}

/// A decimal as a fraction with a power-of-ten denominator, keeping up to 30 significant
/// digits and 37 decimal places (for float rule results computed in decimal; a float holds 17).
fn dec_to_q(d: &Dec) -> Q {
    let text = d.plain();
    let neg = text.starts_with('-');
    let (int, frac) = text.trim_start_matches('-').split_once('.').map_or((text.trim_start_matches('-'), ""), |(a, b)| (a, b));
    let digits = format!("{int}{frac}");
    let lead = digits.len() - digits.trim_start_matches('0').len();
    let significant = digits.len() - lead;
    // Drop trailing digits beyond 30 significant ones or 37 decimal places.
    let drop = significant.saturating_sub(30).max(frac.len().saturating_sub(37)).min(digits.len());
    let body = &digits[..digits.len() - drop];
    let n: i128 = if body.trim_start_matches('0').is_empty() { 0 } else { body.trim_start_matches('0').parse().expect("at most 30 digits") };
    let n = if neg { -n } else { n };
    let places = frac.len() as i64 - drop as i64;
    if places >= 0 {
        Q::new(n, pow10(places as u32))
    } else {
        Q::new(n * pow10((-places) as u32), 1)
    }
}

/// A rule result with more than 18 digits at its store scale: it cannot be stored.
#[derive(Debug)]
pub struct TooLarge;

/// The rule cell a refused write would have made too large to store, and the cells it reads
/// with their values then: the first such cell in rank order, then by coordinate.
/// A sandbox write the engine refused (`write_batch_in`, `write_texts_in`): why, and for
/// RULE_TOO_LARGE the rule cell that went over (the base's writes keep it in `Engine::overflow`).
#[derive(Debug)]
pub struct Refused {
    pub why: String,
    pub overflow: Option<Overflow>,
}

impl From<String> for Refused {
    fn from(why: String) -> Refused {
        Refused { why, overflow: None }
    }
}

#[derive(Debug, Clone)]
pub struct Overflow {
    pub cube: usize,
    pub rule: usize,
    pub coord: Vec<u32>,
    pub reads: Vec<(usize, Vec<u32>, Option<Q>)>,
}

/// The error a write gets when it would make a rule result too large to store.
pub const RULE_TOO_LARGE: &str = "rule result too large to store";
/// A write or rebuild stopped by the call's work budget (`budget`); nothing was changed.
pub const OVER_BUDGET: &str = "over the call's work budget";
/// A sandbox write stopped by the sandbox's cell limit (`budget::max_cells`); nothing was changed.
pub const SANDBOX_TOO_LARGE: &str = "over the sandbox's cell limit";

/// The work budget (docs/roadmap.md, Order item 0.2): a call that starts new work (a write, a
/// structure call) gets a deadline (NIISA_CALL_BUDGET_S, default 300 s; 0 turns it off). Past
/// it, work stops only where it can be undone or thrown away: a write's propagation (the write
/// is put back) and an engine being built (it is dropped). Commits, refreshes, link fills and
/// key widening pause it: they finish work already accepted. Each call has its own deadline,
/// kept by the thread that runs it (calls on different sandboxes run side by side, concurrency
/// Step E); work it hands to other threads (rayon) checks a `Handle` taken before.
pub mod budget {
    use std::cell::RefCell;
    use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering::Relaxed};
    use std::sync::{Arc, OnceLock};
    use std::time::Instant;

    static START: OnceLock<Instant> = OnceLock::new();

    /// One call's budget: milliseconds since START when it runs out (u64::MAX: no deadline),
    /// whether work stopped, and the most cells a sandbox may hold (0: no limit) with how many
    /// it held when work stopped for it.
    struct State {
        deadline: u64,
        over: AtomicBool,
        max_cells: usize,
        held: AtomicUsize,
        floor: AtomicUsize,
    }

    thread_local! {
        static CURRENT: RefCell<Option<Arc<State>>> = const { RefCell::new(None) };
    }

    /// The tools that start new work.
    pub const TOOLS: [&str; 24] = ["write_cells", "copy_slice", "save_rule", "save_grant", "save_rights", "set_metadata", "restructure_cube", "add_elements", "add_dimension", "add_attribute",
        "rename", "move_element", "delete_element", "delete_cube", "delete_dimension", "delete_attribute", "save_link", "delete_link",
        "add_cube", "apply_model_document", "undo_structure", "load_dimension", "load_cube", "save_subset"];

    fn now_ms() -> u64 {
        START.get_or_init(Instant::now).elapsed().as_millis() as u64 + 1
    }

    /// The budget in seconds (fractions for tests); 0: off.
    pub fn seconds() -> f64 {
        std::env::var("NIISA_CALL_BUDGET_S").ok().and_then(|v| v.parse::<f64>().ok()).filter(|v| *v >= 0.0).unwrap_or(300.0)
    }

    /// The most changed cells a sandbox may hold, rule results included (NIISA_SANDBOX_MAX_CELLS,
    /// default 10 million; 0 turns it off). Dec 5: a spread of 425,520 cells on the full-size
    /// sales model left 4.58M changed cells (an allocation rule moves every share), 210 MB.
    pub fn max_cells() -> usize {
        std::env::var("NIISA_SANDBOX_MAX_CELLS").ok().and_then(|v| v.parse::<usize>().ok()).unwrap_or(10_000_000)
    }

    /// Puts back this thread's budget as it was before (a budget started or paused) when dropped.
    pub struct Guard {
        before: Option<Arc<State>>,
    }

    impl Drop for Guard {
        fn drop(&mut self) {
            let before = self.before.take();
            CURRENT.with(|c| *c.borrow_mut() = before);
        }
    }

    /// A budget for a call of `tool` on this thread, unless it does not start new work, a budget
    /// is running already (the call is part of one), or budgets are off.
    pub fn start(tool: &str) -> Option<Guard> {
        let (secs, max_cells) = (seconds(), max_cells());
        if !TOOLS.contains(&tool) || (secs == 0.0 && max_cells == 0) || CURRENT.with(|c| c.borrow().is_some()) {
            return None;
        }
        let deadline = if secs == 0.0 { u64::MAX } else { now_ms() + (secs * 1000.0) as u64 };
        let state = Arc::new(State { deadline, over: AtomicBool::new(false), max_cells, held: AtomicUsize::new(0), floor: AtomicUsize::new(0) });
        CURRENT.with(|c| *c.borrow_mut() = Some(state));
        Some(Guard { before: None })
    }

    /// No budget until the guard is dropped (work already accepted, which must finish).
    pub fn pause() -> Guard {
        Guard { before: CURRENT.with(|c| c.borrow_mut().take()) }
    }

    /// This thread's budget, for work it hands to other threads.
    #[derive(Clone)]
    pub struct Handle(Option<Arc<State>>);

    pub fn handle() -> Handle {
        Handle(CURRENT.with(|c| c.borrow().clone()))
    }

    impl Handle {
        /// Past the deadline (checked now, and remembered).
        pub fn over(&self) -> bool {
            let Some(s) = &self.0 else { return false };
            if s.over.load(Relaxed) {
                return true;
            }
            if now_ms() >= s.deadline {
                s.over.store(true, Relaxed);
                return true;
            }
            false
        }

        /// Whether work was stopped for the budget (without looking at the clock).
        pub fn exceeded(&self) -> bool {
            self.0.as_ref().is_some_and(|s| s.over.load(Relaxed) && s.held.load(Relaxed) == 0)
        }

        /// The sandbox a write starts on holds `cells` changed cells: the write may go up to
        /// them, if more than the limit (a refresh can take a sandbox past it; its next write is
        /// refused only if it adds more).
        pub fn starting_from(&self, cells: usize) {
            if let Some(s) = &self.0 {
                s.floor.store(cells, Relaxed);
            }
        }

        /// A sandbox holding `cells` changed cells is over this call's limit (remembered).
        pub fn too_many(&self, cells: usize) -> bool {
            let Some(s) = &self.0 else { return false };
            if s.max_cells == 0 || cells <= s.max_cells.max(s.floor.load(Relaxed)) {
                return false;
            }
            s.held.store(cells, Relaxed);
            s.over.store(true, Relaxed);
            true
        }

        /// (cells held, limit) if work was stopped for the sandbox's cell limit.
        pub fn too_big(&self) -> Option<(usize, usize)> {
            self.0.as_ref().and_then(|s| Some((s.held.load(Relaxed), s.max_cells)).filter(|x| x.0 > 0))
        }
    }

    /// This thread's call is past its deadline (checked now, and remembered).
    pub fn over() -> bool {
        handle().over()
    }

    /// Whether this thread's call was stopped for the budget (without looking at the clock).
    pub fn exceeded() -> bool {
        handle().exceeded()
    }

    /// (cells held, limit) if this thread's call was stopped for the sandbox's cell limit.
    pub fn too_big() -> Option<(usize, usize)> {
        handle().too_big()
    }
}

/// The error for a refused write: over the budget or the sandbox's cell limit, or a rule
/// result too large.
fn refused() -> String {
    if budget::too_big().is_some() {
        SANDBOX_TOO_LARGE
    } else if budget::exceeded() {
        OVER_BUDGET
    } else {
        RULE_TOO_LARGE
    }
    .to_string()
}

/// The changed cells a sandbox holds, over all cubes.
fn held_cells<K: Key>(ov: &Overlay<K>) -> usize {
    ov.cells.iter().map(|m| m.len()).sum()
}

/// Can a view stored at `levels` answer every total of this shape?
fn covers(levels: &[Level], shape: &[Level]) -> bool {
    levels.iter().zip(shape).all(|(l, s)| match (l, s) {
        (Level::Leaf, _) => true,
        (Level::Depth(h, d), Level::Depth(sh, sd)) => h == sh && sd <= d,
        (Level::Depth(..), Level::Leaf) => false,
    })
}

/// The dimensions a cube's leaf store chunks on: those cross-cube rule references match on.
fn chunk_positions(model: &Model, ci: usize) -> Vec<usize> {
    let mut chunk_pos: Vec<usize> = model.cubes[ci]
        .rules
        .iter()
        .flat_map(|r| r.refs.iter().filter(|f| !f.same_cube).flat_map(|f| f.shared.iter().map(|s| s.1)))
        .collect();
    chunk_pos.sort();
    chunk_pos.dedup();
    chunk_pos
}

impl<K: Key> Engine<K> {
    /// Security step 4b: the level (0 none, 1 read, 2 write) rights rule k of cube ci gives at
    /// a cell, from this engine's committed cells (rights_rules.py LEVEL_OF_CODE; anything that is
    /// not a right's code, as an empty result, is write).
    pub(crate) fn rights_level(&self, ci: usize, k: usize, coord: &[u32]) -> u8 {
        let ri = self.model.cubes[ci].rules.len() + k;
        let is_leaf = self.model.is_leaf_coord(ci, coord);
        match self.eval(None, ci, ri, &self.model.rule(ci, ri).expr, coord, is_leaf) {
            Some(q) if q.d == 1 => match q.n {
                1 => 0,
                2 => 1,
                _ => 2,
            },
            _ => 2,
        }
    }

    // ----- loading and bulk build ------------------------------------------------------
    /// Load a directory's cubes, with input cells set on top of each cube's data file before anything is built
    /// (`overrides[cube]`, later entries win, 0 clears): commits replayed from the log.
    /// With no directory, the cubes start empty and hold only `overrides` (a sandbox's own
    /// engine, stage plan 8a.3).
    pub fn load_with(dir: Option<&Path>, model: Model, overrides: &[Vec<(Vec<u32>, i64)>]) -> Result<Engine<K>, String> {
        Self::load_inner(dir, model, overrides, None, Vec::new(), None, Vec::new(), false, false, None)
    }

    /// As `load_with`, with no rule worked out yet: `give_texts` gives the engine the text cells
    /// its rules read and then works every rule out once (docs/texts-before-rules.md). Worked out
    /// before the text cells, the rules that read text would be worked out twice, the second time
    /// adding up totals by scanning every stored cell (niisa-sales: 35 s of a 49 s start).
    pub fn load_waiting(dir: Option<&Path>, model: Model, overrides: &[Vec<(Vec<u32>, i64)>]) -> Result<Engine<K>, String> {
        // NIISA_TEXTS_AFTER=1: worked out first and given the text cells after, as before (tests
        // compare the two).
        let after = std::env::var("NIISA_TEXTS_AFTER").is_ok_and(|v| v == "1");
        Self::load_inner(dir, model, overrides, None, Vec::new(), None, Vec::new(), !after, false, None)
    }

    /// An engine for a changed model, derived from the cells this engine's base (or the sandbox
    /// `overlay`) holds (stage plan 8a.5). `remap` moves a coordinate to the new model in place
    /// and gives its new cube (None: the cell is dropped). Each cell is then an input (no rule
    /// calculates it before or after), a rule cell kept (the same rule, `same_rule[cube][rule]`,
    /// still calculates it and is not `dirty`), a clash (a rule now calculates an input), or
    /// dropped (calculated again). Only the dirty rules are calculated. Returns the clashes,
    /// as (new cube, coordinate, rule), instead of an engine when there are any.
    ///
    /// Views are taken from this engine instead of filled again where nothing they sum can have
    /// changed: the old cube's cells all keep their coordinates (`keeps_ids[old cube]` names its
    /// new cube when they do), none is dropped (so a rule calculated again had no cells there
    /// before), the sandbox has no cells of its own there, the keys pack the same way, and the
    /// view's definition is the same. Cells the dirty rules calculate are pushed into them.
    #[allow(clippy::too_many_arguments)]
    pub fn derive(&self, overlay: Option<u32>, model: Model, remap: &(dyn Fn(usize, &mut [u32]) -> Option<usize> + Sync),
                  same_rule: &[Vec<Option<usize>>], dirty: &[Vec<bool>], keeps_ids: &[Option<usize>], same_values: bool,
                  prep: Option<&dyn Fn(&mut Engine<K>)>)
                  -> Result<Result<Engine<K>, (Vec<(usize, Vec<u32>, usize)>, Model)>, String> {
        let guard = match overlay {
            Some(id) => Some(self.overlays.get(&id).ok_or_else(|| format!("no sandbox {id}"))?.lock()),
            None => None,
        };
        let ov = guard.as_deref();
        let mut packers = Vec::new();
        for cube in &model.cubes {
            let sizes: Vec<usize> = cube.dims.iter().map(|&d| model.dims[d].n()).collect();
            let packer = Packer::new(&sizes);
            if packer.bits > K::BITS {
                return Err(format!("cube {} needs {} key bits", cube.name, packer.bits));
            }
            packers.push(packer);
        }
        let t_classify = Instant::now();
        let mut cells: Vec<(Vec<(K, i64)>, Vec<(K, i64)>)> = (0..model.cubes.len()).map(|_| (Vec::new(), Vec::new())).collect();
        // Dec 11: a cube whose every cell stays an input or a kept rule cell at the same key, in a
        // store laid out the same, is copied as it is (`given`) instead of each cell classified
        // into lists and filled into a new store (7 s of an element added at full size, 87M
        // cells). NIISA_NO_LEAF_COPY=1 takes the lists; NIISA_CHECK_LEAF_COPY=1 compares the two.
        let mut given: Vec<Option<(LeafStore<K>, Vec<K>)>> = (0..model.cubes.len()).map(|_| None).collect();
        let mut clean: Vec<bool> = vec![false; model.cubes.len()];
        let no_copy = std::env::var("NIISA_NO_LEAF_COPY").is_ok_and(|v| v == "1");
        let check_copy = std::env::var("NIISA_CHECK_LEAF_COPY").is_ok_and(|v| v == "1");
        let targets = |to: usize| keeps_ids.iter().filter(|t| **t == Some(to)).count();
        let mut clashes: Vec<(usize, Vec<u32>, usize)> = Vec::new();
        let mut reuse: Vec<Reuse<'_, K>> = (0..model.cubes.len()).map(|_| Reuse::default()).collect();
        // NIISA_NO_VIEW_REUSE=1 fills every view again (for comparison, and as a way back).
        let no_reuse = std::env::var("NIISA_NO_VIEW_REUSE").is_ok_and(|v| v == "1");
        for ci in 0..self.model.cubes.len() {
            let cs = &self.cubes[ci];
            // Whether this cube's views can move over (see above); the cell count is checked
            // once the cells are classified.
            let reusable_to = keeps_ids.get(ci).copied().flatten().filter(|&to| {
                !no_reuse && ov.map_or(true, |o| self.seen(o, ci).is_empty())
                    && packers[to].shifts == cs.packer.shifts
            });
            let before = reusable_to.map(|to| cells[to].0.len() + cells[to].1.len());
            let n = self.model.ndims(ci);
            // 0 input, 1 kept, 2 clash (with the rule), else dropped
            let classify = |k: K, v: i64| -> Option<(usize, u8, K, i64, usize)> {
                let mut c = [0u32; MAXD];
                k.unpack(&cs.packer, &mut c[..n]);
                let was = self.model.winning(ci, &c[..n], true);
                let to = remap(ci, &mut c)?;
                let m = model.ndims(to); // restructure_cube add: the new cube may have more dimensions
                let now = model.winning(to, &c[..m], true);
                let nk = K::pack(&packers[to], &c[..m]);
                match (was, now) {
                    (None, None) => Some((to, 0, nk, v, 0)),
                    (None, Some(ri)) => Some((to, 2, nk, v, ri)),
                    // The same rule (a second guard: dirty_rules already recalculates a rule that
                    // could now win cells another rule held).
                    (Some(r0), Some(ri)) if !dirty[to][ri] && model.cubes[to].rules[ri].materialise && same_rule[ci][r0] == Some(ri) =>
                        Some((to, 1, nk, v, 0)),
                    _ => None,
                }
            };
            let seen = ov.map(|o| self.seen(o, ci));
            if let Some(to) = keeps_ids.get(ci).copied().flatten().filter(|&to| {
                !no_copy && targets(to) == 1 && cells[to].0.is_empty() && cells[to].1.is_empty() && given[to].is_none()
                    && packers[to].shifts == cs.packer.shifts && packers[to].masks == cs.packer.masks
                    && LeafStore::<K>::new(&packers[to], &model.cubes[to].dims.iter().map(|&d| model.dims[d].n()).collect::<Vec<_>>(), chunk_positions(&model, to))
                        .is_ok_and(|probe| cs.leaf.same_layout(&probe))
            }) {
                let stays = |k: K, v: i64| matches!(classify(k, v), Some((t, 0 | 1, nk, _, _)) if t == to && nk == k);
                let t_stay = Instant::now();
                let all_stay = cs.leaf.par_iter().all(|(k, v)| stays(k, v))
                    && seen.as_ref().is_none_or(|s| s.iter().all(|(k, v)| v.is_none_or(|v| stays(k, v))));
                crate::structure::phase("derive classify: every cell stays", t_stay);
                if all_stay {
                    let t_clone = Instant::now();
                    let mut leaf = cs.leaf.clone();
                    crate::structure::phase("derive classify: store cloned", t_clone);
                    if let Some(s) = seen.as_ref().filter(|s| !s.is_empty()) {
                        leaf.apply_batch(s.iter().collect());
                    }
                    if check_copy {
                        let mut copied: Vec<(K, i64)> = leaf.par_iter().collect();
                        let mut listed: Vec<(K, i64)> = cs.leaf.par_iter()
                            .filter(|(k, _)| seen.as_ref().is_none_or(|s| !s.contains_key(k)))
                            .filter_map(|(k, v)| classify(k, v).map(|x| (x.2, x.3))).collect();
                        if let Some(s) = &seen {
                            listed.extend(s.iter().filter_map(|(k, v)| v.and_then(|v| classify(k, v)).map(|x| (x.2, x.3))));
                        }
                        copied.par_sort_unstable();
                        listed.par_sort_unstable();
                        assert!(copied == listed, "cube {}: the copied store differs from the cells classified ({} against {})",
                                self.model.cubes[ci].name, copied.len(), listed.len());
                    }
                    if reusable_to == Some(to) {
                        reuse[to].offered = cs.views.iter().collect(); // every cell arrived
                    }
                    clean[to] = to == ci && seen.as_ref().is_none_or(|s| s.is_empty());
                    given[to] = Some((leaf, cs.input_sample.clone()));
                    continue;
                }
            }
            // Each thread sorts its cells straight into inputs, kept rule cells and clashes, per
            // target cube; the pieces then move into vectors of the exact size. (Dec 6: one list
            // of (cube, class, key, value, rule) for every cell, then pushes into growing
            // vectors, held about 6 GB more at full size, 87M cells, and peaked 6 GB above that.)
            let put = |mut acc: Sorted<K>, (to, class, k, v, ri): (usize, u8, K, i64, usize)| {
                let i = acc.iter().position(|a| a.0 == to).unwrap_or_else(|| {
                    acc.push((to, Vec::new(), Vec::new(), Vec::new()));
                    acc.len() - 1
                });
                match class {
                    0 => acc[i].1.push((k, v)),
                    1 => acc[i].2.push((k, v)),
                    _ => acc[i].3.push((k, ri)),
                }
                acc
            };
            let mut parts: Vec<Sorted<K>> = cs.leaf.par_iter()
                .filter(|(k, _)| seen.as_ref().is_none_or(|s| !s.contains_key(k)))
                .filter_map(|(k, v)| classify(k, v))
                .fold(Vec::new, put).collect();
            if let Some(s) = &seen {
                parts.push(s.iter().filter_map(|(k, v)| v.and_then(|v| classify(k, v))).fold(Vec::new(), put));
            }
            let mut grow: Vec<(usize, usize)> = vec![(0, 0); model.cubes.len()];
            for (to, ins, kept, _) in parts.iter().flatten() {
                grow[*to].0 += ins.len();
                grow[*to].1 += kept.len();
            }
            for (to, &(ins, kept)) in grow.iter().enumerate() {
                // Room for the kept cells too: the engine load adds them to the inputs.
                let held = cells[to].1.len();
                cells[to].0.reserve_exact(ins + kept + held);
                cells[to].1.reserve_exact(kept);
            }
            for (to, ins, kept, clash) in parts.into_iter().flatten() {
                cells[to].0.extend(ins);
                cells[to].1.extend(kept);
                for (k, ri) in clash {
                    let mut c = vec![0u32; model.ndims(to)];
                    k.unpack(&packers[to], &mut c);
                    clashes.push((to, c, ri));
                }
            }
            if let (Some(to), Some(before)) = (reusable_to, before) {
                // Every cell arrived (none dropped or clashing): the views sum the same cells.
                if cells[to].0.len() + cells[to].1.len() - before == cs.leaf.len() {
                    reuse[to].offered = cs.views.iter().collect();
                }
            }
        }
        crate::structure::phase("derive classify", t_classify);
        if std::env::var("NIISA_DERIVE_LOG").is_ok_and(|v| v == "1") {
            let copied: Vec<&str> = given.iter().enumerate().filter(|(_, g)| g.is_some()).map(|(to, _)| model.cubes[to].name.as_str()).collect();
            eprintln!("copy: {} of {} cubes copied {:?}", copied.len(), model.cubes.len(), copied);
        }
        if !clashes.is_empty() {
            clashes.sort();
            return Ok(Err((clashes, model))); // the model back: a clash with a rule that stets takes the rebuild
        }
        // The text cells rules read (4b.3a) come from the Api's text store (Api::feed_texts).
        // `same_values`: the caller knows every cell keeps its value (structure.rs replay_ops), so
        // the settled cells carried over need no settling again.
        let settled = same_values && dirty.iter().all(|c| c.iter().all(|&x| !x));
        Self::load_inner(None, model, &[], Some(cells), given, Some(dirty), reuse, false, settled, prep).map(|mut e| {
            e.copied_clean = clean;
            Ok(e)
        })
    }

    /// The same engine with wider keys (stage plan 8a.5: a change made a cube need more key
    /// bits than this engine's keys have). Every stored cell keeps its value, so no rule is
    /// calculated; views are built again, and each sandbox's overlay keeps its cells.
    pub fn widen<K2: Key>(self) -> Result<Engine<K2>, String> {
        let wide = |k: &K| K2::from_u128(k.to_u128());
        let mut cells: Vec<(Vec<(K2, i64)>, Vec<(K2, i64)>)> = Vec::new();
        for ci in 0..self.model.cubes.len() {
            let cs = &self.cubes[ci];
            let n = self.model.ndims(ci);
            let all: Vec<(bool, K2, i64)> = cs.leaf.par_iter().map(|(k, v)| {
                let mut c = [0u32; MAXD];
                k.unpack(&cs.packer, &mut c[..n]);
                (self.model.winning(ci, &c[..n], true).is_none(), wide(&k), v)
            }).collect();
            let (ins, kept): (Vec<_>, Vec<_>) = all.into_iter().partition(|x| x.0);
            cells.push((ins.into_iter().map(|x| (x.1, x.2)).collect(), kept.into_iter().map(|x| (x.1, x.2)).collect()));
        }
        let dirty: Vec<Vec<bool>> = self.model.cubes.iter().map(|c| vec![false; c.rules.len()]).collect();
        let Engine { id, model, overlays, next_overlay, texts, aliases, versions, .. } = self;
        let mut out = Engine::<K2>::load_inner(None, model, &[], Some(cells), Vec::new(), Some(&dirty), Vec::new(), false, false, None)?;
        out.id = id; // the same history, its pins included
        out.texts = texts; // the rule cells reading them are kept as they were
        out.aliases = aliases;
        let next_overlay = next_overlay.into_inner();
        out.next_overlay = next_overlay.into();
        out.versions = versions.rekey(wide);
        let mut ids: Vec<u32> = overlays.keys().copied().collect();
        ids.sort_unstable();
        let mut overlays = overlays;
        out.steps = out.versions.pinned().into_iter().map(|v| (v, out.empty_steps())).collect();
        for id in ids {
            let ov = owned(overlays.remove(&id).unwrap());
            out.create_overlay_with(id, ov.version); // its pin moved over with the history
            let mut target = out.overlays[&id].lock();
            for (ci, map) in ov.cells.into_iter().enumerate() {
                target.cells[ci] = map.iter().map(|(k, v)| (wide(k), *v)).collect();
            }
            target.texts = ov.texts;
        }
        let n = out.next_overlay.get_mut();
        *n = (*n).max(next_overlay);
        for ci in 0..out.cubes.len() {
            out.resync_overlays(ci);
        }
        Ok(out)
    }

    /// Dec 9: whether every input an input companion holds (4b.2c: the inputs under a rule that
    /// stets) is still under a rule that stets in `new`, at its cell there, with the same
    /// companion: then the derive moves the companions over as they are, as a rebuild would route
    /// them, even when rules that stet are calculated again (an element added to a dimension of
    /// their cube widens their area: the sales model's currency rules, a rebuild of 87M cells
    /// each time). Inputs newly under such a rule show as clashes in `derive`.
    pub fn companions_stay(&self, overlay: Option<u32>, new: &Model, remap: &(dyn Fn(usize, &mut [u32]) -> Option<usize> + Sync)) -> bool {
        let guard = self.overlay_of(overlay);
        let ov = guard.as_deref();
        (0..self.model.cubes.len()).filter(|&ci| self.model.cubes[ci].held_of.is_some()).all(|ci| {
            let cs = &self.cubes[ci];
            let n = self.model.ndims(ci);
            let stays = |k: &K| {
                let mut c = [0u32; MAXD];
                k.unpack(&cs.packer, &mut c[..n]);
                let Some(to) = remap(ci, &mut c) else { return true }; // dropped: what reads it is calculated again
                let Some(main) = new.cubes[to].held_of else { return false };
                if new.cubes[main].held != Some(to) {
                    return false;
                }
                let m = new.ndims(to);
                new.winning(main, &c[..m], true).is_some_and(|ri| new.cubes[main].rules[ri].stet_ref.is_some())
            };
            cs.leaf.par_iter().all(|(k, _)| stays(&k)) && ov.is_none_or(|o| self.seen(o, ci).iter().all(|(k, v)| v.is_none() || stays(&k)))
        })
    }

    /// Whether any cell this engine's base (or `overlay`) holds in each cube has nowhere to go
    /// under `remap` (8a.5: what reads that cube is calculated again).
    pub fn drops(&self, overlay: Option<u32>, remap: &(dyn Fn(usize, &mut [u32]) -> Option<usize> + Sync)) -> Vec<bool> {
        let guard = self.overlay_of(overlay);
        let ov = guard.as_deref();
        (0..self.model.cubes.len()).map(|ci| {
            let cs = &self.cubes[ci];
            let n = self.model.ndims(ci);
            let gone = |k: &K| {
                let mut c = [0u32; MAXD];
                k.unpack(&cs.packer, &mut c[..n]);
                remap(ci, &mut c).is_none()
            };
            cs.leaf.par_iter().any(|(k, _)| gone(&k)) || ov.is_some_and(|o| self.seen(o, ci).iter().any(|(k, v)| v.is_some() && gone(&k)))
        }).collect()
    }

    /// `packed`: per cube, inputs and kept rule cells already packed with this model's keys.
    #[allow(clippy::too_many_arguments)]
    /// `given`: per cube, a store (and its input sample) taken as it is, the packed cells added.
    fn load_inner(dir: Option<&Path>, model: Model, overrides: &[Vec<(Vec<u32>, i64)>], packed: Option<Vec<(Vec<(K, i64)>, Vec<(K, i64)>)>>,
                  mut given: Vec<Option<(LeafStore<K>, Vec<K>)>>, dirty: Option<&[Vec<bool>]>, reuse: Vec<Reuse<'_, K>>, wait: bool, settled: bool,
                  prep: Option<&dyn Fn(&mut Engine<K>)>)
                  -> Result<Engine<K>, String> {
        let mut cubes = Vec::new();
        let mut log = Vec::new();
        let t0 = Instant::now();
        let mut packed = packed.map(|p| p.into_iter());
        // Inputs under a rule that stets go to the cube's companion (4b.2c): a data file and
        // the commit log hold them under the cube itself. The companion comes later in order.
        let mut diverted: Vec<Vec<(Vec<u32>, i64)>> = vec![Vec::new(); model.cubes.len()];
        let held_at = |ci: usize, c: &[u32]| -> Option<usize> {
            let hc = model.cubes[ci].held?;
            if !model.is_leaf_coord(ci, c) {
                return None;
            }
            model.winning(ci, c, true).filter(|&ri| model.cubes[ci].rules[ri].stet_ref.is_some()).map(|_| hc)
        };
        let upto = dir.map_or(0, crate::segments::confirmed); // segments that count (segments.rs)
        for (ci, cube) in model.cubes.iter().enumerate() {
            let sizes: Vec<usize> = cube.dims.iter().map(|&d| model.dims[d].n()).collect();
            let packer = Packer::new(&sizes);
            if packer.bits > K::BITS {
                return Err(format!("cube {} needs {} key bits", cube.name, packer.bits));
            }
            if let Some(d) = dir {
                crate::load::verify_cube(d, &model, ci, upto)?;
            }
            let mut leaf = LeafStore::<K>::new(&packer, &sizes, chunk_positions(&model, ci)).map_err(|e| format!("cube {}: {e}", cube.name))?;
            let mut sample = Vec::new();
            if let Some((store, kept_sample)) = given.get_mut(ci).and_then(Option::take) {
                // Dec 11: a derived engine's cube whose cells all stay where they were: the old
                // store, copied (`Engine::derive`).
                leaf = store;
                sample = kept_sample;
            }
            // Item 5 (Dec 13): an empty store filled from its base and segments streamed in key
            // order (load::stream_cube), each chunk's columns sized by a counting pass and then
            // appended to (`push_sorted`). Read whole and inserted a cell at a time (the base,
            // then the segments as a list), a start peaked at two to three times the store (400M
            // cells: 15.7 GB, 6.3 GB once open). NIISA_START_INSERT=1: as before.
            let mut streamed = false;
            if let Some(d) = dir.filter(|_| leaf.is_empty() && !std::env::var("NIISA_START_INSERT").is_ok_and(|v| v == "1")) {
                let n = cube.dims.len();
                let wide = Packer::new(&sizes); // the files' keys: u128, laid out as K's
                let mut kc = [0u32; MAXD];
                let mut counts = vec![0usize; leaf.chunk_slots()];
                let mut total = 0usize;
                // One chunk (a cube no other cube's rules read by a shared dimension): the
                // files' rows bound its cells, so no counting pass.
                let ok = if counts.len() == 1 {
                    total = crate::load::cube_rows(d, &model, ci, upto)?;
                    counts[0] = total;
                    true
                } else {
                    crate::load::stream_cube(d, &model, ci, &wide, upto, |k, _| {
                        k.unpack(&wide, &mut kc[..n]);
                        if held_at(ci, &kc[..n]).is_none() {
                            counts[leaf.chunk_id(K::from_u128(k))] += 1;
                        }
                        total += 1;
                        Ok(())
                    })?
                };
                if ok {
                    leaf.reserve_sorted(&counts);
                    let marks: Vec<usize> = diverted.iter().map(Vec::len).collect();
                    let stride = (total / 100_000).max(1);
                    let mut r = 0usize;
                    let ok = crate::load::stream_cube(d, &model, ci, &wide, upto, |k, v| {
                        k.unpack(&wide, &mut kc[..n]);
                        let at = r;
                        r += 1;
                        if let Some(hc) = held_at(ci, &kc[..n]) {
                            diverted[hc].push((kc[..n].to_vec(), v));
                            return Ok(());
                        }
                        let key = K::from_u128(k);
                        if !leaf.push_sorted(key, v) {
                            return Err(format!("cube {}: its files changed while they were read", cube.name));
                        }
                        if ((at as u64).wrapping_mul(0x9E37_79B9_7F4A_7C15) >> 40) % stride as u64 == 0 {
                            sample.push(key);
                        }
                        Ok(())
                    })?;
                    if !ok {
                        // Only without the counting pass can this be the first to find a file
                        // that cannot be streamed: start again as before.
                        if counts.len() != 1 {
                            return Err(format!("cube {}: its files changed while they were read", cube.name));
                        }
                        leaf = LeafStore::<K>::new(&packer, &sizes, chunk_positions(&model, ci)).map_err(|e| format!("cube {}: {e}", cube.name))?;
                        sample.clear();
                        diverted.iter_mut().zip(&marks).for_each(|(d, &m)| d.truncate(m));
                    } else {
                        leaf.finish_sorted();
                        streamed = true;
                    }
                }
            }
            let path = dir.map(|d| d.join(format!("{}.bin", model.file_stem(ci)))).unwrap_or_default();
            if !streamed && dir.is_some() && path.exists() {
                // Item 5 (Dec 13): read a chunk of rows at a time, not the whole file (at 230M
                // cells the file's 6.4 GB in memory beside the store peaked a start at 14 GB).
                let mut head = [0u8; 32];
                let got = {
                    let mut f = std::fs::File::open(&path).map_err(|e| e.to_string())?;
                    let mut n = 0;
                    while n < head.len() {
                        match f.read(&mut head[n..]).map_err(|e| e.to_string())? {
                            0 => break,
                            m => n += m,
                        }
                    }
                    n
                };
                // MOLAPCU2: each value at its own cell's scale. MOLAPCUB (older exports): every
                // value at the cube's scale, converted here.
                // MOLAPCU3: MOLAPCU2 with the last segment it holds (segments.rs).
                let per_cell = match head.get(..8).filter(|_| got >= 24) {
                    Some(b"MOLAPCU2" | b"MOLAPCU3") => true,
                    Some(b"MOLAPCUB") => false,
                    _ => return Err(format!("{} is not an engine data file", path.display())),
                };
                let (nd, rows, scale, at0, through) = if per_cell {
                    let h = crate::load::file_header(&path)?;
                    (h.nd, h.rows, h.scale, h.at, h.through)
                } else {
                    (u32::from_le_bytes(head[8..12].try_into().unwrap()) as usize, u64::from_le_bytes(head[12..20].try_into().unwrap()) as usize,
                     u32::from_le_bytes(head[20..24].try_into().unwrap()), 24, 0)
                };
                // Dec 6: a base written before a reshape of its cube is read through it.
                let steps = crate::load::file_steps(&model, ci, through, nd, &path)?;
                if !per_cell && scale != cube.scale {
                    return Err(format!("{}: header does not match the model", path.display()));
                }
                let n_now = cube.dims.len();
                let mut chunks = crate::load::Chunks::open(&path, at0, nd, rows)?;
                let mut r = 0usize;
                let stride = (rows / 100_000).max(1);
                let mut c = [0u32; MAXD];
                while chunks.next()? {
                  for (row, &v0) in chunks.coords.chunks_exact(nd).zip(&chunks.vals) {
                    let r_at = r;
                    r += 1;
                    c[..nd].copy_from_slice(row);
                    let mut v = v0;
                    if v == 0 {
                        continue;
                    }
                    if !steps.is_empty() {
                        let Some(t) = crate::structure::reshape_forward(&steps, &c[..nd]) else { continue };
                        c[..n_now].copy_from_slice(&t);
                    }
                    let nd = n_now;
                    if !per_cell {
                        let f = 10i64.pow(scale - model.store_scale(ci, &c[..nd]));
                        if v % f != 0 {
                            return Err(format!("{}: {} has more decimals than its type", path.display(), model.names(ci, &c[..nd])));
                        }
                        v /= f;
                    }
                    if let Some(hc) = held_at(ci, &c[..nd]) {
                        diverted[hc].push((c[..nd].to_vec(), v));
                        continue;
                    }
                    let k = K::pack(&packer, &c[..nd]);
                    if leaf.insert(k, v).is_some() {
                        return Err(format!("{}: duplicate cell {}", path.display(), model.names(ci, &c[..nd])));
                    }
                    if ((r_at as u64).wrapping_mul(0x9E37_79B9_7F4A_7C15) >> 40) % stride as u64 == 0 {
                        sample.push(k);
                    }
                  }
                }
            }
            // The cube's segments after its base (segments.rs), in order, a 0 clearing a cell.
            if let Some(d) = dir.filter(|_| !streamed) {
                let nd = cube.dims.len();
                let (coords, values) = crate::load::segment_cells(d, &model, ci, upto)?;
                let stride = (values.len() / 100_000).max(1); // a sample, as of the base's rows
                for (n, (c, &v)) in coords.chunks_exact(nd).zip(&values).enumerate() {
                    if c.iter().enumerate().any(|(p, &x)| x as usize >= sizes[p]) {
                        return Err(format!("a segment of cube {} names a cell outside it", cube.name));
                    }
                    if let Some(hc) = held_at(ci, c) {
                        diverted[hc].push((c.to_vec(), v));
                        continue;
                    }
                    let k = K::pack(&packer, c);
                    if v == 0 {
                        leaf.remove(&k);
                    } else if leaf.insert(k, v).is_none() {
                        if n % stride == 0 {
                            sample.push(k);
                        }
                    }
                }
            }
            let mine = std::mem::take(&mut diverted[ci]);
            let routed: Vec<&(Vec<u32>, i64)> = overrides.get(ci).map_or(&[][..], |o| &o[..]).iter().filter(|(coord, v)| {
                match held_at(ci, coord) {
                    Some(hc) => {
                        diverted[hc].push((coord.clone(), *v));
                        false
                    }
                    None => true,
                }
            }).collect();
            for (coord, v) in mine.iter().chain(routed) {
                let k = K::pack(&packer, coord);
                if *v == 0 {
                    leaf.remove(&k);
                } else if leaf.insert(k, *v).is_none() {
                    sample.push(k);
                }
            }
            if let Some((mut ins, kept)) = packed.as_mut().and_then(|p| p.next()).filter(|(i, k)| leaf.is_empty() || !i.is_empty() || !k.is_empty()) {
                let stride = (ins.len() / 100_000).max(1);
                sample.extend(ins.iter().step_by(stride).map(|(k, _)| *k));
                ins.extend(kept);
                leaf.fill(ins);
            }
            cubes.push(CubeState {
                packer,
                leaf,
                views: Vec::new(),
                rule_views: FxHashMap::default(),
                input_sample: sample,
                reads: ReadStats::default(),
                base_changes: 0,
                changes_seen: 0.0,
                misses_seen: FxHashMap::default(),
                known_cells: FxHashMap::default(),
                counted_cells: FxHashMap::default(),
                pending: Vec::new(),
            });
        }
        log.push(("load inputs".to_string(), t0.elapsed().as_secs_f64()));
        let mut refs_into = vec![Vec::new(); model.cubes.len()];
        for (ci, cube) in model.cubes.iter().enumerate() {
            for (ri, rule) in cube.rules.iter().enumerate() {
                for (fi, rf) in rule.refs.iter().enumerate() {
                    refs_into[rf.cube].push((ci, ri, fi, rule.atom[fi]));
                }
            }
        }
        let mut reads_text = vec![false; model.cubes.len()];
        for cube in &model.cubes {
            for rule in &cube.rules {
                for rf in rule.refs.iter().filter(|r| r.text) {
                    reads_text[rf.cube] = true;
                }
            }
        }
        let names = model.dims.iter().map(|d| d.names.iter().enumerate().map(|(i, n)| (crate::meta::normalise(n), i as u32)).collect()).collect();
        let n_dims = model.dims.len();
        let n_cubes = model.cubes.len();
        let mut engine = Engine {
            id: ENGINE_IDS.fetch_add(1, Ordering::Relaxed),
            worked: if wait { Worked::Waiting } else { Worked::Ready },
            model,
            cubes,
            refs_into,
            epoch: 0,
            cache: Mutex::new(FxHashMap::default()),
            cache_hits: AtomicU64::new(0),
            build_log: log,
            policy: AdaptPolicy::default(),
            overlays: crate::append::OvMap::new(),
            next_overlay: std::sync::atomic::AtomicU32::new(1),
            versions: crate::versions::Versions::new(n_cubes),
            steps: BTreeMap::new(),
            old_pins: std::env::var("NIISA_OLD_PINS").is_ok_and(|v| v == "1"),
            overflow: None,
            total_memo: None,
            abortable: false,
            texts: vec![FxHashMap::default(); n_cubes],
            reads_text,
            carried: settled,
            kept_values: settled,
            rules_changed: None,
            copied_clean: Vec::new(),
            cells_as_base: None,
            names,
            aliases: vec![FxHashMap::default(); n_dims],
        };
        crate::structure::phase("engine load", t0);
        let prepped = prep.is_some() && !wait;
        if let Some(prep) = prep {
            // Dec 8: its text cells (and aliases) before any rule is worked out, so the rules it
            // calculates read them the first time (text cells drive the rule cells they make
            // while it works, as give_texts' build); the feed that follows takes them quietly
            prep(&mut engine);
            engine.carried = true;
        }
        if wait {
            return Ok(engine); // worked out by give_texts
        }
        if prepped {
            engine.worked = Worked::Working;
        }
        let t = Instant::now();
        engine.build(dirty, reuse);
        crate::structure::phase("engine build", t);
        if budget::exceeded() {
            return Err(OVER_BUDGET.into()); // a new engine: dropped, nothing changed
        }
        let mut engine = engine;
        let done = |mut e: Engine<K>| -> Result<Engine<K>, String> {
            e.worked = Worked::Ready;
            Ok(e)
        };
        if settled {
            // Dec 6: settling propagated from every stored cell again (6 s at 1.4M cells) to
            // change nothing.
            return done(engine);
        }
        // Dec 8: a derived engine (`dirty` given) took every other rule's cells over settled; the
        // build worked out the dirty ones once each in rank order, which is final unless one of
        // them walks a chain along prev()/next() (every rule reading a changed one is dirty too,
        // structure.rs dirty_rules). Settling propagated from every stored cell to change nothing
        // (7 s of a rule delete at 1.37M cells).
        if let Some(d) = dirty {
            let chained = engine.model.cubes.iter().enumerate().any(|(ci, cube)| cube.rules.iter().enumerate().any(|(ri, r)| {
                d.get(ci).and_then(|x| x.get(ri)).copied().unwrap_or(true) && Self::walks_chain(r)
            }));
            if !chained {
                return done(engine);
            }
        }
        engine.abortable = true;
        engine.settle()?;
        engine.abortable = false;
        done(engine)
    }

    /// Dec 8: text cells set before its rules are worked out (load_inner's prep): kept, nothing
    /// calculated from them (the build does that).
    pub fn preload_texts(&mut self, writes: Vec<(usize, Vec<u32>, Option<u32>)>) {
        for (c, coord, v) in writes {
            if let (true, Some(t)) = (self.reads_text.get(c).copied().unwrap_or(false), v) {
                self.texts[c].insert(coord, t);
            }
        }
    }

    /// The text cells its rules read, given to a new engine: a waiting one (`load_waiting`) keeps
    /// them as they are and then works out every rule once, the text cells driving the rule cells
    /// they make; any other takes them as a write (`write_texts`).
    pub fn give_texts(&mut self, writes: Vec<(usize, Vec<u32>, Option<u32>)>) -> Result<PropStats, String> {
        if std::mem::take(&mut self.carried) {
            // Dec 6: given as a write, every text cell set off every rule cell reading it again
            // (4.5 s of a 1.4M-cell model's add_dimension), to the values it came over with.
            for (c, coord, v) in writes {
                if let (true, Some(t)) = (self.reads_text.get(c).copied().unwrap_or(false), v) {
                    self.texts[c].insert(coord, t);
                }
            }
            return Ok(PropStats::default());
        }
        if self.worked != Worked::Waiting {
            return self.write_texts(None, writes);
        }
        for (c, coord, v) in writes {
            if let (true, Some(t)) = (self.reads_text.get(c).copied().unwrap_or(false), v) {
                self.texts[c].insert(coord, t);
            }
        }
        self.worked = Worked::Working;
        let t = Instant::now();
        self.build(None, Vec::new());
        crate::structure::phase("engine build", t);
        if budget::exceeded() {
            return Err(OVER_BUDGET.into());
        }
        self.abortable = true;
        let mut lap = crate::startup::Lap::start();
        let r = self.settle();
        lap.phase("settle rules that roll forward");
        self.abortable = false;
        r?;
        self.worked = Worked::Ready;
        Ok(PropStats::default())
    }

    /// Rules that read each other along prev() or next() (4b.4) are calculated once each by
    /// `build`, in rank order, so a chain sees stale cells. Propagating from every stored cell
    /// then runs it to the end, month by month, as writes do. Only models with such rules.
    /// A rule that reads along prev() or next() (4b.4).
    fn walks_chain(r: &crate::model::Rule) -> bool {
        r.refs.iter().any(|f| f.lookups.iter().any(|l| matches!(l.1, Expr::Parent(_, _, Some(_)))))
    }

    fn settle(&mut self) -> Result<(), String> {
        let recursive = self.model.cubes.iter().any(|cube| cube.rules.iter().any(Self::walks_chain));
        if !recursive {
            return Ok(());
        }
        let t = Instant::now();
        let changed: Vec<(usize, K)> = (0..self.cubes.len()).flat_map(|ci| self.cubes[ci].leaf.par_iter().map(|(k, _)| (ci, k)).collect::<Vec<_>>()).collect();
        let mut stats = PropStats::default();
        self.propagate(None, changed, &mut stats).map_err(|_| refused())?;
        crate::structure::phase("settle recursive rules", t);
        if std::env::var("NIISA_DERIVE_LOG").is_ok_and(|v| v == "1") {
            eprintln!("settle stats: {:?}", stats);
        }
        Ok(())
    }

    /// Rule views for every rule, the rules calculated (all, or those `dirty` marks) in rank
    /// order, then the report views.
    /// `reuse`: per cube, views of the engine this one is derived from whose data can be taken
    /// over (see `derive`).
    fn build(&mut self, dirty: Option<&[Vec<bool>]>, mut reuse: Vec<Reuse<'_, K>>) {
        reuse.resize_with(self.cubes.len(), Reuse::default);
        let offered: usize = reuse.iter().map(|r| r.offered.len()).sum();
        let mut reused = 0usize;
        let mut order: Vec<(usize, usize, usize)> = Vec::new();
        for (ci, cube) in self.model.cubes.iter().enumerate() {
            for (ri, rule) in cube.rules.iter().enumerate() {
                if rule.materialise {
                    order.push((rule.rank, ci, ri));
                }
            }
        }
        order.sort();
        let mut lap = crate::startup::Lap::start();
        for (_, ci, ri) in order {
            if budget::exceeded() {
                break; // the engine is dropped (load_inner)
            }
            let t = Instant::now();
            let timed = crate::startup::Lap::start();
            reused += self.make_rule_views(ci, ri, &mut reuse[ci]);
            if dirty.is_some_and(|d| !d[ci][ri]) {
                continue;
            }
            let n = self.populate_rule(ci, ri, &mut reuse[ci]);
            let name = self.model.rule(ci, ri).name.clone();
            timed.rule(&self.model.cubes[ci].name, &name, n);
            self.build_log.push((format!("rule {} ({} cells)", name, n), t.elapsed().as_secs_f64()));
        }
        lap.phase("rules");
        let t = Instant::now();
        for cs in &mut self.cubes {
            cs.leaf.compact();
        }
        self.build_log.push(("compact leaf store".to_string(), t.elapsed().as_secs_f64()));
        lap.phase("compact");
        let t = Instant::now();
        for ci in 0..self.cubes.len() {
            let n = self.model.ndims(ci);
            let defs: Vec<(String, Vec<Level>)> = self.model.cubes[ci].views.iter().map(|v| (v.name.clone(), v.levels.clone())).collect();
            for (name, levels) in defs {
                let mut view = View::new(&self.model, ci, name, true, levels, vec![None; n]);
                if view.scale_spread() > MAX_SCALE_SPREAD {
                    self.build_log.push((format!("view {} skipped: mixes scales {} to {}", view.name, view.min_scale, view.scale), 0.0));
                    continue;
                }
                reused += view.fill_or_reuse(&self.cubes[ci].packer, &self.cubes[ci].leaf, n, &mut reuse[ci]) as usize;
                self.cubes[ci].views.push(view);
            }
        }
        self.build_log.push(("report views".to_string(), t.elapsed().as_secs_f64()));
        lap.phase("report views");
        if reused > 0 {
            self.build_log.push((format!("views reused: {reused}"), 0.0));
        }
        if std::env::var("NIISA_DERIVE_LOG").is_ok_and(|v| v == "1") {
            eprintln!("derive: {reused} views reused ({offered} offered)");
        }
        self.reset_usage();
    }

    /// Returns how many were taken from `reuse`.
    fn make_rule_views(&mut self, ci: usize, ri: usize, reuse: &mut Reuse<'_, K>) -> usize {
        let n = self.model.ndims(ci);
        let rule = &self.model.rule(ci, ri);
        let mut made = Vec::new();
        for (fi, rf) in rule.refs.iter().enumerate() {
            if !rf.same_cube || !rf.lookups.is_empty() || rf.text || rf.overrides.iter().all(|&(p, e)| self.model.dim(ci, p).is_leaf[e as usize]) {
                continue;
            }
            // Skip if a ratio rule could claim the total this reference reads.
            let claimed = self.model.cubes[ci].rules.iter().any(|s| {
                s.totals && rf.overrides.iter().all(|&(p, e)| s.target[p].as_ref().map_or(true, |b| b[e as usize]))
            });
            if claimed {
                continue;
            }
            let mut levels = vec![Level::Leaf; n];
            let mut filter: Vec<Option<Vec<bool>>> = (0..n).map(|p| rule.target[p].clone()).collect();
            // A view keyed by the referenced total needs it in a tree-shaped hierarchy; other
            // totals are read the general way.
            if rf.overrides.iter().any(|&(p, e)| {
                let dim = self.model.dim(ci, p);
                !dim.is_leaf[e as usize] && dim.tree_level(e).is_none()
            }) {
                continue;
            }
            for &(p, e) in &rf.overrides {
                let dim = self.model.dim(ci, p);
                filter[p] = Some((0..dim.n() as u32).map(|x| dim.is_leaf[x as usize] && dim.is_under(x, e)).collect());
                if let Some((h, depth)) = dim.tree_level(e).filter(|_| !dim.is_leaf[e as usize]) {
                    levels[p] = Level::Depth(h, depth);
                }
            }
            let name = format!("rule {} ref {}", rule.name, fi);
            made.push((fi, View::<K>::new(&self.model, ci, name, false, levels, filter)));
        }
        let mut reused = 0;
        for (fi, mut view) in made {
            reused += view.fill_or_reuse(&self.cubes[ci].packer, &self.cubes[ci].leaf, n, reuse) as usize;
            let idx = self.cubes[ci].views.len();
            self.cubes[ci].views.push(view);
            self.cubes[ci].rule_views.insert((ri, fi), idx);
        }
        reused
    }

    /// Cells one atom of a feeding condition can feed: every non-empty cell the reference can
    /// read, mapped back to target cells (overridden dimensions fan out over the target; for
    /// another cube, the dimensions it does not share do, stage plan 4b.0).
    /// Text cells drive the rule cells they make while an engine works out its rules
    /// (`give_texts`); NIISA_TEST_NO_TEXT_DRIVERS=1 leaves them out (a planted bug, tests only).
    fn text_drives(&self, text_ref: bool) -> bool {
        text_ref && self.worked == Worked::Working && !std::env::var("NIISA_TEST_NO_TEXT_DRIVERS").is_ok_and(|v| v == "1")
    }

    fn atom_candidates(&self, ci: usize, ri: usize, fi: usize) -> Vec<K> {
        self.atom_candidates_in(ci, ri, fi, &self.model.rule(ci, ri).fan, None)
    }

    /// atom_candidates over `fan` (per position, the leaves it may take). `cut`: only the
    /// candidates a fan over position `cut` makes (gives_new_cells: none where the cells the
    /// reference reads carry the position over, as no cell is at the elements it looks for).
    fn atom_candidates_in(&self, ci: usize, ri: usize, fi: usize, fan: &[Vec<u32>], cut: Option<usize>) -> Vec<K> {
        let n = self.model.ndims(ci);
        let rule = &self.model.rule(ci, ri);
        let cs = &self.cubes[ci];
        let model = &self.model;
        let rf = &rule.refs[fi];
        if !rf.same_cube {
            return self.other_cube_candidates_in(ci, ri, fi, fan, cut);
        }
        let lookup = |p: usize| rf.lookups.iter().any(|l| l.0 == p);
        if cut.is_some_and(|p| !lookup(p) && !rf.overrides.iter().any(|o| o.0 == p)) {
            return Vec::new();
        }
        let each = |k: K| {
            let mut c = [0u32; MAXD];
            k.unpack(&cs.packer, &mut c[..n]);
            let mut out = Vec::new();
            let ok = (0..n).all(|p| match rf.overrides.iter().find(|o| o.0 == p) {
                Some(&(_, e)) => model.dim(ci, p).is_under(c[p], e),
                None => lookup(p) || rule.target[p].as_ref().map_or(true, |b| b[c[p] as usize]),
            });
            if ok {
                // a lookup's position reads any element, so its cell feeds them all (4b.3a)
                let fans: Vec<(usize, &[u32])> = rf.overrides.iter().map(|&(p, _)| p).chain(rf.lookups.iter().map(|l| l.0))
                    .map(|p| (p, fan[p].as_slice())).collect();
                for_each_combo(&fans, &mut c[..n], &mut |t| out.push(K::pack(&cs.packer, t)));
            }
            out
        };
        let mut out: Vec<K> = cs.leaf
            .par_iter()
            .filter(|(_, v)| *v != 0)
            .flat_map_iter(|(k, _)| each(k).into_iter())
            .collect();
        // Text cells (4b.3a) drive too while an engine given them works out its rules
        // (give_texts); an engine built without them is given them later by write_texts, which
        // makes the cells they drive (schedule, as a driver).
        if self.text_drives(rf.text) {
            for coord in self.texts[ci].keys() {
                out.extend(each(K::pack(&cs.packer, coord)));
            }
        }
        out
    }

    /// Target cells a reference to another cube can feed: each non-empty cell of that cube under
    /// the elements the reference names, its shared dimensions carried over (a leaf in the
    /// target), the others fanned out over the target.
    fn other_cube_candidates_in(&self, ci: usize, ri: usize, fi: usize, fan: &[Vec<u32>], cut: Option<usize>) -> Vec<K> {
        let n = self.model.ndims(ci);
        let rule = &self.model.rule(ci, ri);
        let rf = &rule.refs[fi];
        let (oc, on) = (rf.cube, self.model.ndims(rf.cube));
        let (cs, os) = (&self.cubes[ci], &self.cubes[oc]);
        let model = &self.model;
        let carried: Vec<Option<usize>> = (0..n)
            .map(|p| rf.shared.iter().find(|s| s.1 == p && !rf.overrides.iter().any(|o| o.0 == s.0)).map(|s| s.0))
            .collect();
        if cut.is_some_and(|p| carried[p].is_some()) {
            return Vec::new();
        }
        let fans: Vec<(usize, &[u32])> = (0..n).filter(|&p| carried[p].is_none()).map(|p| (p, fan[p].as_slice())).collect();
        // Text cells (4b.3a) drive through write_texts, as in atom_candidates.
        let mut source: Vec<K> = os.leaf.par_iter().filter(|(_, v)| *v != 0).map(|(k, _)| k).collect();
        if self.text_drives(rf.text) {
            source.extend(self.texts[oc].keys().map(|coord| K::pack(&os.packer, coord)));
        }
        source
            .par_iter()
            .flat_map_iter(|&k| {
                let mut c = [0u32; MAXD];
                k.unpack(&os.packer, &mut c[..on]);
                let mut out = Vec::new();
                if !rf.overrides.iter().all(|&(q, e)| model.dim(oc, q).is_under(c[q], e)) {
                    return out.into_iter();
                }
                let mut t = [0u32; MAXD];
                for p in 0..n {
                    if let Some(q) = carried[p] {
                        let e = c[q];
                        if !model.dim(ci, p).is_leaf[e as usize] || rule.target[p].as_ref().is_some_and(|b| !b[e as usize]) {
                            return out.into_iter();
                        }
                        t[p] = e;
                    }
                }
                for_each_combo(&fans, &mut t[..n], &mut |x| out.push(K::pack(&cs.packer, x)));
                out.into_iter()
            })
            .collect()
    }

    /// The cells of cube `oc` that hold something, as the sandbox sees them: non-zero numbers,
    /// and text where `text` (a reference that reads text, 4b.3a).
    fn held_cells(&self, ov: Option<&Overlay<K>>, oc: usize, text: bool) -> Vec<Vec<u32>> {
        let on = self.model.ndims(oc);
        let os = &self.cubes[oc];
        let unpack = |k: K| {
            let mut c = vec![0u32; on];
            k.unpack(&os.packer, &mut c);
            c
        };
        let seen = ov.map(|o| self.seen(o, oc));
        let mut out: Vec<Vec<u32>> =
            os.leaf.par_iter().filter(|(k, v)| *v != 0 && seen.as_ref().is_none_or(|s| !s.contains_key(k))).map(|(k, _)| unpack(k)).collect();
        if let Some(s) = &seen {
            out.extend(s.iter().filter(|(_, v)| v.is_some_and(|x| x != 0)).map(|(k, _)| unpack(k)));
        }
        if text {
            out.extend(self.texts[oc].keys().filter(|c| ov.map_or(true, |o| !o.texts.contains_key(&(oc, c.to_vec())))).cloned());
            if let Some(o) = ov {
                out.extend(o.texts.iter().filter(|((c, _), v)| *c == oc && v.is_some()).map(|((_, k), _)| k.clone()));
            }
        }
        out
    }

    /// The target cells one source cell of reference `fi` can feed (atom_candidates and
    /// other_cube_candidates, for one cell).
    fn ref_targets(&self, ci: usize, ri: usize, fi: usize, src: &[u32], out: &mut dyn FnMut(&[u32])) {
        let n = self.model.ndims(ci);
        let rule = &self.model.rule(ci, ri);
        let rf = &rule.refs[fi];
        let model = &self.model;
        let mut t = [0u32; MAXD];
        if rf.same_cube {
            t[..n].copy_from_slice(&src[..n]);
            let lookup = |p: usize| rf.lookups.iter().any(|l| l.0 == p);
            let ok = (0..n).all(|p| match rf.overrides.iter().find(|o| o.0 == p) {
                Some(&(_, e)) => model.dim(ci, p).is_under(src[p], e),
                None => lookup(p) || rule.target[p].as_ref().map_or(true, |b| b[src[p] as usize]),
            });
            if ok {
                let fans: Vec<(usize, &[u32])> = rf.overrides.iter().map(|&(p, _)| p).chain(rf.lookups.iter().map(|l| l.0))
                    .map(|p| (p, rule.fan[p].as_slice())).collect();
                for_each_combo(&fans, &mut t[..n], out);
            }
            return;
        }
        let oc = rf.cube;
        if !rf.overrides.iter().all(|&(q, e)| model.dim(oc, q).is_under(src[q], e)) {
            return;
        }
        let mut fans: Vec<(usize, &[u32])> = Vec::new();
        for p in 0..n {
            match rf.shared.iter().find(|s| s.1 == p && !rf.overrides.iter().any(|o| o.0 == s.0)) {
                Some(s) => {
                    let e = src[s.0];
                    if !model.dim(ci, p).is_leaf[e as usize] || rule.target[p].as_ref().is_some_and(|b| !b[e as usize]) {
                        return;
                    }
                    t[p] = e;
                }
                None => fans.push((p, rule.fan[p].as_slice())),
            }
        }
        for_each_combo(&fans, &mut t[..n], out);
    }

    /// Target cells reference `fi` can feed from what it holds in the sandbox, among those
    /// `keep` accepts.
    fn atom_cells(&self, ov: Option<&Overlay<K>>, ci: usize, ri: usize, fi: usize, keep: &(dyn Fn(K) -> bool + Sync)) -> FxHashSet<K> {
        let rf = &self.model.rule(ci, ri).refs[fi];
        let packer = &self.cubes[ci].packer;
        self.held_cells(ov, rf.cube, rf.text)
            .par_iter()
            .flat_map_iter(|src| {
                let mut out = Vec::new();
                self.ref_targets(ci, ri, fi, src, &mut |t| {
                    let k = K::pack(packer, t);
                    if keep(k) {
                        out.push(k);
                    }
                });
                out.into_iter()
            })
            .collect()
    }

    /// Cells where `cond` can hold, among those `keep` accepts (an AND needs only its smallest
    /// part, an OR every part). None for a rule of constants alone.
    fn cond_cells(&self, ov: Option<&Overlay<K>>, ci: usize, ri: usize, cond: &Cond, keep: &(dyn Fn(K) -> bool + Sync)) -> Option<FxHashSet<K>> {
        if cond.everywhere() {
            return None;
        }
        match cond {
            Cond::Atom(fi) => Some(self.atom_cells(ov, ci, ri, *fi, keep)),
            Cond::Or(parts) => {
                let mut all = FxHashSet::default();
                for c in parts {
                    all.extend(self.cond_cells(ov, ci, ri, c, keep)?);
                }
                Some(all)
            }
            Cond::And(parts) => parts.iter().filter_map(|c| self.cond_cells(ov, ci, ri, c, keep)).min_by_key(|s| s.len()),
        }
    }

    /// Cells where the condition can start to hold after reference `fi` changed, among those
    /// `keep` accepts: inside an AND, only where a part without `fi` holds, so the cells come
    /// from the smallest such part, not from `fi`'s whole fan. Call it only where
    /// `cond.bounded_without(fi)`.
    fn discover(&self, ov: Option<&Overlay<K>>, ci: usize, ri: usize, cond: &Cond, fi: usize, keep: &(dyn Fn(K) -> bool + Sync)) -> FxHashSet<K> {
        match cond {
            Cond::Atom(_) => FxHashSet::default(),
            Cond::Or(parts) => {
                let mut all = FxHashSet::default();
                for c in parts.iter().filter(|c| c.has(fi)) {
                    all.extend(self.discover(ov, ci, ri, c, fi, keep));
                }
                all
            }
            Cond::And(parts) => {
                let others = parts.iter().filter(|c| !c.has(fi)).filter_map(|c| self.cond_cells(ov, ci, ri, c, keep)).min_by_key(|s| s.len());
                match others {
                    Some(cells) => cells,
                    None => parts.iter().find(|c| c.has(fi)).map(|c| self.discover(ov, ci, ri, c, fi, keep)).unwrap_or_default(),
                }
            }
        }
    }

    /// Candidate cells for a condition: an AND needs only its cheapest part (every fed cell is
    /// in it); an OR needs all of its parts. A rule of constants alone (`And([])`) covers every
    /// leaf of its target.
    fn cond_candidates(&self, ci: usize, ri: usize, cond: &Cond) -> Vec<K> {
        self.cond_candidates_in(ci, ri, cond, &self.model.rule(ci, ri).fan, None)
    }

    /// cond_candidates over `fan`, only those a fan over `cut` makes (atom_candidates_in).
    fn cond_candidates_in(&self, ci: usize, ri: usize, cond: &Cond, fan: &[Vec<u32>], cut: Option<usize>) -> Vec<K> {
        if cond.everywhere() {
            let rule = &self.model.rule(ci, ri);
            if !rule.leaves {
                return Vec::new();
            }
            let n = self.model.ndims(ci);
            let fans: Vec<(usize, &[u32])> = (0..n).map(|p| (p, fan[p].as_slice())).collect();
            let mut out = Vec::new();
            let mut t = [0u32; MAXD];
            for_each_combo(&fans, &mut t[..n], &mut |x| out.push(K::pack(&self.cubes[ci].packer, x)));
            return out;
        }
        match cond {
            Cond::Atom(fi) => self.atom_candidates_in(ci, ri, *fi, fan, cut),
            Cond::Or(parts) => parts.iter().flat_map(|c| self.cond_candidates_in(ci, ri, c, fan, cut)).collect(),
            Cond::And(parts) => parts
                .iter()
                .map(|c| self.cond_candidates_in(ci, ri, c, fan, cut))
                .min_by_key(|v| v.len())
                .unwrap_or_default(),
        }
    }

    /// Does the feeding condition hold at a target cell?
    fn cond_holds(&self, ov: Option<&Overlay<K>>, ci: usize, ri: usize, cond: &Cond, coord: &[u32]) -> bool {
        match cond {
            Cond::Atom(fi) => self.read_ref(ov, ci, ri, *fi, coord, true).is_some(),
            Cond::And(parts) => parts.iter().all(|c| self.cond_holds(ov, ci, ri, c, coord)),
            Cond::Or(parts) => parts.iter().any(|c| self.cond_holds(ov, ci, ri, c, coord)),
        }
    }

    /// Dec 9 (step 2b): whether rule `ri` of cube `ci` gives any of its cells at an element `xs`
    /// marks (per dimension of the model: elements new to it, and leaves that became totals
    /// holding nothing) a value, zero included. A change that only adds such elements leaves
    /// every other cell of the rule as it was (structure.rs dirty_rules), so where this says
    /// no, the rule's cells carried over are the ones a full calculation gives.
    /// `none_at`: no cell of the engine is at a marked element (no rule calculated again put one
    /// there), so only fans over a marked element's position can make a candidate there.
    pub fn gives_new_cells(&self, ci: usize, ri: usize, xs: &[Vec<bool>], none_at: bool) -> bool {
        let n = self.model.ndims(ci);
        let dims = &self.model.cubes[ci].dims;
        let rule = &self.model.rule(ci, ri);
        let marked = |p: usize, e: u32| xs.get(dims[p]).is_some_and(|x| x.get(e as usize).copied().unwrap_or(false));
        let stet = rule.stet_ref.filter(|_| !rule.cond.everywhere());
        let mut cands: Vec<K> = Vec::new();
        if none_at {
            for p in 0..n {
                let cut: Vec<u32> = rule.fan[p].iter().copied().filter(|&e| marked(p, e)).collect();
                if cut.is_empty() {
                    continue;
                }
                let mut fan = rule.fan.clone();
                fan[p] = cut;
                cands.extend(self.cond_candidates_in(ci, ri, &rule.cond, &fan, Some(p)));
                if let Some(fi) = stet {
                    cands.extend(self.atom_candidates_in(ci, ri, fi, &fan, Some(p)));
                }
            }
        } else {
            cands = self.cond_candidates(ci, ri, &rule.cond);
            if let Some(fi) = stet {
                cands.extend(self.atom_candidates(ci, ri, fi));
            }
        }
        cands.par_sort_unstable();
        cands.dedup();
        let this = &*self;
        let ov: Option<&Overlay<K>> = None;
        let allocates = self.allocate_refs(ci, ri).is_some();
        cands.par_iter().any(|&k| {
            let mut c = [0u32; MAXD];
            k.unpack(&this.cubes[ci].packer, &mut c[..n]);
            if !(0..n).any(|p| marked(p, c[p])) || this.model.winning(ci, &c[..n], true) != Some(ri) {
                return false;
            }
            if (allocates || rule.stet_ref.is_none()) && !this.cond_holds(ov, ci, ri, &rule.cond, &c[..n]) {
                return false;
            }
            // an allocation's member, or a value too large to store: as a value (the full
            // calculation then does what it does)
            allocates || this.leaf_rule_value(ov, ci, ri, &c[..n]).map_or(true, |v| v.is_some())
        })
    }

    /// Calculate one rule's cells into the leaf store, pushing each change into the views and
    /// recording it in `reuse` when views are still offered there (they are copied without it).
    fn populate_rule(&mut self, ci: usize, ri: usize, reuse: &mut Reuse<'_, K>) -> usize {
        let ov: Option<&Overlay<K>> = None;
        let n = self.model.ndims(ci);
        let mut cands = self.cond_candidates(ci, ri, &self.model.rule(ci, ri).cond);
        if let Some(fi) = self.model.rule(ci, ri).stet_ref {
            if !self.model.rule(ci, ri).cond.everywhere() {
                cands.extend(self.atom_candidates(ci, ri, fi)); // held inputs (4b.2c)
            }
        }
        cands.par_sort_unstable();
        cands.dedup();
        let this = &*self;
        let budget = budget::handle(); // checked on rayon's threads
        if self.allocate_refs(ci, ri).is_some() {
            // allocate (docs/allocations.md): the existing fixed-type cells rounded group by group;
            // a float cell is evaluated on its own, as any rule's.
            let rule = &this.model.rule(ci, ri);
            let (members, floats): (Vec<K>, Vec<K>) = cands.par_iter().copied().filter(|&k| {
                if budget.over() {
                    return false; // the engine being built is dropped (load_inner)
                }
                let mut c = [0u32; MAXD];
                k.unpack(&this.cubes[ci].packer, &mut c[..n]);
                this.model.winning(ci, &c[..n], true) == Some(ri) && this.cond_holds(ov, ci, ri, &rule.cond, &c[..n])
            }).partition(|&k| {
                let mut c = [0u32; MAXD];
                k.unpack(&this.cubes[ci].packer, &mut c[..n]);
                !this.model.cell_type(ci, &c[..n]).float
            });
            let mut values = this.allocate_values(ov, ci, ri, &members).unwrap_or_else(|k| {
                let mut c = [0u32; MAXD];
                k.unpack(&this.cubes[ci].packer, &mut c[..n]);
                panic!("rule {} gives {} a value too large to store (more than 18 digits)", rule.name, this.model.names(ci, &c[..n]))
            });
            for k in floats {
                let mut c = [0u32; MAXD];
                k.unpack(&this.cubes[ci].packer, &mut c[..n]);
                values.push((k, this.leaf_rule_value(ov, ci, ri, &c[..n]).ok().flatten()));
            }
            return self.store_rule_results(ci, values.into_iter().filter_map(|(k, v)| v.map(|v| (k, v))).collect(), reuse);
        }
        let results: Vec<(K, i64)> = cands
            .par_iter()
            .filter_map(|&k| {
                if budget.over() {
                    return None; // the engine being built is dropped (load_inner)
                }
                let mut c = [0u32; MAXD];
                k.unpack(&this.cubes[ci].packer, &mut c[..n]);
                if this.model.winning(ci, &c[..n], true) != Some(ri) {
                    return None;
                }
                if this.model.rule(ci, ri).stet_ref.is_none() && !this.cond_holds(ov, ci, ri, &this.model.rule(ci, ri).cond, &c[..n]) {
                    return None;
                }
                let v = this.leaf_rule_value(ov, ci, ri, &c[..n]).unwrap_or_else(|_| {
                    panic!("rule {} gives {} a value too large to store (more than 18 digits)", this.model.rule(ci, ri).name, this.model.names(ci, &c[..n]))
                });
                v.map(|v| (k, v))
            })
            .collect();
        self.store_rule_results(ci, results, reuse)
    }

    /// populate_rule's results into the leaf store and the views; how many.
    fn store_rule_results(&mut self, ci: usize, results: Vec<(K, i64)>, reuse: &mut Reuse<'_, K>) -> usize {
        let n = self.model.ndims(ci);
        let count = results.len();
        let applied = self.cubes[ci].leaf.apply_batch(results.into_iter().map(|(k, v)| (k, Some(v))).collect());
        let CubeState { packer, views, .. } = &mut self.cubes[ci];
        for (k, old, new) in applied {
            let delta = new.unwrap_or(0) - old.unwrap_or(0);
            if delta != 0 {
                let mut c = [0u32; MAXD];
                k.unpack(packer, &mut c[..n]);
                for v in views.iter_mut() {
                    v.push(packer, &c[..n], delta);
                }
                if !reuse.offered.is_empty() {
                    reuse.pushed.push((k, delta));
                }
                self.epoch += 1;
            }
        }
        count
    }

    // ----- evaluation ------------------------------------------------------------------
    /// A raw value stored at `scale`, as the cell's value rounded to the cell's own type.
    fn fixed_q(&self, cube: usize, coord: &[u32], raw: i128, scale: u32) -> Option<Q> {
        self.fixed_q_over(cube, coord, raw, scale, 1)
    }

    /// raw / 10^scale / den as the cell's value: exact, rounded half-even once to its type.
    /// `den` is the common denominator of fractional consolidation weights (1 when whole).
    fn fixed_q_over(&self, cube: usize, coord: &[u32], raw: i128, scale: u32, den: i128) -> Option<Q> {
        if raw == 0 {
            return None;
        }
        let t = self.model.cell_type(cube, coord);
        if t.float {
            return None;
        }
        if den != 1 {
            let d = pow10(scale).checked_mul(den).expect("total too large to divide exactly");
            let r = Q::new(raw, d).round_scaled(t.scale);
            return if r == 0 { None } else { Some(Q::scaled(r, t.scale)) };
        }
        if scale == t.scale {
            return Some(Q::scaled(raw, scale));
        }
        let r = Q::scaled(raw, scale).round_scaled(t.scale);
        if r == 0 {
            None
        } else {
            Some(Q::scaled(r, t.scale))
        }
    }

    fn stored(&self, ov: Option<&Overlay<K>>, cube: usize, coord: &[u32]) -> Option<Q> {
        let cs = &self.cubes[cube];
        let raw = self.leaf_get(ov, cube, K::pack(&cs.packer, coord)).unwrap_or(0);
        self.stored_value(cube, coord, raw)
    }

    /// A leaf cell's value from its stored integer.
    fn stored_value(&self, cube: usize, coord: &[u32], raw: i64) -> Option<Q> {
        if raw == 0 {
            return None;
        }
        // One type lookup: a fixed leaf is stored at its own scale or, below 2 places, at 2.
        let t = self.model.cell_type(cube, coord);
        if t.float {
            return None;
        }
        if t.scale >= MIN_STORE_SCALE {
            return Some(Q::scaled(raw as i128, t.scale));
        }
        let r = Q::scaled(raw as i128, MIN_STORE_SCALE).round_scaled(t.scale);
        if r == 0 {
            None
        } else {
            Some(Q::scaled(r, t.scale))
        }
    }

    fn eval_rule_q(&self, ov: Option<&Overlay<K>>, ci: usize, ri: usize, coord: &[u32], is_leaf: bool) -> Option<Q> {
        let rule = &self.model.rule(ci, ri);
        let t = self.model.cell_type(ci, coord);
        // The reference evaluates every rule in 50-digit decimal, rounding at each step. That
        // agrees with the exact result after rounding to the cell's scale except when the exact
        // result lies exactly halfway between two values there (such as -23.55 / 6 = -3.925 at
        // two places): the decimal steps can land a hair to either side. So a tie is evaluated
        // the reference's way.
        let exact = if rule.dec_only { None } else { self.eval(ov, ci, ri, &rule.expr, coord, is_leaf) };
        let exact = exact.filter(|q| t.float || !on_tie(*q, t.scale));
        let r = match exact.and_then(|q| if t.float { Some(q) } else { q.try_round_scaled(t.scale).map(|r| Q::scaled(r, t.scale)) }) {
            Some(q) => {
                if q.is_zero() {
                    return None;
                }
                if t.float {
                    return Some(q);
                }
                q.n * (pow10(t.scale) / q.d)
            }
            // Too large for exact fractions: evaluate in 50-digit decimal, as the reference does.
            None => {
                let d = self.eval_dec(ov, ci, ri, &rule.expr, coord, is_leaf);
                if d.is_zero() {
                    return None;
                }
                if t.float {
                    return Some(dec_to_q(&d));
                }
                use num_traits::ToPrimitive;
                d.quantize(t.scale).to_i128().unwrap_or_else(|| panic!("rule {} result {} is too large", rule.name, d.to_py_string()))
            }
        };
        if r == 0 {
            None
        } else {
            Some(Q::scaled(r, t.scale))
        }
    }

    /// A leaf rule cell's value as stored: at the cell's own scale. Err when it has more than
    /// 18 digits there (the limit inputs have too), so it cannot be stored.
    fn eval_rule_scaled(&self, ov: Option<&Overlay<K>>, ci: usize, ri: usize, coord: &[u32]) -> Result<i64, TooLarge> {
        match self.eval_rule_q(ov, ci, ri, coord, true) {
            None => Ok(0),
            Some(q) => {
                let scale = self.model.store_scale(ci, coord);
                match q.try_round_scaled(scale) {
                    Some(v) if v.abs() < 1_000_000_000_000_000_000 => Ok(v as i64),
                    _ => Err(TooLarge),
                }
            }
        }
    }

    /// avgleaves / countleaves / lastleaf (rules.py Leaves, incremental.py _leaves): at the cell
    /// reference `fi` points at, (the exact weighted sum of the stored leaves under it, how many
    /// of them hold a value); for lastleaf, (the value at the last leaf of dimension `pos`
    /// under it, 0). None where the reference reaches no cell.
    fn leaves(&self, ov: Option<&Overlay<K>>, ci: usize, ri: usize, f: crate::model::LeafFn, fi: usize, pos: Option<usize>, coord: &[u32])
              -> Option<(Q, usize)> {
        let tc = self.model.rule(ci, ri).refs[fi].cube;
        let mut t = self.ref_cell(ov, ci, ri, fi, coord)?;
        let exact = |this: &Self, g: &[u32]| -> Q {
            if this.model.is_leaf_coord(tc, g) {
                return this.stored(ov, tc, g).unwrap_or(Q::ZERO);
            }
            let (sum, scale, den, ..) = this.sum(ov, tc, g);
            Q::new(sum, pow10(scale) * den)
        };
        if f == crate::model::LeafFn::Last {
            let p = pos?;
            let dim = self.model.dim(tc, p);
            let mut e = t[p];
            while let Some(&(last, _)) = dim.children[e as usize].last() {
                e = last;
            }
            t[p] = e;
            return Some((exact(self, &t), 0));
        }
        let cs = &self.cubes[tc];
        let lw = self.leaf_weights(tc, &t);
        let under = |k: &[u32]| k.iter().enumerate().all(|(p, &e)| lw[p].table.num.get(e as usize).is_some_and(|&w| w != 0));
        let own = ov.map(|o| self.seen(o, tc));
        let mut n = cs.leaf.matching(&dim_weights(self, tc, &lw)).filter(|(k, v)| *v != 0 && own.as_ref().is_none_or(|m| !m.contains_key(k))).count();
        if let Some(m) = &own {
            let nd = self.model.ndims(tc);
            for (k, v) in m.iter() {
                if v.is_some_and(|v| v != 0) {
                    let mut c = [0u32; MAXD];
                    k.unpack(&cs.packer, &mut c[..nd]);
                    if under(&c[..nd]) {
                        n += 1;
                    }
                }
            }
        }
        Some((exact(self, &t), n))
    }

    /// A rule expression, exactly (as a 128-bit fraction). None when a step would outgrow 128
    /// bits; the caller then evaluates the rule in 50-digit decimal (`eval_dec`).
    fn eval(&self, ov: Option<&Overlay<K>>, ci: usize, ri: usize, e: &Expr, coord: &[u32], is_leaf: bool) -> Option<Q> {
        Some(match e {
            Expr::Num(q, _) => *q,
            Expr::Elem(p, e) => Q::new(e.unwrap_or(coord[*p]) as i128, 1),
            Expr::Parent(..) | Expr::Lookup(..) => Q::new(self.element_value(ov, ci, ri, e, coord), 1),
            Expr::TextIs(i, name, neg) => Q::new(self.text_is(ov, ci, ri, *i, name, *neg, coord) as i128, 1),
            Expr::Date(i, _) => Q::new(self.date_of(ov, ci, ri, *i, coord).unwrap_or(0) as i128, 1),
            Expr::Leaves(f, i, pos) => match (f, self.leaves(ov, ci, ri, *f, *i, *pos, coord)) {
                (_, None) => Q::ZERO,
                (crate::model::LeafFn::Count, Some((_, n))) => Q::new(n as i128, 1),
                (crate::model::LeafFn::Avg, Some((_, 0))) => Q::ZERO,
                (crate::model::LeafFn::Avg, Some((sum, n))) => sum.try_div(Q::new(n as i128, 1))?,
                (crate::model::LeafFn::Last, Some((sum, _))) => sum,
            },
            Expr::Call(f, args) if f.spec().takes_elements => Q::new(self.eval_structure(ov, ci, ri, *f, args, coord) as i128, 1),
            // Only the branch taken (functions.py LAZY): nested ifs cost one branch each.
            Expr::Call(Func::If, a) => {
                let branch = if self.eval(ov, ci, ri, &a[0], coord, is_leaf)?.is_zero() { &a[2] } else { &a[1] };
                self.eval(ov, ci, ri, branch, coord, is_leaf)?
            }
            Expr::Call(Func::IfEmpty, a) => {
                let x = self.eval(ov, ci, ri, &a[0], coord, is_leaf)?;
                if x.is_zero() { self.eval(ov, ci, ri, &a[1], coord, is_leaf)? } else { x }
            }
            Expr::Ref(i) => self.read_ref(ov, ci, ri, *i, coord, is_leaf).unwrap_or(Q::ZERO),
            Expr::Stet => unreachable!("stet is reached only where the rule stets, which callers check first"),
            Expr::Bin(op, l, r) => {
                let a = self.eval(ov, ci, ri, l, coord, is_leaf)?;
                let b = self.eval(ov, ci, ri, r, coord, is_leaf)?;
                match op {
                    '+' => a.try_add(b)?,
                    '-' => a.try_sub(b)?,
                    _ => a.try_mul(b)?,
                }
            }
            Expr::Neg(x) => self.eval(ov, ci, ri, x, coord, is_leaf)?.neg(),
            Expr::Call(f, args) => {
                let mut v: Vec<Q> = Vec::with_capacity(args.len());
                for a in args {
                    v.push(self.eval(ov, ci, ri, a, coord, is_leaf)?);
                }
                f.eval_q(&v)?
            }
        })
    }

    /// Is the expression non-zero at the cell, decided as the rule's evaluation decides it.
    fn truth(&self, ov: Option<&Overlay<K>>, ci: usize, ri: usize, e: &Expr, coord: &[u32], is_leaf: bool) -> bool {
        if !self.model.rule(ci, ri).dec_only {
            if let Some(q) = self.eval(ov, ci, ri, e, coord, is_leaf) {
                return !q.is_zero();
            }
        }
        !self.eval_dec(ov, ci, ri, e, coord, is_leaf).is_zero()
    }

    /// Does the rule stet at the cell (rules.py `stets`, 4b.2c): do the conditions it takes
    /// lead to stet? Only the conditions on the way are evaluated.
    pub fn stets(&self, ov: Option<&Overlay<K>>, ci: usize, ri: usize, coord: &[u32], is_leaf: bool) -> bool {
        let rule = &self.model.rule(ci, ri);
        if rule.stet_ref.is_none() {
            return false;
        }
        let mut e = &rule.expr;
        loop {
            match e {
                Expr::Stet => return true,
                Expr::Call(Func::If, a) => e = if self.truth(ov, ci, ri, &a[0], coord, is_leaf) { &a[1] } else { &a[2] },
                Expr::Call(Func::IfEmpty, a) => {
                    if self.truth(ov, ci, ri, &a[0], coord, is_leaf) {
                        return false;
                    }
                    e = &a[1];
                }
                _ => return false,
            }
        }
    }

    /// The input held under a leaf rule cell (4b.2c), as stored (0: none).
    fn held_raw(&self, ov: Option<&Overlay<K>>, ci: usize, coord: &[u32]) -> i64 {
        let hc = self.model.cubes[ci].held.expect("a rule that stets has a companion");
        self.leaf_get(ov, hc, K::pack(&self.cubes[hc].packer, coord)).unwrap_or(0)
    }

    /// A leaf rule cell's stored value, or None to drop it: where the rule stets, the held input
    /// (a 0 marker keeps the cell tracked while its condition holds); else the rule's result.
    /// allocate (docs/allocations.md): the pool, driver and driver total reference indexes of a
    /// rule whose whole expression is allocate(...).
    pub fn allocate_refs(&self, ci: usize, ri: usize) -> Option<(usize, usize, usize)> {
        match &self.model.rule(ci, ri).expr {
            Expr::Call(Func::Allocate, a) => match (&a[0], &a[1], &a[2]) {
                (Expr::Ref(p), Expr::Ref(d), Expr::Ref(t)) => Some((*p, *d, *t)),
                _ => None,
            },
            _ => None,
        }
    }

    /// allocate's exact share at one cell (pool x driver / total), before its group's rounding.
    pub fn allocate_share(&self, ov: Option<&Overlay<K>>, ci: usize, ri: usize, coord: &[u32]) -> Option<Q> {
        self.eval(ov, ci, ri, &self.model.rule(ci, ri).expr, coord, true)
    }

    /// Whether a part's driver cell counts in its driver total (functions.py driver_under): the
    /// same cube, and on each dimension the same element or a leaf under the total's with a
    /// non-zero weight. Then a change to any member's driver changes the total, and the
    /// dependency search puts the whole group in the batch.
    fn driver_under(&self, dcube: usize, d: &[u32], tcube: usize, t: &[u32]) -> bool {
        dcube == tcube && (0..d.len()).all(|p| {
            let dim = self.model.dim(tcube, p);
            d[p] == t[p] || (dim.is_leaf[d[p] as usize] && !dim.is_leaf[t[p] as usize] && dim.weight_table(t[p]).num[d[p] as usize] != 0)
        })
    }

    /// allocate's stored values for `members` (cells of rule ri whose condition holds, of fixed
    /// types): grouped by (pool cell, total cell, scale) when the driver counts in the total, else
    /// alone; each group's exact parts rounded by largest remainder to their exact sum rounded half
    /// to even, ties to the first cell in coordinate order (evaluator.py _allocated). Err: a cell
    /// whose part does not fit (the caller's too-large path).
    fn allocate_values(&self, ov: Option<&Overlay<K>>, ci: usize, ri: usize, members: &[K]) -> Result<Vec<(K, Option<i64>)>, K> {
        let (pf, df, tf) = self.allocate_refs(ci, ri).expect("an allocate rule");
        let n = self.model.ndims(ci);
        let refs = &self.model.rule(ci, ri).refs;
        type GroupKey = (Vec<u32>, Vec<u32>, u32, Vec<u32>);
        let mut groups: BTreeMap<GroupKey, Vec<(Vec<u32>, K)>> = BTreeMap::new();
        for &k in members {
            let mut c = vec![0u32; n];
            k.unpack(&self.cubes[ci].packer, &mut c);
            let scale = self.model.cell_type(ci, &c).scale;
            let tc = self.ref_cell(ov, ci, ri, tf, &c);
            let grouped = match (self.ref_cell(ov, ci, ri, df, &c), &tc) {
                (Some(d), Some(t)) => self.driver_under(refs[df].cube, &d, refs[tf].cube, t),
                _ => false,
            };
            let key = if grouped {
                (self.ref_cell(ov, ci, ri, pf, &c).unwrap_or_default(), tc.unwrap(), scale, Vec::new())
            } else {
                (Vec::new(), Vec::new(), scale, c.clone())
            };
            groups.entry(key).or_default().push((c, k));
        }
        let groups: Vec<(u32, Vec<(Vec<u32>, K)>)> = groups.into_iter().map(|((_, _, s, _), cells)| (s, cells)).collect();
        let done: Vec<Result<Vec<(K, Option<i64>)>, K>> = groups.into_par_iter().map(|(scale, mut cells)| {
            cells.sort();
            let k0 = cells[0].1;
            let ev = |e: Expr, c: &[u32]| self.eval(ov, ci, ri, &e, c, true);
            let total = ev(Expr::Ref(tf), &cells[0].0).ok_or(k0)?;
            if total.is_zero() {
                return Ok(cells.iter().map(|(_, k)| (*k, Some(0))).collect());
            }
            let pool = ev(Expr::Ref(pf), &cells[0].0).ok_or(k0)?;
            let unit = Q::new(pow10(scale), 1);
            let share = pool.try_mul(unit).and_then(|x| x.try_div(total)).ok_or(k0)?; // per unit of driver, in units of the scale
            let mut units = Vec::with_capacity(cells.len());
            let mut drivers = Q::ZERO;
            for (c, k) in &cells {
                let d = ev(Expr::Ref(df), c).ok_or(*k)?;
                drivers = drivers.try_add(d).ok_or(*k)?;
                units.push(share.try_mul(d).ok_or(*k)?);
            }
            let target = share.try_mul(drivers).and_then(|x| x.try_round_scaled(0)).ok_or(k0)?;
            let mut floors: Vec<i128> = units.iter().map(|u| u.n.div_euclid(u.d)).collect();
            let rems: Vec<Q> = units.iter().zip(&floors).map(|(u, f)| Q::new(u.n - f * u.d, u.d)).collect();
            let mut order: Vec<usize> = (0..cells.len()).collect();
            let mut overflow = false;
            order.sort_by(|&a, &b| {
                rems[b].try_cmp(rems[a]).unwrap_or_else(|| {
                    overflow = true;
                    std::cmp::Ordering::Equal
                }).then_with(|| a.cmp(&b))
            });
            if overflow {
                return Err(k0);
            }
            let left = target - floors.iter().sum::<i128>();
            for &i in order.iter().take(left.max(0) as usize) {
                floors[i] += 1;
            }
            cells.iter().zip(floors).map(|((c, k), f)| {
                let stored = f.checked_mul(pow10(self.model.store_scale(ci, c) - scale)).filter(|v| v.abs() < 1_000_000_000_000_000_000).ok_or(*k)?;
                Ok((*k, Some(stored as i64)))
            }).collect()
        }).collect();
        let mut out = Vec::with_capacity(members.len());
        for d in done {
            out.extend(d?);
        }
        Ok(out)
    }

    fn leaf_rule_value(&self, ov: Option<&Overlay<K>>, ci: usize, ri: usize, coord: &[u32]) -> Result<Option<i64>, TooLarge> {
        let rule = &self.model.rule(ci, ri);
        if self.stets(ov, ci, ri, coord, true) {
            let v = self.held_raw(ov, ci, coord);
            return Ok(if v != 0 || self.cond_holds(ov, ci, ri, &rule.cond, coord) { Some(v) } else { None });
        }
        // In an exact rule a non-zero result proves the feeding condition holds; then only
        // a zero result needs the check, to decide between a fed-but-empty marker and
        // dropping the cell. A rule with a constant term ([X] - 1) is checked always.
        let v = self.eval_rule_scaled(ov, ci, ri, coord)?;
        Ok(if (v != 0 && rule.exact) || self.cond_holds(ov, ci, ri, &rule.cond, coord) { Some(v) } else { None })
    }

    /// An element as a value (4b.3a): parent() or a text read, -1 where there is none.
    fn element_value(&self, ov: Option<&Overlay<K>>, ci: usize, ri: usize, e: &Expr, coord: &[u32]) -> i128 {
        let eid = match e {
            Expr::Parent(p, up, _) => up.get(coord[*p] as usize).copied().filter(|&x| x != NO_ELEMENT),
            Expr::Lookup(x, p) => self.lookup_eid(ov, ci, ri, x, self.model.cubes[ci].dims[*p], coord),
            _ => unreachable!(),
        };
        eid.map_or(-1, |x| x as i128)
    }

    /// isleaf, level, isancestor: their arguments are elements of one dimension of the rule's
    /// cube. An element that is not there (a root's parent, a text naming none) gives 0.
    fn eval_structure(&self, ov: Option<&Overlay<K>>, ci: usize, ri: usize, f: Func, args: &[Expr], coord: &[u32]) -> i64 {
        let id = |a: &Expr| -> (usize, i128) {
            match a {
                Expr::Elem(p, e) => (*p, e.unwrap_or(coord[*p]) as i128),
                Expr::Parent(p, _, _) => (*p, self.element_value(ov, ci, ri, a, coord)),
                Expr::Lookup(_, p) => (*p, self.element_value(ov, ci, ri, a, coord)),
                _ => unreachable!("typed() gives these functions elements"),
            }
        };
        let pos = id(&args[0]).0;
        let ids: Vec<i128> = args.iter().map(|a| id(a).1).collect();
        if ids.iter().any(|&x| x < 0) {
            return 0;
        }
        f.eval_structure(self.model.dim(ci, pos), &ids.iter().map(|&x| x as u32).collect::<Vec<_>>())
    }

    /// A rule expression in 50-digit decimal, rounding half-even at each step, as the Python
    /// reference evaluates every rule (`Evaluator._eval`).
    fn eval_dec(&self, ov: Option<&Overlay<K>>, ci: usize, ri: usize, e: &Expr, coord: &[u32], is_leaf: bool) -> Dec {
        match e {
            Expr::Num(q, _) => q_to_dec(*q),
            Expr::Elem(p, e) => Dec::from_int(e.unwrap_or(coord[*p]) as i64),
            Expr::Parent(..) | Expr::Lookup(..) => Dec::from_int(self.element_value(ov, ci, ri, e, coord) as i64),
            Expr::TextIs(i, name, neg) => Dec::from_int(self.text_is(ov, ci, ri, *i, name, *neg, coord)),
            Expr::Date(i, _) => Dec::from_int(self.date_of(ov, ci, ri, *i, coord).unwrap_or(0)),
            Expr::Leaves(f, i, pos) => self.leaves(ov, ci, ri, *f, *i, *pos, coord).map_or(Dec::zero(), |(sum, n)| match f {
                crate::model::LeafFn::Count => Dec::from_int(n as i64),
                crate::model::LeafFn::Avg if n == 0 => Dec::zero(),
                crate::model::LeafFn::Avg => q_to_dec(sum).div(&Dec::from_int(n as i64)),
                crate::model::LeafFn::Last => q_to_dec(sum),
            }),
            Expr::Call(f, args) if f.spec().takes_elements => Dec::from_int(self.eval_structure(ov, ci, ri, *f, args, coord)),
            Expr::Call(Func::If, a) => {
                let branch = if self.eval_dec(ov, ci, ri, &a[0], coord, is_leaf).is_zero() { &a[2] } else { &a[1] };
                self.eval_dec(ov, ci, ri, branch, coord, is_leaf)
            }
            Expr::Call(Func::IfEmpty, a) => {
                let x = self.eval_dec(ov, ci, ri, &a[0], coord, is_leaf);
                if x.is_zero() { self.eval_dec(ov, ci, ri, &a[1], coord, is_leaf) } else { x }
            }
            Expr::Ref(i) => self.read_ref(ov, ci, ri, *i, coord, is_leaf).map_or_else(Dec::zero, q_to_dec),
            Expr::Stet => unreachable!("stet is reached only where the rule stets, which callers check first"),
            Expr::Bin(op, l, r) => {
                let a = self.eval_dec(ov, ci, ri, l, coord, is_leaf);
                let b = self.eval_dec(ov, ci, ri, r, coord, is_leaf);
                match op {
                    '+' => a.add(&b),
                    '-' => a.sub(&b),
                    _ => a.mul(&b),
                }
            }
            Expr::Neg(x) => Dec::zero().sub(&self.eval_dec(ov, ci, ri, x, coord, is_leaf)),
            Expr::Call(f, args) => {
                let v: Vec<Dec> = args.iter().map(|a| self.eval_dec(ov, ci, ri, a, coord, is_leaf)).collect();
                f.eval_dec(v)
            }
        }
    }

    /// Why part of a rule cell's expression gives empty (evaluator.py `rule_break`): a division
    /// whose divisor is empty, or a reference to another cube reading empty; the first in the
    /// expression, outer before inner, left before right. The cell is None when the divisor is
    /// not a single reference.
    pub fn rule_break(&self, sandbox: Option<u32>, ci: usize, ri: usize, coord: &[u32]) -> Option<(&'static str, Option<(usize, Vec<u32>)>)> {
        let guard = self.overlay_of(sandbox);
        let ov = guard.as_deref();
        let is_leaf = self.model.is_leaf_coord(ci, coord);
        let rule = &self.model.rule(ci, ri);
        // A lookup naming no element (4b.3a): its cell with NO_ELEMENT there (lookup_shown says what it read).
        let target = |fi: usize| {
            let rf = &rule.refs[fi];
            let mut cell = rf.cell(self.model.ndims(rf.cube), coord);
            for (p, node) in &rf.lookups {
                cell[*p] = self.lookup_eid(ov, ci, ri, node, self.model.cubes[rf.cube].dims[*p], coord).unwrap_or(NO_ELEMENT);
            }
            (rf.cube, cell)
        };
        fn walk<K: Key>(
            this: &Engine<K>, ov: Option<&Overlay<K>>, ci: usize, ri: usize, e: &Expr, coord: &[u32], is_leaf: bool,
            target: &dyn Fn(usize) -> (usize, Vec<u32>),
        ) -> Option<(&'static str, Option<(usize, Vec<u32>)>)> {
            match e {
                Expr::Call(f, args) => {
                    if matches!(f, Func::SafeDiv) {
                        let zero = match this.eval(ov, ci, ri, &args[1], coord, is_leaf) {
                            Some(q) => q.is_zero(),
                            None => this.eval_dec(ov, ci, ri, &args[1], coord, is_leaf).is_zero(),
                        };
                        if zero {
                            return Some(("division by empty", if let Expr::Ref(fi) = &args[1] { Some(target(*fi)) } else { None }));
                        }
                    }
                    if f.spec().existence == crate::functions::Existence::Branches {
                        // if: the condition, then only the branch taken (the reference's 50-digit test).
                        let taken = if this.eval_dec(ov, ci, ri, &args[0], coord, is_leaf).is_zero() { &args[2] } else { &args[1] };
                        return [&args[0], taken].into_iter().find_map(|a| walk(this, ov, ci, ri, a, coord, is_leaf, target));
                    }
                    args.iter().find_map(|a| walk(this, ov, ci, ri, a, coord, is_leaf, target))
                }
                Expr::Bin(_, l, r) => walk(this, ov, ci, ri, l, coord, is_leaf, target).or_else(|| walk(this, ov, ci, ri, r, coord, is_leaf, target)),
                Expr::Neg(x) => walk(this, ov, ci, ri, x, coord, is_leaf, target),
                Expr::Lookup(x, _) => walk(this, ov, ci, ri, x, coord, is_leaf, target),
                Expr::Date(i, _) => walk(this, ov, ci, ri, &Expr::Ref(*i), coord, is_leaf, target).or_else(|| {
                    // text that is not a date (4b.3)
                    let rf = &this.model.rule(ci, ri).refs[*i];
                    let cell = this.ref_cell(ov, ci, ri, *i, coord)?;
                    let text = this.text_at(ov, rf.cube, &cell)?;
                    crate::dates::serial(&crate::text::get(text)).is_none().then(|| ("not a date", Some(target(*i))))
                }),
                Expr::TextIs(i, ..) => walk(this, ov, ci, ri, &Expr::Ref(*i), coord, is_leaf, target),
                Expr::Ref(fi) if !this.model.rule(ci, ri).refs[*fi].lookups.is_empty() && {
                    let rf = &this.model.rule(ci, ri).refs[*fi];
                    rf.lookups.iter().any(|l| matches!(l.1, Expr::Ref(_)) && walk(this, ov, ci, ri, &l.1, coord, is_leaf, target).is_some())
                        || this.ref_cell(ov, ci, ri, *fi, coord).is_none()
                } => {
                    let rf = &this.model.rule(ci, ri).refs[*fi];
                    if let Some(found) = rf.lookups.iter().filter(|l| matches!(l.1, Expr::Ref(_))).find_map(|l| walk(this, ov, ci, ri, &l.1, coord, is_leaf, target)) {
                        return Some(found);
                    }
                    Some(("lookup names no element", Some(target(*fi))))
                }
                Expr::Ref(fi) if !this.model.rule(ci, ri).refs[*fi].same_cube && this.model.rule(ci, ri).refs[*fi].held == 0 => {
                    let v = this.read_ref(ov, ci, ri, *fi, coord, is_leaf);
                    if v.map_or(true, |q| q.is_zero()) {
                        Some(("empty lookup", Some(target(*fi))))
                    } else {
                        None
                    }
                }
                _ => None,
            }
        }
        walk(self, ov, ci, ri, &rule.expr, coord, is_leaf, &target)
    }

    // ----- lookups (4b.3a) -------------------------------------------------------------
    /// What each lookup of reference fi reads at the rule cell: the element, or why none, as
    /// explain shows it (evaluator.py _cell_names): no parent, no element: empty, or the text.
    pub fn lookup_shown(&self, sandbox: Option<u32>, ci: usize, ri: usize, fi: usize, coord: &[u32]) -> Vec<(usize, Result<u32, String>)> {
        let guard = self.overlay_of(sandbox);
        let ov = guard.as_deref();
        let rf = &self.model.rule(ci, ri).refs[fi];
        rf.lookups.iter().map(|(p, node)| {
            let d = self.model.cubes[rf.cube].dims[*p];
            if let Some(e) = self.lookup_eid(ov, ci, ri, node, d, coord) {
                return (*p, Ok(e));
            }
            let why = match node {
                Expr::Ref(i) => {
                    let inner = &self.model.rule(ci, ri).refs[*i];
                    match self.ref_cell(ov, ci, ri, *i, coord) {
                        Some(cell) if self.model.cell_type(inner.cube, &cell).text => match self.text_at(ov, inner.cube, &cell) {
                            Some(id) => format!("no element: \"{}\"", crate::text::get(id)),
                            None => "no element: empty".to_string(),
                        },
                        Some(cell) => match self.read_q(ov, inner.cube, &cell) {
                            Some(q) => format!("no element: {}", q_to_dec(q).quantize_exp(-(self.model.cell_type(inner.cube, &cell).scale as i64)).to_py_string()),
                            None => "no element: empty".to_string(),
                        },
                        None => "no element: empty".to_string(),
                    }
                }
                _ => "no parent".to_string(),
            };
            (*p, Err(why))
        }).collect()
    }

    /// A text cell rules read, as the sandbox (or the base) sees it.
    pub fn text_at(&self, ov: Option<&Overlay<K>>, c: usize, coord: &[u32]) -> Option<u32> {
        if let Some(t) = ov.and_then(|o| o.texts.get(&(c, coord.to_vec()))) {
            return *t;
        }
        self.texts[c].get(coord).copied()
    }

    /// Dec 11: the element of global dimension `d` whose name is `name` (normalised; no alias),
    /// from the hashed names, not a scan of the dimension (Api::element_holds, once per parent
    /// a load grows: a scan made a 100K-element move load 2.5 s slower).
    pub(crate) fn element_by_name(&self, d: usize, name: &str) -> Option<u32> {
        self.names.get(d)?.get(&crate::meta::normalise(name)).copied()
    }

    /// The element of global dimension `d` a name gives: by name, then by alias (model.py
    /// Dimension.resolve).
    fn element_named(&self, d: usize, name: &str) -> Option<u32> {
        let key = crate::meta::normalise(name);
        self.names[d].get(&key).or_else(|| self.aliases[d].get(&key)).copied()
    }

    /// Dec 10: whether a text cell a rule looks an element of a dimension `dims` marks up by
    /// (Model::rule_looks_up: the cubes its references read, at the elements they fix) names one of
    /// `names` (normalised), in the base or in any sandbox on this engine; or a number names one
    /// (a whole number's digits). False: renaming those elements changes no lookup.
    pub fn lookups_name(&self, dims: &[bool], names: &std::collections::HashSet<String>) -> bool {
        if names.is_empty() {
            return false;
        }
        if names.iter().any(|n| n.trim().parse::<i64>().is_ok()) {
            return true;
        }
        let m = &self.model;
        let mut reads: Vec<(usize, Vec<(usize, u32)>)> = Vec::new();
        for c in &m.cubes {
            for r in &c.rules {
                let mut push = |i: usize| {
                    let rf = &r.refs[i];
                    reads.push((rf.cube, rf.overrides.clone()));
                };
                fn refs(e: &Expr, cube: &[usize], dims: &[bool], out: &mut dyn FnMut(usize)) {
                    match e {
                        Expr::Lookup(x, p) => match &**x {
                            Expr::Ref(i) if dims[cube[*p]] => out(*i),
                            other => refs(other, cube, dims, out),
                        },
                        Expr::Bin(_, l, r) => {
                            refs(l, cube, dims, out);
                            refs(r, cube, dims, out);
                        }
                        Expr::Neg(x) => refs(x, cube, dims, out),
                        Expr::Call(_, a) => a.iter().for_each(|x| refs(x, cube, dims, out)),
                        _ => {}
                    }
                }
                refs(&r.expr, &c.dims, dims, &mut push);
                for rf in &r.refs {
                    for (p, node) in &rf.lookups {
                        if let Expr::Ref(i) = node {
                            if dims[m.cubes[rf.cube].dims[*p]] {
                                push(*i);
                            }
                        }
                    }
                }
            }
        }
        let names_it = |id: u32| names.contains(&crate::meta::normalise(&crate::text::get(id)));
        let at = |coord: &[u32], fixed: &[(usize, u32)]| fixed.iter().all(|&(p, e)| coord.get(p) == Some(&e));
        reads.iter().any(|(c, fixed)| {
            self.texts.get(*c).is_some_and(|t| t.iter().any(|(coord, &id)| at(coord, fixed) && names_it(id)))
                || self.overlays.values().any(|o| o.lock().texts.iter().any(|((oc, coord), id)| oc == c && at(coord, fixed) && id.is_some_and(names_it)))
        })
    }

    /// Dec 10: an element of global dimension `d` renamed in place (a rename taken as a label):
    /// the model's name and the name index.
    pub fn rename_element(&mut self, d: usize, old: &str, new: &str) {
        let key = crate::meta::normalise(old);
        let Some(e) = self.model.dims[d].names.iter().position(|n| crate::meta::normalise(n) == key) else { return };
        if self.names[d].get(&key) == Some(&(e as u32)) {
            self.names[d].remove(&key);
        }
        self.names[d].insert(crate::meta::normalise(new), e as u32);
        self.model.dims[d].names[e] = new.to_string();
    }

    /// The committed alias values of a dimension (normalised value, element), from the Api.
    pub fn set_aliases(&mut self, d: usize, values: FxHashMap<String, u32>) {
        if d < self.aliases.len() && self.aliases[d] != values {
            self.aliases[d] = values;
            self.epoch += 1;
            self.clear_cache();
        }
    }

    /// The element a lookup names at the rule cell (rules.py element_named): parent() by the
    /// map; a text by name or alias; a whole number by its digits. None: no element.
    fn lookup_eid(&self, ov: Option<&Overlay<K>>, ci: usize, ri: usize, node: &Expr, d: usize, coord: &[u32]) -> Option<u32> {
        match node {
            Expr::Parent(p, up, _) => up.get(coord[*p] as usize).copied().filter(|&e| e != NO_ELEMENT),
            Expr::Ref(i) => {
                let rf = &self.model.rule(ci, ri).refs[*i];
                let cell = self.ref_cell(ov, ci, ri, *i, coord)?;
                if self.model.cell_type(rf.cube, &cell).text {
                    let id = self.text_at(ov, rf.cube, &cell)?;
                    return self.element_named(d, &crate::text::get(id));
                }
                let q = self.read_q(ov, rf.cube, &cell)?;
                if q.n % q.d != 0 {
                    return None;
                }
                self.element_named(d, &(q.n / q.d).to_string())
            }
            _ => unreachable!("a lookup is a reference or parent()"),
        }
    }

    /// The cell reference fi reads from a rule cell; None where a lookup names no element.
    pub fn ref_cell(&self, ov: Option<&Overlay<K>>, ci: usize, ri: usize, fi: usize, coord: &[u32]) -> Option<Vec<u32>> {
        let rf = &self.model.rule(ci, ri).refs[fi];
        let mut t = rf.cell(self.model.ndims(rf.cube), coord);
        for (p, node) in &rf.lookups {
            t[*p] = self.lookup_eid(ov, ci, ri, node, self.model.cubes[rf.cube].dims[*p], coord)?;
        }
        Some(t)
    }

    /// A text read as a date's day number (4b.3, rules.py date_value): None where the text is
    /// empty or not a date.
    fn date_of(&self, ov: Option<&Overlay<K>>, ci: usize, ri: usize, fi: usize, coord: &[u32]) -> Option<i64> {
        let rf = &self.model.rule(ci, ri).refs[fi];
        let cell = self.ref_cell(ov, ci, ri, fi, coord)?;
        crate::dates::serial(&crate::text::get(self.text_at(ov, rf.cube, &cell)?))
    }

    /// The value of a text comparison (rules.py text_matches): 1 where the text read equals the
    /// name, else 0; negated for <>.
    fn text_is(&self, ov: Option<&Overlay<K>>, ci: usize, ri: usize, fi: usize, name: &str, negate: bool, coord: &[u32]) -> i64 {
        let rf = &self.model.rule(ci, ri).refs[fi];
        let same = self.ref_cell(ov, ci, ri, fi, coord)
            .and_then(|cell| self.text_at(ov, rf.cube, &cell))
            .is_some_and(|id| crate::meta::normalise(&crate::text::get(id)) == crate::meta::normalise(name));
        (same != negate) as i64
    }

    /// Text cells rules read changed, in the base (None) or a sandbox (4b.3a): keep them and
    /// recalculate what reads them. Cubes no rule reads as text are skipped. Every engine starts
    /// without text (load, derive) and is given it here, so this is what makes the rule cells
    /// text drives, not the bulk build.
    pub fn write_texts(&mut self, sandbox: Option<u32>, writes: Vec<(usize, Vec<u32>, Option<u32>)>) -> Result<PropStats, String> {
        if let Some(id) = sandbox {
            // A sandbox's text needs the engine only shared.
            return self.write_texts_in(id, writes).map_err(|r| {
                self.overflow = r.overflow;
                r.why
            });
        }
        let mut changed = Vec::new();
        for (c, coord, v) in writes {
            if !self.reads_text.get(c).copied().unwrap_or(false) {
                continue;
            }
            let k = K::pack(&self.cubes[c].packer, &coord);
            match sandbox {
                None => {
                    let old = self.texts[c].get(&coord).copied();
                    if old == v {
                        continue;
                    }
                    self.versions.record_text(c, &coord, old);
                    for o in self.overlays.values() {
                        o.lock().texts.entry((c, coord.clone())).or_insert(old); // sandboxes keep seeing the old text
                    }
                    match v {
                        Some(t) => self.texts[c].insert(coord, t),
                        None => self.texts[c].remove(&coord),
                    };
                }
                Some(_) => unreachable!("a sandbox's text goes to write_texts_in"),
            }
            changed.push((c, k));
        }
        let mut stats = PropStats::default();
        if changed.is_empty() {
            return Ok(stats);
        }
        self.epoch += 1;
        self.clear_cache();
        self.propagate(sandbox, changed, &mut stats).map_err(|_| RULE_TOO_LARGE.to_string())?;
        Ok(stats)
    }

    /// Text written into a sandbox: kept in its overlay for the rules that read text, and the
    /// cells reading it worked out again there. Base reads and their cache are untouched.
    pub fn write_texts_in(&self, id: u32, writes: Vec<(usize, Vec<u32>, Option<u32>)>) -> Result<PropStats, Refused> {
        let lock = self.overlays.get(&id).ok_or_else(|| format!("no sandbox {id}"))?.clone();
        let mut o = lock.lock();
        let mut changed = Vec::new();
        for (c, coord, v) in writes {
            if !self.reads_text.get(c).copied().unwrap_or(false) {
                continue;
            }
            let k = K::pack(&self.cubes[c].packer, &coord);
            if self.text_at(Some(&o), c, &coord) == v {
                continue;
            }
            o.texts.insert((c, coord), v);
            changed.push((c, k));
        }
        let mut stats = PropStats::default();
        if changed.is_empty() {
            return Ok(stats);
        }
        self.propagate_in(&mut o, changed, &mut stats, self.abortable)
            .map_err(|overflow| Refused { why: RULE_TOO_LARGE.to_string(), overflow })?;
        Ok(stats)
    }

    fn read_ref(&self, ov: Option<&Overlay<K>>, ci: usize, ri: usize, fi: usize, coord: &[u32], is_leaf: bool) -> Option<Q> {
        let rf = &self.model.rule(ci, ri).refs[fi];
        let tc = rf.cube;
        let n = self.model.ndims(tc);
        if !rf.lookups.is_empty() || rf.text {
            let cell = self.ref_cell(ov, ci, ri, fi, coord)?;
            if self.model.cell_type(tc, &cell).text {
                // a text read is non-empty where it holds text (its value is never a number)
                return self.text_at(ov, tc, &cell).map(|_| Q::new(1, 1));
            }
            return self.read_q(ov, tc, &cell);
        }
        let mut t = [0u32; MAXD];
        if rf.same_cube {
            t[..n].copy_from_slice(coord);
        } else {
            for &(rp, mp) in &rf.shared {
                t[rp] = coord[mp];
            }
        }
        for &(p, e) in &rf.overrides {
            t[p] = e;
        }
        if is_leaf && rf.same_cube {
            if let Some(&vi) = self.cubes[ci].rule_views.get(&(ri, fi)).filter(|&&vi| {
                !self.cubes[ci].views[vi].broken && ov.is_none_or(|o| !o.deltas[ci][vi].broken && !self.later_steps(o).any(|s| s[ci][vi].broken))
            }) {
                let cs = &self.cubes[ci];
                let key = K::pack(&cs.packer, &t[..n]);
                let mut raw = cs.views[vi].data.get(&key).copied().unwrap_or(0);
                if let Some(o) = ov {
                    raw += o.deltas[ci][vi].data.get(&key).copied().unwrap_or(0);
                    for s in self.later_steps(o) {
                        raw += s[ci][vi].data.get(&key).copied().unwrap_or(0);
                    }
                }
                return self.fixed_q(tc, &t[..n], raw as i128, cs.views[vi].scale);
            }
        }
        self.read_q(ov, tc, &t[..n])
    }

    /// Exact value of any cell, without the public read cache.
    pub fn read_q(&self, ov: Option<&Overlay<K>>, cube: usize, coord: &[u32]) -> Option<Q> {
        assert!(self.worked != Worked::Waiting, "an engine read before it was given its text cells (load_waiting without give_texts)");
        let is_leaf = self.model.is_leaf_coord(cube, coord);
        let rule = self.model.winning(cube, coord, is_leaf);
        if let Some(ri) = rule.filter(|&ri| self.stets(ov, cube, ri, coord, is_leaf)) {
            // stet (4b.2c): a leaf holds its input; a total consolidates.
            if is_leaf {
                let raw = self.held_raw(ov, cube, coord);
                let _ = ri;
                return self.stored_value(cube, coord, raw);
            }
        } else if let Some(ri) = rule {
            if is_leaf && self.model.cubes[cube].rules[ri].materialise {
                return self.stored(ov, cube, coord);
            }
            // A leaf rule cell that is not stored (a float) exists only where its condition holds.
            if is_leaf && !self.cond_holds(ov, cube, ri, &self.model.cubes[cube].rules[ri].cond, coord) {
                return None;
            }
            return self.eval_rule_q(ov, cube, ri, coord, is_leaf);
        }
        if is_leaf {
            return self.stored(ov, cube, coord);
        }
        if self.model.cell_type(cube, coord).float {
            return None;
        }
        let (sum, scale, den) = match ov.map_or(self.total_memo.as_ref(), |o| o.memo.as_ref()) {
            Some(memo) => {
                let shard = memo.shard(cube, coord);
                let known = shard.lock().get(&(cube, coord.to_vec())).copied();
                match known {
                    Some(t) => t,
                    None => {
                        let (sum, scale, den, ..) = self.sum(ov, cube, coord);
                        shard.lock().insert((cube, coord.to_vec()), (sum, scale, den));
                        (sum, scale, den)
                    }
                }
            }
            None => {
                let (sum, scale, den, ..) = self.sum(ov, cube, coord);
                (sum, scale, den)
            }
        };
        self.fixed_q_over(cube, coord, sum, scale, den)
    }

    /// Weighted sum of the leaves under a consolidated coordinate, from the smallest view able
    /// to answer, or the leaf store. Returns the sum, the scale it is at, the source's name and
    /// its size. A leaf scan of a total whose leaves share one scale (the usual case) is one
    /// scan; a total mixing scales is summed one scale group at a time. Under fractional
    /// weights the sum is of integer numerators, over the returned common denominator.
    pub fn sum(&self, ov: Option<&Overlay<K>>, cube: usize, g: &[u32]) -> (i128, u32, i128, String, usize) {
        let start = Instant::now();
        let cs = &self.cubes[cube];
        let n = g.len();
        let tables: Vec<_> = (0..n).map(|p| self.model.dim(cube, p).weight_table(g[p])).collect();
        let den = tables.iter().fold(1i128, |d, t| d.checked_mul(t.den as i128).expect("weight denominator overflow"));
        let (mut best, alt) = self.pick_source(cube, g);
        // A sandbox whose delta of that view broke reads from the leaf store instead.
        if let (Some(o), Some(b)) = (ov, best) {
            if o.deltas[cube][b].broken || self.later_steps(o).any(|s| s[cube][b].broken) {
                best = None;
            }
        }
        let source = best.map(|i| &cs.views[i].data);
        let (name, size) = self.source_desc(cube, best, g);
        let packer = &cs.packer;
        let term = |k: K, v: i64| -> i128 {
            let mut w = v as i128;
            for (p, t) in tables.iter().enumerate() {
                let x = t.num[k.get(packer, p) as usize];
                if x == 0 {
                    return 0;
                }
                w *= x as i128;
            }
            w
        };
        let (total, scale, visited) = match source {
            Some(view) if view.len() >= PAR_MIN => (view.par_iter().map(|(k, v)| term(*k, *v)).sum(), cs.views[best.unwrap()].scale, size),
            Some(view) => (view.iter().map(|(k, v)| term(*k, *v)).sum(), cs.views[best.unwrap()].scale, size),
            None => {
                let lw = self.leaf_weights(cube, g);
                let mask = self.model.total_scales(cube, g);
                if mask.count_ones() <= 1 {
                    let scale = if mask == 0 { self.model.cubes[cube].default_type.store_scale() } else { mask.trailing_zeros() };
                    let (s, v) = cs.leaf.weighted_sum(&dim_weights(self, cube, &lw));
                    (s, scale, v)
                } else {
                    let top = 31 - mask.leading_zeros();
                    let (mut sum, mut seen) = (0i128, 0);
                    for (s, restrict) in self.model.scale_groups(cube, g) {
                        let (part, v) = self.restricted_sum(cube, &lw, &restrict);
                        sum += part * pow10(top - s);
                        seen += v;
                    }
                    (sum, top, seen)
                }
            }
        };
        let total = match ov {
            None => total,
            // A view's delta view is in the view's shape and scale.
            // So are the shared history's steps from the sandbox's version on.
            Some(o) if best.is_some() => {
                let b = best.unwrap();
                let steps: i128 = self.later_steps(o).map(|s| s[cube][b].data.iter().map(|(k, v)| term(*k, *v)).sum::<i128>()).sum();
                total + steps + o.deltas[cube][b].data.iter().map(|(k, v)| term(*k, *v)).sum::<i128>()
            }
            // A leaf scan: each cell the sandbox sees differently, less the base's, at the sum's scale.
            // Its weight under the total first: a sandbox may see millions of cells differently
            // (rule results included), and most are not under the total, so the base's value is
            // looked up only for those that are (Dec 8 trial: 3.3M cells, 3 s a total before).
            Some(o) => {
                let mut extra = 0i128;
                for (k, v) in self.seen(o, cube).iter() {
                    let w = term(k, 1);
                    if w == 0 {
                        continue;
                    }
                    let d = v.unwrap_or(0) - cs.leaf.get(&k).unwrap_or(0);
                    if d == 0 {
                        continue;
                    }
                    let t = w * d as i128;
                    let mut c = [0u32; MAXD];
                    k.unpack(packer, &mut c[..n]);
                    if self.model.cell_type(cube, &c[..n]).float {
                        continue;
                    }
                    let s = self.model.store_scale(cube, &c[..n]);
                    debug_assert!(s <= scale);
                    extra += t * pow10(scale - s);
                }
                total + extra
            }
        };
        self.record_read(cube, g, best, visited, alt, start.elapsed().as_nanos() as u64);
        (total, scale, den, name, size)
    }

    /// A leaf scan over the leaves of one scale group: each restricted type dimension keeps
    /// only its leaves typed at the group's scale (or untyped ones).
    fn restricted_sum(&self, cube: usize, lw: &[std::sync::Arc<LeafWeights>], restrict: &[(usize, Option<u32>)]) -> (i128, usize) {
        let owned: Vec<(usize, Vec<i32>, Vec<u32>)> = restrict
            .iter()
            .map(|&(p, s)| {
                let dim = self.model.dim(cube, p);
                let keep = |x: u32| match (dim.ntype[x as usize], s) {
                    (Some(t), Some(s)) => !t.float && t.store_scale() == s,
                    (None, None) => true,
                    _ => false,
                };
                let mut table = lw[p].table.num.clone();
                for &x in &dim.leaves {
                    if !keep(x) {
                        table[x as usize] = 0;
                    }
                }
                let nonzero = lw[p].nonzero.iter().copied().filter(|&x| keep(x)).collect();
                (p, table, nonzero)
            })
            .collect();
        let mut w = dim_weights(self, cube, lw);
        for (p, table, nonzero) in &owned {
            w[*p] = DimWeights { table, all_ones: false, nonzero, leaves: w[*p].leaves };
        }
        self.cubes[cube].leaf.weighted_sum(&w)
    }

    /// Cells a leaf scan reads for a total once chunks outside it are skipped.
    /// (Estimated: key ranges the scan skips are assumed to hold an even share of cells.)
    fn leaf_cells(&self, cube: usize, g: &[u32]) -> usize {
        // Dec 11: the estimate reads a dimension's weights only where the store chunks on it;
        // elsewhere it needs the leaves under g, which g's own subtree gives (Dim::weights_under),
        // not a table as long as the dimension (a grid of totals built one per cell).
        let store = &self.cubes[cube].leaf;
        let no_cached = std::env::var("NIISA_NO_CACHED_ESTIMATE").is_ok_and(|v| v == "1");
        let cached: Vec<Option<std::sync::Arc<LeafWeights>>> =
            (0..g.len()).map(|p| if no_cached { None } else { self.model.dim(cube, p).cached_leaf_weights(g[p]) }).collect();
        let sparse: Vec<Option<(Vec<u32>, bool)>> = (0..g.len()).map(|p| {
            if store.chunk_pos.contains(&p) || cached[p].is_some() {
                return None;
            }
            let dim = self.model.dim(cube, p);
            let (w, den) = dim.weights_under(g[p]);
            let leaves: Vec<(u32, i32)> = w.into_iter().filter(|&(x, _)| dim.is_leaf[x as usize]).collect();
            let all_ones = den == 1 && leaves.len() == dim.leaves.len() && leaves.iter().all(|&(_, n)| n == 1);
            Some((leaves.into_iter().map(|(x, _)| x).collect(), all_ones))
        }).collect();
        let full: Vec<Option<std::sync::Arc<LeafWeights>>> =
            (0..g.len()).map(|p| sparse[p].is_none().then(|| cached[p].clone().unwrap_or_else(|| self.model.dim(cube, p).leaf_weights(g[p])))).collect();
        let dw: Vec<DimWeights> = (0..g.len()).map(|p| {
            let leaves = self.model.dim(cube, p).leaves.len();
            match (&sparse[p], &full[p]) {
                (Some((nonzero, all_ones)), _) => DimWeights { table: &[], all_ones: *all_ones, nonzero, leaves },
                (None, Some(w)) => DimWeights { table: &w.table.num, all_ones: w.all_ones, nonzero: &w.nonzero, leaves },
                (None, None) => unreachable!(),
            }
        }).collect();
        let n = store.scan_estimate(&dw);
        if std::env::var("NIISA_CHECK_PICK").is_ok_and(|v| v == "1") {
            let lw = self.leaf_weights(cube, g);
            let mut nz_old: Vec<Vec<u32>> = lw.iter().map(|w| w.nonzero.clone()).collect();
            let mut nz_new: Vec<Vec<u32>> = dw.iter().map(|w| w.nonzero.to_vec()).collect();
            nz_old.iter_mut().chain(nz_new.iter_mut()).for_each(|v| v.sort_unstable());
            assert!(nz_old == nz_new && lw.iter().zip(&dw).all(|(a, b)| a.all_ones == b.all_ones), "NIISA_CHECK_PICK: the leaves under a total differ");
            assert_eq!(n, store.scan_estimate(&dim_weights(self, cube, &lw)), "NIISA_CHECK_PICK: the scan estimate differs");
        }
        n
    }

    fn leaf_weights(&self, cube: usize, g: &[u32]) -> Vec<std::sync::Arc<LeafWeights>> {
        (0..g.len()).map(|p| self.model.dim(cube, p).leaf_weights(g[p])).collect()
    }

    /// The cheapest source for a total (a report view, or `None` for the leaf store), and the
    /// estimated cost in ns of the next cheapest, which is what a serving view saves against.
    fn pick_source(&self, cube: usize, g: &[u32]) -> (Option<usize>, f64) {
        let cs = &self.cubes[cube];
        let (view_rate, leaf_rate) = (cs.reads.view_rate(), cs.reads.leaf_rate());
        if PREFER_VIEWS.load(Ordering::Relaxed) {
            // Testing: answer from the smallest view that can, so views are checked on every read.
            let views = cs.views.iter().enumerate().filter(|(_, v)| v.report && !v.broken && v.can_answer(&self.model, cube, g));
            if let Some((i, _)) = views.min_by_key(|(_, v)| v.data.len()) {
                return (Some(i), f64::INFINITY);
            }
        }
        let mut best: (f64, Option<usize>) = (self.leaf_cells(cube, g) as f64 * leaf_rate, None);
        let mut alt = f64::INFINITY;
        for (i, v) in cs.views.iter().enumerate().filter(|(_, v)| v.report && !v.broken) {
            let cost = v.data.len() as f64 * view_rate;
            if cost < alt && v.can_answer(&self.model, cube, g) {
                if cost < best.0 {
                    alt = best.0;
                    best = (cost, Some(i));
                } else {
                    alt = cost;
                }
            }
        }
        (best.1, alt)
    }

    fn source_desc(&self, cube: usize, source: Option<usize>, g: &[u32]) -> (String, usize) {
        match source {
            Some(i) => (self.cubes[cube].views[i].name.clone(), self.cubes[cube].views[i].data.len()),
            None => ("leaf store".to_string(), self.leaf_cells(cube, g)),
        }
    }

    /// Which source would serve a total, and how many cells it holds, without reading it.
    pub fn source_of(&self, cube: usize, g: &[u32]) -> (String, usize) {
        let (best, _) = self.pick_source(cube, g);
        self.source_desc(cube, best, g)
    }

    /// Account one total's read: scan rates, what the serving view saved, or the shape of a
    /// read that no report view could answer.
    fn record_read(&self, cube: usize, g: &[u32], view: Option<usize>, cells: usize, alt_ns: f64, wall_ns: u64) {
        let cs = &self.cubes[cube];
        // Parallel scans are charged for every thread, to compare with per-thread update costs.
        let ns = if cells >= PAR_MIN { wall_ns * rayon::current_num_threads() as u64 } else { wall_ns };
        match view {
            Some(i) => {
                cs.reads.view_ns.fetch_add(ns, Ordering::Relaxed);
                cs.reads.view_cells.fetch_add(cells as u64, Ordering::Relaxed);
                let usage = &cs.views[i].usage;
                usage.served.fetch_add(1, Ordering::Relaxed);
                let alt = if alt_ns.is_finite() { alt_ns } else { 0.0 };
                usage.saved_ns.fetch_add((alt - ns as f64).max(0.0) as i64, Ordering::Relaxed);
            }
            None => {
                cs.reads.leaf_ns.fetch_add(ns, Ordering::Relaxed);
                cs.reads.leaf_cells.fetch_add(cells as u64, Ordering::Relaxed);
                let shape: Vec<Level> = g
                    .iter()
                    .enumerate()
                    .map(|(p, &e)| {
                        let dim = self.model.dim(cube, p);
                        match dim.tree_level(e).filter(|_| !dim.is_leaf[e as usize]) {
                            Some((h, depth)) => Level::Depth(h, depth),
                            None => Level::Leaf,
                        }
                    })
                    .collect();
                let mut misses = cs.reads.misses.lock().unwrap();
                let entry = misses.entry(shape).or_insert_with(|| Miss { reads: 0, ns: 0, sample: g.to_vec() });
                entry.reads += 1;
                entry.ns += ns;
            }
        }
    }

    // ----- adaptive view selection -----------------------------------------------------

    /// Re-choose report views from usage so far, without waiting for new views to be built.
    ///
    /// 1. Each report view's savings and update cost this window are folded into a history
    ///    that decays by `policy.decay` per window. Once a view has been watched for
    ///    `min_windows`, it is dropped when it is no longer read, or when its savings fall
    ///    below `1 - margin` times its cost.
    /// 2. If the views left (plus builds in progress) exceed the memory budget, those that
    ///    save least per byte are dropped.
    /// 3. Read shapes that kept falling back to leaf scans (also decayed) become candidates.
    ///    One is queued for a background build when its size (known from an earlier build,
    ///    or estimated from the input sample) lets it save `1 + margin` times its cost and
    ///    fits in what is left of the budget. `adapt_step` builds it.
    ///
    /// Rule views are never changed, and values are unaffected: only where reads are served
    /// from changes.
    pub fn adapt_plan(&mut self, policy: &AdaptPolicy) -> AdaptReport {
        let start = Instant::now();
        self.policy = policy.clone();
        let decay = policy.decay;
        let mut report = AdaptReport::default();

        // 1. Fold this window into each view's history, and drop views that stopped paying.
        let mut keep: Vec<Vec<bool>> = Vec::new();
        let mut survivors: Vec<(f64, usize, usize, ViewDecision)> = Vec::new(); // value per byte first
        let mut ns_per_update = Vec::new();
        for (ci, cs) in self.cubes.iter_mut().enumerate() {
            let (timed_ns, timed) = cs.views.iter().fold((0u64, 0u64), |a, v| (a.0 + v.usage.timed_ns, a.1 + v.usage.timed_pushes));
            let rate = if timed < 100_000 { DEFAULT_NS_PER_UPDATE } else { timed_ns as f64 / timed as f64 };
            if timed >= 100_000 {
                report.ns_per_update = report.ns_per_update.max(rate);
            }
            ns_per_update.push(rate);
            cs.changes_seen = cs.changes_seen * decay + cs.base_changes as f64;
            let mut flags = vec![true; cs.views.len()];
            for (i, v) in cs.views.iter_mut().enumerate().filter(|(_, v)| v.report) {
                let h = &mut v.history;
                h.reads = h.reads * decay + v.usage.served.load(Ordering::Relaxed) as f64;
                h.saved_ms = h.saved_ms * decay + v.usage.saved_ns.load(Ordering::Relaxed) as f64 / 1e6;
                h.cost_ms = h.cost_ms * decay + v.usage.pushes as f64 * rate / 1e6;
                h.windows += 1;
                let mut d = ViewDecision {
                    name: v.name.clone(),
                    cells: v.data.len(),
                    bytes: v.data.allocation_size(),
                    reads: h.reads,
                    saved_ms: h.saved_ms,
                    cost_ms: h.cost_ms,
                    note: String::new(),
                };
                if h.windows >= policy.min_windows {
                    if h.reads < 0.5 {
                        d.note = "not read".into();
                    } else if h.saved_ms < (1.0 - policy.margin) * policy.write_weight * h.cost_ms {
                        d.note = "costs more than it saves".into();
                    }
                }
                if d.note.is_empty() {
                    let value = (h.saved_ms - policy.write_weight * h.cost_ms) / d.bytes.max(1) as f64;
                    survivors.push((value, ci, i, d));
                } else {
                    flags[i] = false;
                    report.dropped.push(d);
                }
            }
            keep.push(flags);
        }

        // 2. Hold report views to the memory budget, dropping those that save least per byte.
        let reserved: usize = self.cubes.iter().flat_map(|cs| &cs.pending).map(|p| p.decision.bytes).sum();
        let mut used = reserved + survivors.iter().map(|s| s.3.bytes).sum::<usize>();
        survivors.sort_by(|a, b| a.0.total_cmp(&b.0));
        for (_, ci, i, mut d) in survivors {
            if used > policy.view_budget_bytes {
                used -= d.bytes;
                d.note = "over memory budget".into();
                keep[ci][i] = false;
                report.dropped.push(d);
            } else {
                report.kept.push(d);
            }
        }
        for (ci, flags) in keep.iter().enumerate() {
            self.remove_views(ci, flags);
        }

        // 3. Queue background builds for the read shapes that kept missing.
        let mut free = policy.view_budget_bytes.saturating_sub(used);
        for ci in 0..self.cubes.len() {
            let n = self.model.ndims(ci);
            let cs = &mut self.cubes[ci];
            let window: Vec<(Vec<Level>, Miss)> = cs.reads.misses.lock().unwrap().drain().collect();
            for m in cs.misses_seen.values_mut() {
                m.reads *= decay;
                m.ns *= decay;
            }
            for (shape, miss) in window {
                let seen = cs.misses_seen.entry(shape).or_insert_with(|| SeenMiss { reads: 0.0, ns: 0.0, sample: Vec::new() });
                seen.reads += miss.reads as f64;
                seen.ns += miss.ns as f64;
                seen.sample = miss.sample;
            }
            cs.misses_seen.retain(|_, m| m.reads >= 0.25);
            let mut candidates: Vec<(Vec<Level>, f64, f64, Vec<u32>)> = cs
                .misses_seen
                .iter()
                .filter(|(_, m)| m.reads >= policy.min_reads)
                .map(|(s, m)| (s.clone(), m.reads, m.ns, m.sample.clone()))
                .collect();
            candidates.sort_by(|a, b| b.2.total_cmp(&a.2).then_with(|| format!("{:?}", a.0).cmp(&format!("{:?}", b.0))));
            let cost_ms = cs.changes_seen * ns_per_update[ci] / 1e6;
            let view_rate = cs.reads.view_rate();
            let reports = cs.views.iter().filter(|v| v.report).count();
            let mut queued = 0;
            for (shape, reads, ns, sample) in candidates {
                let cs = &self.cubes[ci];
                if cs.pending.iter().any(|p| covers(&p.view.levels, &shape)) {
                    continue; // a view being built will answer these reads
                }
                let name = format!("adaptive {}", self.shape_name(ci, &shape));
                let view = View::new(&self.model, ci, name, true, shape.clone(), vec![None; n]);
                if view.scale_spread() > MAX_SCALE_SPREAD {
                    report.rejected.push(ViewDecision {
                        name: view.name.clone(), cells: 0, bytes: 0, reads, saved_ms: 0.0, cost_ms,
                        note: format!("mixes scales {} to {}; not built", view.min_scale, view.scale),
                    });
                    continue;
                }
                let known = cs.known_cells.get(&shape).copied();
                let estimate = match known {
                    Some(k) => k,
                    None => self.counted_cells(ci, &view),
                };
                let cs = &self.cubes[ci];
                let mut d = ViewDecision {
                    name: view.name.clone(),
                    cells: estimate,
                    bytes: map_bytes::<K>(estimate),
                    reads,
                    saved_ms: (ns - reads * estimate as f64 * view_rate) / 1e6,
                    cost_ms,
                    note: String::new(),
                };
                if reports + cs.pending.len() >= policy.max_report_views || queued >= policy.max_builds {
                    d.note = "no room for more views".into();
                } else if d.saved_ms <= (1.0 + policy.margin) * policy.write_weight * d.cost_ms {
                    d.note = if known.is_some() {
                        "too large to pay for itself (size known from an earlier build)".into()
                    } else {
                        "estimated too large to pay for itself; not built".into()
                    };
                } else if d.bytes > free {
                    d.note = "over memory budget; not built".into();
                } else {
                    // The check a finished view must pass (see `finish_build`), made before
                    // building, so a view known to lose it is not rebuilt every window.
                    let leaf_cost = self.leaf_cells(ci, &sample) as f64 * cs.reads.leaf_rate();
                    if estimate as f64 * view_rate * (1.0 + policy.margin) >= leaf_cost {
                        d.note = "a leaf scan is about as cheap for these reads; not built".into();
                    }
                }
                if !d.note.is_empty() {
                    report.rejected.push(d);
                    continue;
                }
                free -= d.bytes;
                queued += 1;
                report.queued.push(d.clone());
                self.cubes[ci].pending.push(Pending { view, next_chunk: 0, cells_read: 0, decision: d, reads, ns, estimate, sample });
            }

            // Start a new usage window.
            let cs = &mut self.cubes[ci];
            for v in &mut cs.views {
                v.usage = ViewUsage::default();
            }
            cs.base_changes = 0;
        }
        self.summarise(&mut report);
        report.seconds = start.elapsed().as_secs_f64();
        report
    }

    /// Advance background view builds by about `max_cells` leaf cells (at least one chunk),
    /// finishing each view whose last chunk has been read. Reads and writes may run between
    /// steps; a view is only used for reads once it is finished.
    pub fn adapt_step(&mut self, max_cells: usize) -> AdaptStep {
        let start = Instant::now();
        let mut step = AdaptStep::default();
        let mut chunks = 0;
        for ci in 0..self.cubes.len() {
            let n = self.model.ndims(ci);
            while chunks == 0 || step.cells < max_cells {
                if self.cubes[ci].pending.is_empty() {
                    break;
                }
                // Budget left for this view: everything but it, built or reserved.
                let others = self.report_views().1
                    + self.cubes.iter().enumerate().flat_map(|(c, cs)| cs.pending.iter().skip((c == ci) as usize)).map(|p| p.decision.bytes).sum::<usize>();
                let room = self.policy.view_budget_bytes.saturating_sub(others);
                let CubeState { pending, leaf, packer, known_cells, .. } = &mut self.cubes[ci];
                let p = &mut pending[0];
                let (from, slots) = (p.next_chunk, leaf.chunk_slots());
                let mut to = from;
                while to < slots && (to == from || step.cells < max_cells) {
                    let cells = leaf.chunk_len(to);
                    step.cells += cells;
                    p.cells_read += cells;
                    to += 1;
                }
                chunks += to - from;
                p.view.fill_chunks(packer, leaf, n, from..to);
                p.next_chunk = to;
                if to == slots {
                    let p = pending.remove(0);
                    self.finish_build(ci, p, &mut step);
                } else if map_bytes::<K>(p.view.data.len()) > room {
                    // Already too big to fit: stop now rather than finish a view that cannot be kept.
                    let mut p = pending.remove(0);
                    let projected = p.view.data.len() * leaf.len() / p.cells_read.max(1);
                    known_cells.insert(p.view.levels.clone(), projected);
                    p.decision.cells = projected;
                    p.decision.bytes = map_bytes::<K>(projected);
                    p.decision.note = format!(
                        "stopped building after {} of {} chunks: over memory budget (estimated {} cells)",
                        to, slots, p.estimate
                    );
                    step.rejected.push(p.decision);
                }
            }
        }
        step.pending = self.pending_builds();
        step.seconds = start.elapsed().as_secs_f64();
        step
    }

    /// Re-choose views and build any new ones before returning.
    pub fn adapt(&mut self, policy: &AdaptPolicy) -> AdaptReport {
        let start = Instant::now();
        let mut report = self.adapt_plan(policy);
        let step = self.adapt_step(usize::MAX);
        report.added.extend(step.added);
        report.rejected.extend(step.rejected);
        self.summarise(&mut report);
        report.seconds = start.elapsed().as_secs_f64();
        report
    }

    /// For tests: every view holds exactly what a fresh build from the leaf store would, and
    /// every view under construction what a fresh build of the chunks it has read would.
    pub fn check_views(&self) -> Result<(), String> {
        for (ci, cs) in self.cubes.iter().enumerate() {
            let n = self.model.ndims(ci);
            let fresh = |v: &View<K>, upto: usize| {
                let mut f = View::new(&self.model, ci, String::new(), false, v.levels.clone(), v.filter.clone());
                f.fill_chunks(&cs.packer, &cs.leaf, n, 0..upto);
                f.data.retain(|_, x| *x != 0);
                f.data
            };
            for v in cs.views.iter().filter(|v| !v.broken) {
                if fresh(v, cs.leaf.chunk_slots()) != v.data {
                    return Err(format!("view {} differs from a fresh build", v.name));
                }
            }
            for p in cs.pending.iter().filter(|p| !p.view.broken) {
                let mut data = p.view.data.clone();
                data.retain(|_, x| *x != 0);
                if fresh(&p.view, p.next_chunk) != data {
                    return Err(format!("view {} differs from a fresh build of its first {} chunks", p.view.name, p.next_chunk));
                }
            }
            // Each sandbox's delta views: one per view, in the same shape, holding exactly the
            // sandbox's cells minus the base's.
            for (id, ov) in self.overlays.iter() {
                let ov = ov.lock();
                if ov.deltas[ci].len() != cs.views.len() {
                    return Err(format!("sandbox {id} has {} delta views for {} views", ov.deltas[ci].len(), cs.views.len()));
                }
                for (v, d) in cs.views.iter().zip(&ov.deltas[ci]) {
                    if v.broken || d.broken {
                        continue;
                    }
                    if d.levels != v.levels || d.filter != v.filter || d.scale != v.scale {
                        return Err(format!("sandbox {id}: delta view {} does not match view {}", d.name, v.name));
                    }
                    let mut f = v.empty_like();
                    for (k, x) in &ov.cells[ci] {
                        let delta = x.unwrap_or(0) - self.base_at(&ov, ci, k).unwrap_or(0);
                        if delta != 0 {
                            let mut c = [0u32; MAXD];
                            k.unpack(&cs.packer, &mut c[..n]);
                            f.push(&cs.packer, &c[..n], delta);
                        }
                    }
                    if f.data != d.data {
                        return Err(format!("sandbox {id}: delta view of {} differs from a fresh build", v.name));
                    }
                }
            }
            // The shared history's steps: one per pinned version, each as built afresh from its cells.
            if self.steps.len() != self.versions.pinned().len() {
                return Err(format!("{} steps for {} pinned versions", self.steps.len(), self.versions.pinned().len()));
            }
            for ((version, s), fresh) in self.steps.iter().zip(self.step_views(ci)) {
                for ((v, d), f) in cs.views.iter().zip(&s[ci]).zip(&fresh) {
                    if v.broken || d.broken {
                        continue;
                    }
                    if f.data != d.data {
                        return Err(format!("version {version}: step of view {} differs from a fresh build", v.name));
                    }
                }
            }
        }
        Ok(())
    }

    /// Views queued by `adapt_plan` and not yet finished.
    pub fn pending_builds(&self) -> usize {
        self.cubes.iter().map(|cs| cs.pending.len()).sum()
    }

    /// A built view is added only if its real size still pays (by the margin), it fits in the
    /// memory budget, and reads of its shape would be served from it with the margin to spare.
    fn finish_build(&mut self, ci: usize, p: Pending<K>, step: &mut AdaptStep) {
        let policy = self.policy.clone();
        let Pending { mut view, mut decision, reads, ns, estimate, sample, .. } = p;
        view.data.retain(|_, v| *v != 0);
        let cells = view.data.len();
        self.cubes[ci].known_cells.insert(view.levels.clone(), cells);
        let (view_rate, leaf_rate) = (self.cubes[ci].reads.view_rate(), self.cubes[ci].reads.leaf_rate());
        decision.cells = cells;
        decision.bytes = view.data.allocation_size();
        decision.saved_ms = (ns - reads * cells as f64 * view_rate) / 1e6;
        let used: usize = self
            .cubes
            .iter()
            .map(|cs| {
                cs.views.iter().filter(|v| v.report).map(|v| v.data.allocation_size()).sum::<usize>()
                    + cs.pending.iter().map(|p| p.decision.bytes).sum::<usize>()
            })
            .sum();
        if decision.saved_ms <= (1.0 + policy.margin) * policy.write_weight * decision.cost_ms {
            decision.note = format!("built, but too large to pay for itself (estimated {estimate} cells)");
        } else if used + decision.bytes > policy.view_budget_bytes {
            decision.note = format!("built, but over memory budget (estimated {} bytes)", map_bytes::<K>(estimate));
        } else {
            view.usage = ViewUsage::default();
            view.history = History { reads, saved_ms: decision.saved_ms.max(0.0), cost_ms: decision.cost_ms, windows: 0 };
            let levels = view.levels.clone();
            self.cubes[ci].views.push(view);
            let at = self.cubes[ci].views.len() - 1;
            let leaf_cost = self.leaf_cells(ci, &sample) as f64 * leaf_rate;
            if self.pick_source(ci, &sample).0 == Some(at) && cells as f64 * view_rate * (1.0 + policy.margin) < leaf_cost {
                // Reads of these shapes from before the view was ready are no longer misses.
                self.cubes[ci].misses_seen.retain(|shape, _| !covers(&levels, shape));
                self.cubes[ci].reads.misses.lock().unwrap().retain(|shape, _| !covers(&levels, shape));
                self.resync_overlays(ci);
                step.added.push(decision);
                return;
            }
            self.cubes[ci].views.pop();
            decision.note = "built, but a leaf scan is about as cheap for these reads".into();
        }
        step.rejected.push(decision);
    }

    /// Remove the views not flagged to keep, renumbering rule views' indexes.
    fn remove_views(&mut self, ci: usize, keep: &[bool]) {
        let cs = &mut self.cubes[ci];
        let mut renumber = vec![usize::MAX; cs.views.len()];
        let mut next = 0;
        for (i, slot) in renumber.iter_mut().enumerate() {
            if keep[i] {
                *slot = next;
                next += 1;
            }
        }
        let mut i = 0;
        cs.views.retain(|_| {
            i += 1;
            keep[i - 1]
        });
        for idx in cs.rule_views.values_mut() {
            *idx = renumber[*idx];
        }
        self.resync_overlays(ci);
    }

    fn summarise(&self, report: &mut AdaptReport) {
        (report.report_views, report.report_view_bytes) = self.report_views();
    }

    /// Report views across all cubes, and the bytes they hold.
    pub fn report_views(&self) -> (usize, usize) {
        let reports = self.cubes.iter().flat_map(|cs| cs.views.iter().filter(|v| v.report));
        (reports.clone().count(), reports.map(|v| v.data.allocation_size()).sum())
    }

    /// Cells of a view not yet built: a HyperLogLog count of the distinct keys the leaf cells
    /// project to, cached per shape until the leaf store changes size by a tenth. One parallel
    /// pass with no allocation per cell (about 15 ns per cell, like a mid-sized build step),
    /// within about 1% on skewed data, where estimates from a sample of cells were 2 to 10
    /// times too low.
    fn counted_cells(&mut self, ci: usize, view: &View<K>) -> usize {
        let len = self.cubes[ci].leaf.len();
        if let Some(&(cells, at)) = self.cubes[ci].counted_cells.get(&view.levels) {
            if len.abs_diff(at) * 10 <= at {
                return cells;
            }
        }
        let cells = self.count_cells(ci, view);
        self.cubes[ci].counted_cells.insert(view.levels.clone(), (cells, len));
        cells
    }

    /// For benchmarks: the counted size of every read shape seen missing so far, against the
    /// exact number of distinct keys it projects to, and how long the count took.
    pub fn size_check(&self) -> Vec<SizeCheck> {
        let mut out = Vec::new();
        for ci in 0..self.cubes.len() {
            let n = self.model.ndims(ci);
            let cs = &self.cubes[ci];
            let mut shapes: Vec<&Vec<Level>> = cs.misses_seen.keys().collect();
            shapes.sort_by_key(|s| format!("{s:?}"));
            for shape in shapes {
                let view = View::new(&self.model, ci, self.shape_name(ci, shape), true, shape.clone(), vec![None; n]);
                let t0 = Instant::now();
                let counted = self.count_cells(ci, &view);
                let count_ms = t0.elapsed().as_secs_f64() * 1e3;
                let packer = &cs.packer;
                let mut keys: Vec<K> = cs
                    .leaf
                    .par_iter()
                    .filter_map(|(k, v)| {
                        let mut c = [0u32; MAXD];
                        k.unpack(packer, &mut c[..n]);
                        let mut out = [0u32; MAXD];
                        (v != 0 && view.project(&c[..n], &mut out) != 0).then(|| K::pack(packer, &out[..n]))
                    })
                    .collect();
                keys.par_sort_unstable();
                keys.dedup();
                out.push(SizeCheck { cube: self.model.cubes[ci].name.clone(), shape: view.name, counted, exact: keys.len(), count_ms });
            }
        }
        out
    }

    fn count_cells(&self, ci: usize, view: &View<K>) -> usize {
        let cs = &self.cubes[ci];
        let n = self.model.ndims(ci);
        let packer = &cs.packer;
        let hll = cs
            .leaf
            .par_iter()
            .fold(Hll::default, |mut h, (k, v)| {
                if v != 0 {
                    let mut c = [0u32; MAXD];
                    k.unpack(packer, &mut c[..n]);
                    let mut out = [0u32; MAXD];
                    if view.project(&c[..n], &mut out) != 0 {
                        h.add(K::pack(packer, &out[..n]).to_u128());
                    }
                }
                h
            })
            .reduce(Hll::default, Hll::merge);
        (hll.count().round() as usize).min(cs.leaf.len())
    }

    /// Forget usage so far, for example after a bulk build, so the next adaptation sees only
    /// the workload that follows. Scan-rate calibration is kept.
    pub fn reset_usage(&mut self) {
        for cs in &mut self.cubes {
            for v in &mut cs.views {
                v.usage = ViewUsage::default();
                v.history = History::default();
            }
            cs.reads.misses.lock().unwrap().clear();
            cs.misses_seen.clear();
            cs.base_changes = 0;
            cs.changes_seen = 0.0;
        }
    }

    fn shape_name(&self, cube: usize, shape: &[Level]) -> String {
        shape
            .iter()
            .enumerate()
            .map(|(p, l)| {
                let dim = self.model.dim(cube, p);
                match l {
                    Level::Leaf => format!("{} leaf", dim.name),
                    Level::Depth(h, d) => format!("{} {} depth {}", dim.name, dim.hier_names[*h as usize], d),
                }
            })
            .collect::<Vec<_>>()
            .join(", ")
    }

    /// Public read: totals and ratios are cached until the next change anywhere.
    pub fn read(&self, cube: usize, coord: &[u32]) -> Option<Q> {
        let ov: Option<&Overlay<K>> = None;
        if self.model.is_leaf_coord(cube, coord) {
            return self.read_q(ov, cube, coord);
        }
        let key = (cube, K::pack(&self.cubes[cube].packer, coord));
        if let Some(&(epoch, v)) = self.cache.lock().unwrap().get(&key) {
            if epoch == self.epoch {
                self.cache_hits.fetch_add(1, Ordering::Relaxed);
                return v;
            }
        }
        let v = self.read_q(ov, cube, coord);
        self.cache.lock().unwrap().insert(key, (self.epoch, v));
        v
    }

    /// Cache a total's base value computed elsewhere (a bulk grid read), as `read` would.
    pub fn cache_put(&self, cube: usize, coord: &[u32], v: Option<Q>) {
        let key = (cube, K::pack(&self.cubes[cube].packer, coord));
        self.cache.lock().unwrap().insert(key, (self.epoch, v));
    }

    pub fn clear_cache(&self) {
        self.cache.lock().unwrap().clear();
    }

    // ----- writes and propagation ------------------------------------------------------
    fn apply_leaf(&mut self, ci: usize, k: K, coord: &[u32], new: Option<i64>) -> i64 {
        let before = self.cubes[ci].leaf.get(&k);
        if before != new {
            self.versions.record(ci, k, before);
            pin_overlays(&self.overlays, &self.cubes[ci].packer, ci, k, coord, before, new);
            push_steps(&mut self.steps, &self.cubes[ci].packer, ci, coord, new.unwrap_or(0) - before.unwrap_or(0));
        }
        let cs = &mut self.cubes[ci];
        let old = before.unwrap_or(0);
        match new {
            None => {
                cs.leaf.remove(&k);
            }
            Some(v) => {
                cs.leaf.insert(k, v);
            }
        }
        let delta = new.unwrap_or(0) - old;
        if delta != 0 {
            cs.base_changes += 1;
            let chunk = cs.leaf.chunk_id(k);
            let CubeState { packer, views, pending, .. } = cs;
            for v in views.iter_mut() {
                v.push(packer, coord, delta);
            }
            for p in pending.iter_mut().filter(|p| chunk < p.next_chunk) {
                p.view.push(packer, coord, delta);
            }
            self.epoch += 1;
        }
        delta
    }

    /// Validate and apply input writes, then propagate. Values are decimal strings.
    pub fn write_batch(&mut self, writes: &[(usize, Vec<u32>, String)]) -> Result<PropStats, String> {
        let parsed = self.parse_writes(writes)?;
        self.write_parsed(parsed)
    }

    /// write_batch with each value a decimal (None clears), not text: a value at its cell's scale
    /// goes in by its digits (fix 3, Nov 28: loads turned every value into text and back).
    pub fn write_batch_dec(&mut self, writes: Vec<(usize, Vec<u32>, Option<crate::dec::Dec>)>) -> Result<PropStats, String> {
        let parsed = self.parse_decs(writes)?;
        self.write_parsed(parsed)
    }

    /// write_batch_dec's checks and conversion: each value as the stored integer of the cell
    /// that holds the input, exactly as parse_writes gives it for the value's text.
    fn parse_decs(&self, writes: Vec<(usize, Vec<u32>, Option<crate::dec::Dec>)>) -> Result<Vec<(usize, Vec<u32>, i64)>, String> {
        if writes.len() >= par_store_min() && !serial_store() {
            // Dec 26 (0.2 item 2): a big batch is checked on every core; the first refused cell in
            // the batch's order is the error, as one at a time.
            let parsed: Vec<Result<(usize, Vec<u32>, i64), String>> = writes.into_par_iter().map(|(ci, coord, d)| self.parse_dec(ci, coord, d)).collect();
            if let Some(i) = parsed.iter().position(|r| r.is_err()) {
                return Err(parsed.into_iter().nth(i).unwrap().unwrap_err());
            }
            return Ok(parsed.into_par_iter().map(|r| r.unwrap()).collect());
        }
        let mut parsed = Vec::with_capacity(writes.len());
        for (ci, coord, d) in writes {
            parsed.push(self.parse_dec(ci, coord, d)?);
        }
        Ok(parsed)
    }

    /// One write of parse_decs.
    fn parse_dec(&self, ci: usize, coord: Vec<u32>, d: Option<crate::dec::Dec>) -> Result<(usize, Vec<u32>, i64), String> {
        use num_traits::ToPrimitive;
        {
            let (hc, t) = self.input_cell(ci, &coord)?;
            if t.float {
                return Err("float inputs are not supported by the spike".into());
            }
            let v = match &d {
                None => 0,
                Some(d) => {
                    let quick = (d.exp == -(t.scale as i64)).then(|| d.coef.to_i128()).flatten()
                        .and_then(|v| v.checked_mul(pow10(t.store_scale() - t.scale))).and_then(|v| i64::try_from(v).ok());
                    match quick {
                        Some(v) => v,
                        None => {
                            let text = d.plain();
                            let v = crate::num::parse_scaled(&text, t.scale)? * pow10(t.store_scale() - t.scale);
                            i64::try_from(v).map_err(|_| format!("{} = {} does not fit its type fixed({}) (at most {} digits before the point)",
                                                                 self.model.names(hc, &coord), text, t.scale, 18 - t.store_scale()))?
                        }
                    }
                }
            };
            Ok((hc, coord, v))
        }
    }

    /// The cell an input to (ci, coord) is held in, and its type; refused off a leaf or under a
    /// rule that does not stet (as parse_writes).
    fn input_cell(&self, ci: usize, coord: &[u32]) -> Result<(usize, crate::model::NType), String> {
        if !self.model.is_leaf_coord(ci, coord) {
            return Err(format!("{} is not a leaf cell", self.model.names(ci, coord)));
        }
        let hc = match self.model.winning(ci, coord, true) {
            Some(ri) if self.model.rule(ci, ri).stet_ref.is_some() => self.model.cubes[ci].held.expect("a companion"),
            Some(ri) => return Err(format!("{} is calculated by rule {}", self.model.names(ci, coord), self.model.rule(ci, ri).name)),
            None => ci,
        };
        Ok((hc, self.model.cell_type(hc, coord)))
    }

    /// Apply new values to a cube's leaf store in one batch (sorted, chunks in parallel), record
    /// the old ones (versions, pinned overlays, and `olds` when given), and push every delta into
    /// the views, one thread per view. Each changed cell goes on `changed`. Returns the number of
    /// deltas and the microseconds spent storing and updating views.
    fn apply_base(&mut self, ci: usize, results: Vec<(K, Option<i64>)>, changed: &mut Vec<(usize, K)>,
        mut olds: Option<&mut Vec<(usize, K, Option<i64>)>>) -> (usize, u128, u128) {
        let n = self.model.ndims(ci);
        let t = Instant::now();
        let mut deltas: Vec<([u32; MAXD], i64, usize)> = Vec::new();
        {
            let applied = self.cubes[ci].leaf.apply_batch(results);
            let (packer, leaf) = (&self.cubes[ci].packer, &self.cubes[ci].leaf);
            deltas.reserve(applied.len());
            // Big batches (a commit folding millions of rule cells, Dec 4: 1.6 s recording old
            // values and 1.8 s taking deltas into the newest step one cell at a time) record in
            // bulk and push the step's views in parallel afterwards, in the same order: the same
            // state as cell by cell.
            let bulk = applied.len() >= bulk_store_min() && !no_bulk_store(); // the same switches as a sandbox's bulk store
            let mut recs: Vec<(K, Option<i64>)> = Vec::new();
            // Dec 26: with no sandbox open (nothing to pin, no shared steps), a big batch's old
            // values, differences and changed cells are taken on every core, in the batch's order.
            let par = bulk && self.overlays.is_empty() && self.steps.is_empty() && !serial_store();
            if par {
                recs = applied.par_iter().filter(|a| a.1 != a.2).map(|&(k, old, _)| (k, old)).collect();
                if let Some(o) = olds.as_mut() {
                    o.par_extend(applied.par_iter().filter(|a| a.1 != a.2).map(|&(k, old, _)| (ci, k, old)));
                }
                let (d, c): (Vec<_>, Vec<_>) = applied
                    .par_iter()
                    .filter_map(|&(k, old, new)| {
                        let delta = new.unwrap_or(0) - old.unwrap_or(0);
                        (delta != 0).then(|| {
                            let mut c = [0u32; MAXD];
                            k.unpack(packer, &mut c[..n]);
                            ((c, delta, leaf.chunk_id(k)), (ci, k))
                        })
                    })
                    .unzip();
                deltas = d;
                changed.extend(c);
            }
            for (k, old, new) in applied.into_iter().filter(|_| !par) {
                if old != new {
                    if bulk {
                        recs.push((k, old));
                    } else {
                        self.versions.record(ci, k, old);
                    }
                    if let Some(o) = olds.as_mut() {
                        o.push((ci, k, old));
                    }
                }
                if (!self.overlays.is_empty() || !self.steps.is_empty()) && old != new {
                    let mut c = [0u32; MAXD];
                    k.unpack(packer, &mut c[..n]);
                    pin_overlays(&self.overlays, packer, ci, k, &c[..n], old, new);
                    if !bulk {
                        push_steps(&mut self.steps, packer, ci, &c[..n], new.unwrap_or(0) - old.unwrap_or(0));
                    }
                }
                let delta = new.unwrap_or(0) - old.unwrap_or(0);
                if delta != 0 {
                    let mut c = [0u32; MAXD];
                    k.unpack(packer, &mut c[..n]);
                    deltas.push((c, delta, leaf.chunk_id(k)));
                    changed.push((ci, k));
                }
            }
            if bulk {
                let (versions, steps) = (&mut self.versions, &mut self.steps);
                let deltas = &deltas;
                rayon::join(
                    || versions.record_many(ci, &recs),
                    || {
                        // push_steps for each delta: the newest step's views take it back.
                        if let Some(mut s) = steps.last_entry() {
                            s.get_mut()[ci].par_iter_mut().for_each(|v| {
                                for (c, d, _) in deltas {
                                    v.push(packer, &c[..n], -*d);
                                }
                            });
                        }
                    },
                );
            }
        }
        let store_us = t.elapsed().as_micros();
        let t = Instant::now();
        if !deltas.is_empty() {
            self.epoch += 1;
            let CubeState { packer, views, base_changes, pending, .. } = &mut self.cubes[ci];
            *base_changes += deltas.len() as u64;
            let packer = &*packer;
            let push_all = |v: &mut View<K>| {
                for (c, d, _) in &deltas {
                    v.push(packer, &c[..n], *d);
                }
            };
            for p in pending.iter_mut() {
                for (c, d, chunk) in &deltas {
                    if *chunk < p.next_chunk {
                        p.view.push(packer, &c[..n], *d);
                    }
                }
            }
            if deltas.len() >= 1024 {
                // Large batches also time each view, to calibrate the update cost.
                views.par_iter_mut().for_each(|v| {
                    let t = Instant::now();
                    push_all(v);
                    v.usage.timed_ns += t.elapsed().as_nanos() as u64;
                    v.usage.timed_pushes += deltas.len() as u64;
                });
            } else {
                views.iter_mut().for_each(push_all);
            }
        }
        (deltas.len(), store_us, t.elapsed().as_micros())
    }

    fn write_parsed(&mut self, parsed: Vec<(usize, Vec<u32>, i64)>) -> Result<PropStats, String> {
        let start = Instant::now();
        // Per cube, in one batch (apply_base): the last write to a cell wins, as one at a time.
        let mut by_cube: BTreeMap<usize, Vec<(usize, K, Option<i64>)>> = BTreeMap::new();
        let par = parsed.len() >= par_store_min() && !serial_store();
        if par {
            // Dec 26: a big batch's keys are packed on every core, in the batch's order.
            let cubes = &self.cubes;
            let packed: Vec<(usize, (usize, K, Option<i64>))> = parsed
                .into_par_iter()
                .enumerate()
                .map(|(i, (ci, coord, v))| (ci, (i, K::pack(&cubes[ci].packer, &coord), if v == 0 { None } else { Some(v) })))
                .collect();
            let first = packed[0].0;
            if packed.iter().all(|x| x.0 == first) {
                by_cube.insert(first, packed.into_par_iter().map(|x| x.1).collect());
            } else {
                for (ci, w) in packed {
                    by_cube.entry(ci).or_default().push(w);
                }
            }
        } else {
            for (i, (ci, coord, v)) in parsed.into_iter().enumerate() {
                let k = K::pack(&self.cubes[ci].packer, &coord);
                by_cube.entry(ci).or_default().push((i, k, if v == 0 { None } else { Some(v) }));
            }
        }
        let mut changed = Vec::new();
        let mut old = Vec::new();
        let mut stats = PropStats::default();
        for (ci, mut writes) in by_cube {
            writes.par_sort_by_key(|w| (w.1, std::cmp::Reverse(w.0)));
            writes.dedup_by_key(|w| w.1);
            let batch: Vec<(K, Option<i64>)> =
                if par { writes.into_par_iter().map(|(_, k, v)| (k, v)).collect() } else { writes.into_iter().map(|(_, k, v)| (k, v)).collect() };
            let (_, store_us, views_us) = self.apply_base(ci, batch, &mut changed, Some(&mut old));
            stats.store_us += store_us;
            stats.views_us += views_us;
        }
        stats.changed_inputs = changed.len();
        self.abortable = true;
        let r = self.propagate(None, changed, &mut stats);
        self.abortable = false;
        if r.is_err() {
            // Put the inputs back and propagate again: the state before the write, which held.
            let mut changed = Vec::new();
            for (ci, k, v) in old.into_iter().rev() {
                let mut c = [0u32; MAXD];
                let n = self.model.ndims(ci);
                k.unpack(&self.cubes[ci].packer, &mut c[..n]);
                if self.apply_leaf(ci, k, &c[..n], v) != 0 {
                    changed.push((ci, k));
                }
            }
            self.propagate(None, changed, &mut PropStats::default()).expect("restoring the inputs");
            return Err(refused());
        }
        stats.micros = start.elapsed().as_micros();
        Ok(stats)
    }

    /// Validate and apply input writes in a sandbox, then propagate there.
    /// Write a batch of inputs into a sandbox. It changes only the sandbox's overlay (taken under
    /// its own lock), so writes into different sandboxes run side by side (concurrency Step E).
    pub fn write_batch_in(&self, sandbox: u32, writes: &[(usize, Vec<u32>, String)]) -> Result<PropStats, Refused> {
        let start = Instant::now();
        let parsed = self.parse_writes(writes)?;
        self.write_parsed_in(sandbox, parsed, start)
    }

    /// write_batch_in with each value a decimal (None clears), not text: no value is turned into
    /// text and back (Dec 5: a 425,520-cell spread held a String per cell on the way in).
    pub fn write_batch_dec_in(&self, sandbox: u32, writes: Vec<(usize, Vec<u32>, Option<crate::dec::Dec>)>) -> Result<PropStats, Refused> {
        let start = Instant::now();
        let parsed = self.parse_decs(writes)?;
        self.write_parsed_in(sandbox, parsed, start)
    }

    fn write_parsed_in(&self, sandbox: u32, parsed: Vec<(usize, Vec<u32>, i64)>, start: Instant) -> Result<PropStats, Refused> {
        let lock = self.overlays.get(&sandbox).ok_or_else(|| format!("no sandbox {sandbox}"))?.clone();
        let mut ov = lock.lock();
        budget::handle().starting_from(held_cells(&ov));
        let mut changed = Vec::new();
        let mut old = Vec::new();
        for (ci, coord, v) in parsed {
            let k = K::pack(&self.cubes[ci].packer, &coord);
            old.push((ci, k, self.leaf_get(Some(&ov), ci, k)));
            if self.overlay_set(&mut ov, ci, k, if v == 0 { None } else { Some(v) }) != 0 {
                changed.push((ci, k));
            }
        }
        let mut stats = PropStats { changed_inputs: changed.len(), ..Default::default() };
        if let Err(why) = self.propagate_in(&mut ov, changed, &mut stats, true) {
            // Put the inputs back and propagate again: the sandbox as it was, which held.
            let mut changed = Vec::new();
            for (ci, k, v) in old.into_iter().rev() {
                if self.overlay_set(&mut ov, ci, k, v) != 0 {
                    changed.push((ci, k));
                }
            }
            self.propagate_in(&mut ov, changed, &mut PropStats::default(), false).map_err(|_| "restoring the inputs").expect("restoring the inputs");
            return Err(Refused { why: refused(), overflow: why });
        }
        stats.micros = start.elapsed().as_micros();
        Ok(stats)
    }

    fn parse_writes(&self, writes: &[(usize, Vec<u32>, String)]) -> Result<Vec<(usize, Vec<u32>, i64)>, String> {
        let mut parsed = Vec::with_capacity(writes.len());
        for (ci, coord, text) in writes {
            let ci = *ci;
            if !self.model.is_leaf_coord(ci, coord) {
                return Err(format!("{} is not a leaf cell", self.model.names(ci, coord)));
            }
            // An input under a rule that stets is held in the cube's companion (4b.2c).
            let ci = match self.model.winning(ci, coord, true) {
                Some(ri) if self.model.rule(ci, ri).stet_ref.is_some() => self.model.cubes[ci].held.expect("a companion"),
                Some(ri) => return Err(format!("{} is calculated by rule {}", self.model.names(ci, coord), self.model.rule(ci, ri).name)),
                None => ci,
            };
            let t = self.model.cell_type(ci, coord);
            if t.float {
                return Err("float inputs are not supported by the spike".into());
            }
            let v = crate::num::parse_scaled(text, t.scale)? * pow10(t.store_scale() - t.scale);
            let v = i64::try_from(v).map_err(|_| {
                format!("{} = {} does not fit its type fixed({}) (at most {} digits before the point)",
                        self.model.names(ci, coord), text, t.scale, 18 - t.store_scale())
            })?;
            parsed.push((ci, coord.clone(), v));
        }
        Ok(parsed)
    }

    fn propagate(&mut self, sandbox: Option<u32>, changed: Vec<(usize, K)>, stats: &mut PropStats) -> Result<(), TooLarge> {
        if let Some(id) = sandbox {
            // A sandbox's propagation changes nothing of the engine's but its overlay
            // (`propagate_in`, concurrency Step E).
            let lock = self.overlays.get(&id).expect("an open sandbox").clone();
            let mut ov = lock.lock();
            let r = self.propagate_in(&mut ov, changed, stats, self.abortable);
            drop(ov);
            return r.map_err(|why| {
                self.overflow = why;
                TooLarge
            });
        }
        let mut changed = changed;
        let mut dirty: BTreeMap<usize, (usize, usize, FxHashSet<K>)> = BTreeMap::new();
        let mut pending: BTreeMap<usize, (usize, usize, FxHashSet<(usize, K)>)> = BTreeMap::new();
        let mut first = true;
        loop {
            let t = Instant::now();
            self.schedule_round(None, &mut changed, &mut first, &mut dirty, &mut pending, stats);
            stats.schedule_us += t.elapsed().as_micros();
            if self.abortable && budget::over() {
                self.overflow = None;
                return Err(TooLarge); // the caller puts the write back (`refused`)
            }
            let Some((_, (ci, ri, cells))) = dirty.pop_first() else { break };
            if test_skip_rule().is_some_and(|r| r == self.model.rule(ci, ri).name) {
                continue; // tests: a planted bug, the rule's cells left stale (tests/test_plain_check.py)
            }
            let cells: Vec<K> = cells.into_iter().collect();
            let t = Instant::now();
            let memo = self.wants_memo(ci, ri, &cells);
            if memo {
                self.total_memo = Some(TotalMemo::new());
            }
            let r = self.eval_batch(None, ci, ri, &cells, self.abortable);
            if memo {
                self.total_memo = None;
            }
            let results = match r {
                Ok(v) => v,
                Err(why) => {
                    self.overflow = why;
                    return Err(TooLarge);
                }
            };
            stats.eval_us += t.elapsed().as_micros();
            stats.batches += 1;
            stats.rule_cells_recomputed += results.len();
            let (n_deltas, store_us, views_us) = self.apply_base(ci, results, &mut changed, None);
            stats.rule_cells_changed += n_deltas;
            stats.store_us += store_us;
            stats.views_us += views_us;
        }
        Ok(())
    }

    /// `propagate` in a sandbox: everything it changes is the sandbox's own overlay, so it needs the
    /// engine only shared (concurrency Step E: sandboxes work beside each other and readers). Err:
    /// stopped (None: the work budget; Some: a result too large, with what it read), nothing of the
    /// last batch applied.
    fn propagate_in(&self, ov: &mut Overlay<K>, mut changed: Vec<(usize, K)>, stats: &mut PropStats, abortable: bool) -> Result<(), Option<Overflow>> {
        let mut dirty: BTreeMap<usize, (usize, usize, FxHashSet<K>)> = BTreeMap::new();
        let mut pending: BTreeMap<usize, (usize, usize, FxHashSet<(usize, K)>)> = BTreeMap::new();
        let mut first = true;
        if abortable && budget::handle().too_many(held_cells(ov)) {
            return Err(None); // the inputs alone; the caller puts them back
        }
        loop {
            let t = Instant::now();
            self.schedule_round(Some(&*ov), &mut changed, &mut first, &mut dirty, &mut pending, stats);
            stats.schedule_us += t.elapsed().as_micros();
            if abortable && budget::over() {
                return Err(None);
            }
            let Some((_, (ci, ri, cells))) = dirty.pop_first() else { break };
            if test_skip_rule().is_some_and(|r| r == self.model.rule(ci, ri).name) {
                continue; // tests: a planted bug, the rule's cells left stale (tests/test_plain_check.py)
            }
            let cells: Vec<K> = cells.into_iter().collect();
            let t = Instant::now();
            if self.wants_memo(ci, ri, &cells) {
                ov.memo = Some(TotalMemo::new());
            }
            let r = self.eval_batch(Some(&*ov), ci, ri, &cells, abortable);
            ov.memo = None;
            let results = r?;
            stats.eval_us += t.elapsed().as_micros();
            stats.batches += 1;
            stats.rule_cells_recomputed += results.len();
            let t = Instant::now();
            if results.len() >= bulk_store_min() && !no_bulk_store() {
                stats.rule_cells_changed += self.overlay_set_bulk(ov, ci, results, &mut changed);
            } else {
                for (k, new) in results {
                    if self.overlay_set(ov, ci, k, new) != 0 {
                        changed.push((ci, k));
                        stats.rule_cells_changed += 1;
                    }
                }
            }
            stats.store_us += t.elapsed().as_micros();
            if abortable && budget::handle().too_many(held_cells(ov)) {
                return Err(None); // the caller puts the write back (`refused`)
            }
        }
        Ok(())
    }

    /// `overlay_set` for a big batch of one cube's results, the same changes made in bulk (Dec 4:
    /// 2.9M allocation results took about 10 s one by one, 4 s of it the cube's 16 stored views):
    /// each cell's value before, in parallel; the overlay's map in one pass, in the batch's order;
    /// then each view takes the batch's differences on its own core, in that same order, so a view
    /// ends as the serial path leaves it (overflow included). Returns how many cells changed.
    fn overlay_set_bulk(&self, ov: &mut Overlay<K>, ci: usize, results: Vec<(K, Option<i64>)>, changed: &mut Vec<(usize, K)>) -> usize {
        let cs = &self.cubes[ci];
        let n = self.model.ndims(ci);
        let before: Vec<(Option<i64>, Option<i64>)> = {
            let o: &Overlay<K> = ov;
            results.par_iter().map(|(k, _)| {
                let base = self.base_at(o, ci, k);
                (base, o.cells[ci].get(k).copied().unwrap_or(base))
            }).collect()
        };
        let mut deltas: Vec<(K, i64)> = Vec::new();
        let mut count = 0;
        for ((k, new), (base, old)) in results.into_iter().zip(before) {
            if old == new {
                continue;
            }
            if new == base {
                ov.cells[ci].remove(&k);
            } else {
                ov.cells[ci].insert(k, new);
            }
            let delta = new.unwrap_or(0) - old.unwrap_or(0);
            if delta != 0 {
                deltas.push((k, delta));
                changed.push((ci, k));
                count += 1;
            }
        }
        if !deltas.is_empty() && !ov.deltas[ci].is_empty() {
            let coords: Vec<([u32; MAXD], i64)> = deltas.par_iter().map(|(k, d)| {
                let mut c = [0u32; MAXD];
                k.unpack(&cs.packer, &mut c[..n]);
                (c, *d)
            }).collect();
            ov.deltas[ci].par_iter_mut().for_each(|v| {
                for (c, d) in &coords {
                    v.push(&cs.packer, &c[..n], *d);
                }
            });
        }
        count
    }

    /// One round of propagate's scheduling: the first changed cells scheduled at once; later ones
    /// kept for each rule reading their cube until that rule's turn (by rank), when its cells are
    /// found from them once (a cell can change several times before then: a prev() roll settling,
    /// 5a; only the rule's own batch adds or removes its cells).
    fn schedule_round(&self, ov: Option<&Overlay<K>>, changed: &mut Vec<(usize, K)>, first: &mut bool,
                      dirty: &mut BTreeMap<usize, (usize, usize, FxHashSet<K>)>, pending: &mut BTreeMap<usize, (usize, usize, FxHashSet<(usize, K)>)>,
                      stats: &mut PropStats) {
        if *first {
            stats.scans += self.schedule(ov, changed, dirty, None);
            *first = false;
        } else {
            // A changed cell waits only for the rules a reference of which can reach it: one whose
            // fixed elements (overrides) it is under, the first test `schedule` makes. The rest
            // would be turned away there, one by one (Dec 4: 2.9M changed allocation cells made
            // 20M inserts here, about 12 s of a 24 s sandbox write; most rules read another measure).
            let mut c = [0u32; MAXD];
            for &(cc, k) in changed.iter() {
                let nc = self.model.ndims(cc);
                k.unpack(&self.cubes[cc].packer, &mut c[..nc]);
                for &(rc, ri, fi, _) in &self.refs_into[cc] {
                    let rule = &self.model.cubes[rc].rules[ri];
                    if rule.materialise && rule.refs[fi].overrides.iter().all(|&(p, e)| self.model.dim(cc, p).is_under(c[p], e)) {
                        pending.entry(rule.rank).or_insert_with(|| (rc, ri, FxHashSet::default())).2.insert((cc, k));
                    }
                }
            }
        }
        changed.clear();
        while let Some((&rank, _)) = pending.first_key_value() {
            if dirty.first_key_value().is_some_and(|(&d, _)| d < rank) {
                break;
            }
            let (_, (rc, ri, cells)) = pending.pop_first().unwrap();
            let cells: Vec<(usize, K)> = cells.into_iter().collect();
            stats.scans += self.schedule(ov, &cells, dirty, Some((rc, ri)));
        }
    }

    /// Totals the batch reads summed once each (`TotalMemo`): for batches of two or more cells,
    /// but not allocate's (whose groups evaluate their parts themselves).
    fn wants_memo(&self, ci: usize, ri: usize, cells: &[K]) -> bool {
        cells.len() >= 2 && !no_total_memo() && self.allocate_refs(ci, ri).is_none()
    }

    /// One rule's batch evaluated against the base (ov None) or a sandbox, changing nothing. Err:
    /// stopped for the work budget (None), or a result too large to store (Some, naming the first
    /// such cell by coordinate and what it read): the caller applies nothing of the batch.
    fn eval_batch(&self, ov: Option<&Overlay<K>>, ci: usize, ri: usize, cells: &[K], abortable: bool) -> Result<Vec<(K, Option<i64>)>, Option<Overflow>> {
        let n = self.model.ndims(ci);
        let all: Vec<Result<(K, Option<i64>), K>> = if abortable && budget::over() {
            Vec::new()
        } else if self.allocate_refs(ci, ri).is_some() {
            // allocate (docs/allocations.md): the batch holds whole groups (a change that can move
            // a group's rounding changes its pool or total, whose readers are all scheduled).
            let rule = &self.model.rule(ci, ri);
            let live: Vec<(K, bool, bool)> = cells.par_iter().map(|&k| {
                let mut c = [0u32; MAXD];
                k.unpack(&self.cubes[ci].packer, &mut c[..n]);
                (k, self.cond_holds(ov, ci, ri, &rule.cond, &c[..n]), self.model.cell_type(ci, &c[..n]).float)
            }).collect();
            let members: Vec<K> = live.iter().filter(|x| x.1 && !x.2).map(|x| x.0).collect();
            let mut out: Vec<Result<(K, Option<i64>), K>> = match self.allocate_values(ov, ci, ri, &members) {
                Ok(v) => v.into_iter().map(Ok).collect(),
                Err(k) => vec![Err(k)],
            };
            for &(k, holds, float) in &live {
                if !holds {
                    out.push(Ok((k, None)));
                } else if float {
                    let mut c = [0u32; MAXD];
                    k.unpack(&self.cubes[ci].packer, &mut c[..n]);
                    out.push(self.leaf_rule_value(ov, ci, ri, &c[..n]).map(|v| (k, v)).map_err(|_| k));
                }
            }
            out
        } else {
            let budget = budget::handle(); // checked on rayon's threads
            let work = |&k: &K| -> Result<(K, Option<i64>), K> {
                if abortable && budget.over() {
                    return Err(k);
                }
                let mut c = [0u32; MAXD];
                k.unpack(&self.cubes[ci].packer, &mut c[..n]);
                Ok((k, self.leaf_rule_value(ov, ci, ri, &c[..n]).map_err(|_| k)?))
            };
            if cells.len() >= 256 { cells.par_iter().map(work).collect() } else { cells.iter().map(work).collect() }
        };
        if abortable && budget::exceeded() {
            return Err(None); // nothing of this batch applied; the caller puts the write back
        }
        if all.iter().any(|r| r.is_err()) {
            let coord = all
                .iter()
                .filter_map(|r| r.as_ref().err())
                .map(|k| {
                    let mut c = vec![0u32; n];
                    k.unpack(&self.cubes[ci].packer, &mut c);
                    c
                })
                .min()
                .unwrap();
            let mut reads: Vec<(usize, Vec<u32>, Option<Q>)> = Vec::new();
            for (fi, rf) in self.model.rule(ci, ri).refs.iter().enumerate() {
                let Some(cell) = self.ref_cell(ov, ci, ri, fi, &coord) else { continue };
                if self.model.cell_type(rf.cube, &cell).text {
                    continue;
                }
                if !reads.iter().any(|(c, k, _)| *c == rf.cube && *k == cell) {
                    let v = self.read_q(ov, rf.cube, &cell);
                    reads.push((rf.cube, cell, v));
                }
            }
            return Err(Some(Overflow { cube: ci, rule: ri, coord, reads }));
        }
        Ok(all.into_iter().map(|r| r.unwrap()).collect())
    }

    /// Find rule cells that read the changed cells. Returns the number of batched scans run.
    /// `only`: the rule whose cells to find (all rules reading the changed cells when None).
    /// `schedule`'s work for one changed cell: each rule cell it reaches, through `push` (rule
    /// cube, rule, cell, rank), or the scan that will find them, in `scans`.
    fn schedule_one(&self, ov: Option<&Overlay<K>>, cc: usize, k: K, n_changed: usize, only: Option<(usize, usize)>,
                    push: &mut dyn FnMut(usize, usize, K, usize), scans: &mut Scans<K>) {
        let mut c = [0u32; MAXD];
        let nc = self.model.ndims(cc);
        k.unpack(&self.cubes[cc].packer, &mut c[..nc]);
        for &(rc, ri, fi, is_driver) in &self.refs_into[cc] {
            if only.is_some_and(|o| o != (rc, ri)) {
                continue;
            }
            let rule = &self.model.cubes[rc].rules[ri];
            if !rule.materialise {
                continue;
            }
            let rf = &rule.refs[fi];
            if !rf.overrides.iter().all(|&(p, e)| self.model.dim(cc, p).is_under(c[p], e)) {
                continue;
            }
            let nr = self.model.ndims(rc);
            let mut base = [0u32; MAXD];
            let mut fixed = [false; MAXD];
            let mut fan: Vec<(usize, &[u32])> = Vec::new();
            // A prev() or next() read along pos (4b.4) reaches the changed cell only from the
            // cells whose shifted element is its element: one step along, not the whole fan
            // (5a: a roll's settle recalculated every period on every step).
            let mut shifted: Vec<(usize, Vec<u32>)> = Vec::new();
            for (lp, l) in &rf.lookups {
                if let (true, Expr::Parent(q, up, Some(_))) = (rf.same_cube, l) {
                    if q == lp {
                        let at: Vec<u32> = rule.fan[*lp].iter().copied().filter(|&t| up.get(t as usize) == Some(&c[*lp])).collect();
                        shifted.push((*lp, at));
                    }
                }
            }
            if shifted.iter().any(|(_, at)| at.is_empty()) {
                continue;
            }
            let mut fan_free = 0;
            for pos in 0..nr {
                if let Some((_, at)) = shifted.iter().find(|s| s.0 == pos) {
                    if let [e] = at[..] {
                        base[pos] = e;
                        fixed[pos] = true;
                    } else {
                        fan.push((pos, at.as_slice()));
                    }
                    continue;
                }
                let value = if rf.same_cube {
                    if rf.overrides.iter().any(|o| o.0 == pos) || rf.lookups.iter().any(|l| l.0 == pos) { None } else { Some(c[pos]) }
                } else {
                    rf.shared.iter().find(|s| s.1 == pos).map(|s| c[s.0])
                };
                match value {
                    Some(e) => {
                        base[pos] = e;
                        fixed[pos] = true;
                    }
                    None => {
                        fan.push((pos, rule.fan[pos].as_slice()));
                        fan_free += 1;
                    }
                }
            }
            if (0..nr).any(|p| fixed[p] && rule.target[p].as_ref().map_or(false, |b| !b[base[p] as usize])) {
                continue;
            }
            // An attribute cube's cell at a total element feeds no leaf rule cell (4b.0).
            if !rf.same_cube && (0..nr).any(|p| fixed[p] && !self.model.dim(rc, p).is_leaf[base[p] as usize]) {
                continue;
            }
            let size = fan.iter().fold(1usize, |a, (_, v)| a.saturating_mul(v.len()));
            let cs = &self.cubes[rc];
            // An atom the compiler did not choose as a driver (it is in an AND with a cheaper
            // part) can fan out past max_rule_fan_cells: a change there rechecks the cells that
            // exist and finds new ones from the rest of its AND, never its whole fan.
            let small = size <= ENUM_LIMIT_OVERRIDE.load(Ordering::Relaxed);
            let discover = is_driver && !small && !rule.chosen[fi] && rule.cond.bounded_without(fi);
            // A reference that only rechecks existing cells looks each one up; for many changes
            // one scan of the cube costs less (5a: a roll settling changes 135k cells, each
            // reaching 2,000 customers' cells). A shift naming several elements is enumerated.
            let scan_instead = !is_driver && n_changed.saturating_mul(size) > cs.leaf.len() && fan.len() == fan_free;
            if ((is_driver && !discover) || small) && !scan_instead {
                for_each_combo(&fan, &mut base[..nr], &mut |t| {
                    let tk = K::pack(&cs.packer, t);
                    // A cell that only holds an input under a rule that stets (4b.2c) is not
                    // stored until the rule stets there: it is rechecked too.
                    if !is_driver && self.leaf_get(ov, rc, tk).is_none() && !(rule.stet_ref.is_some() && self.held_raw(ov, rc, t) != 0) {
                        return;
                    }
                    if self.model.winning(rc, t, true) == Some(ri) {
                        push(rc, ri, tk, rule.rank);
                    }
                });
            } else {
                let mut mask_coord = [0u32; MAXD];
                for p in 0..nr {
                    if fixed[p] {
                        mask_coord[p] = cs.packer.masks[p] as u32;
                    }
                }
                let mask = K::pack(&cs.packer, &mask_coord[..nr]);
                // The scan can skip chunks when every chunk dimension is fixed by the change.
                let prune = cs.leaf.chunk_pos.iter().all(|&p| fixed[p]);
                let entry = scans.entry((rc, ri, fi)).or_insert_with(|| (mask, prune, FxHashSet::default(), discover));
                entry.2.insert(K::pack(&cs.packer, &base[..nr]).and(mask));
            }
        }
    }

    fn schedule(&self, ov: Option<&Overlay<K>>, changed: &[(usize, K)], dirty: &mut BTreeMap<usize, (usize, usize, FxHashSet<K>)>,
                only: Option<(usize, usize)>) -> usize {
        // Per (rule cube, rule, reference): the mask of the positions a change fixes, whether the
        // scan can skip chunks, the masked keys wanted, and whether to discover new cells too.
        let mut scans: Scans<K> = FxHashMap::default();
        let add = |dirty: &mut BTreeMap<usize, (usize, usize, FxHashSet<K>)>, rc: usize, ri: usize, k: K, rank: usize| {
            dirty.entry(rank).or_insert_with(|| (rc, ri, FxHashSet::default())).2.insert(k);
        };
        if changed.len() >= par_schedule_min() && !serial_schedule() {
            // Dec 26 (0.2 item 2): many changed cells are scheduled on every core, in parts of the
            // batch's order. The rule cells they reach are sorted and each added once (a set's
            // order is no order), and each part's scans join in part order, so the scan of a
            // reference keeps the mask of the first change that wanted it, as one at a time.
            let n_changed = changed.len();
            let parts: Vec<(Vec<(usize, K, usize, usize)>, Scans<K>)> = changed
                .par_chunks(SCHEDULE_PART)
                .map(|part| {
                    let (mut adds, mut sc) = (Vec::new(), FxHashMap::default());
                    for &(cc, k) in part {
                        self.schedule_one(ov, cc, k, n_changed, only, &mut |rc, ri, tk, rank| adds.push((rank, tk, rc, ri)), &mut sc);
                    }
                    (adds, sc)
                })
                .collect();
            let mut adds: Vec<(usize, K, usize, usize)> = Vec::with_capacity(parts.iter().map(|p| p.0.len()).sum());
            for (part, sc) in parts {
                adds.extend(part);
                for (key, (mask, prune, wanted, discover)) in sc {
                    scans.entry(key).or_insert_with(|| (mask, prune, FxHashSet::default(), discover)).2.extend(wanted);
                }
            }
            adds.par_sort_unstable_by_key(|a| (a.0, a.1));
            adds.dedup_by_key(|a| (a.0, a.1));
            for (rank, tk, rc, ri) in adds {
                add(dirty, rc, ri, tk, rank);
            }
        } else {
            for &(cc, k) in changed {
                self.schedule_one(ov, cc, k, changed.len(), only, &mut |rc, ri, tk, rank| add(dirty, rc, ri, tk, rank), &mut scans);
            }
        }
        let count = scans.len();
        for ((rc, ri, fi), (mask, prune, wanted, discover)) in scans {
            let cs = &self.cubes[rc];
            let seen = ov.map(|o| self.seen(o, rc));
            let nr = self.model.ndims(rc);
            let model = &self.model;
            let wanted_chunks: FxHashSet<usize> = wanted.iter().map(|w| cs.leaf.chunk_id(*w)).collect();
            let check = |k: K| -> bool {
                if !wanted.contains(&k.and(mask)) {
                    return false;
                }
                let mut c = [0u32; MAXD];
                k.unpack(&cs.packer, &mut c[..nr]);
                model.winning(rc, &c[..nr], true) == Some(ri)
            };
            let mut found: Vec<K> = cs
                .leaf
                .par_iter_chunks(move |id, _| !prune || wanted_chunks.contains(&id))
                // The change's mask first: it turns away nearly every cell with one lookup, where the
                // sandbox's view of a cell takes two (a swarm spent most of its time there, Nov 30).
                .filter(|(k, _)| wanted.contains(&k.and(mask)))
                .filter(|(k, _)| seen.as_ref().is_none_or(|s| !matches!(s.get(k), Some(None))))
                .filter_map(|(k, _)| if check(k) { Some(k) } else { None })
                .collect();
            if let Some(s) = &seen {
                found.extend(s.iter().filter(|(k, v)| v.is_some() && check(*k)).map(|(k, _)| k));
            }
            // The cells that only hold an input under a rule that stets (4b.2c): not stored in the
            // rule's cube until the rule stets there, so a change to what its condition reads must
            // reach them too.
            if let (Some(hc), true) = (model.cubes[rc].held, model.cubes[rc].rules[ri].stet_ref.is_some()) {
                let hs = &self.cubes[hc];
                let hseen = ov.map(|o| self.seen(o, hc));
                // The companion has the cube's dimensions: where its keys and chunks are laid out
                // alike, the change's mask and chunks turn cells away before any unpacking.
                let alike = hs.packer.shifts == cs.packer.shifts && hs.packer.masks == cs.packer.masks && hs.leaf.chunk_pos == cs.leaf.chunk_pos;
                let held_chunks: FxHashSet<usize> = if alike { wanted.iter().map(|w| hs.leaf.chunk_id(*w)).collect() } else { FxHashSet::default() };
                let wanted = &wanted;
                let mut held: Vec<K> = hs
                    .leaf
                    .par_iter_chunks(move |id, _| !alike || !prune || held_chunks.contains(&id))
                    .filter(|(k, _)| !alike || wanted.contains(&k.and(mask)))
                    .filter(|(k, _)| hseen.as_ref().is_none_or(|s| !matches!(s.get(k), Some(None))))
                    .map(|(k, _)| k)
                    .collect();
                if let Some(s) = &hseen {
                    held.extend(s.iter().filter(|(_, v)| v.is_some()).map(|(k, _)| k));
                }
                let mut c = [0u32; MAXD];
                for hk in held {
                    hk.unpack(&hs.packer, &mut c[..nr]);
                    let k = K::pack(&cs.packer, &c[..nr]);
                    if check(k) {
                        found.push(k);
                    }
                }
                found.sort_unstable();
                found.dedup();
            }
            if discover {
                let keep = |k: K| wanted.contains(&k.and(mask));
                let cells = self.discover(ov, rc, ri, &model.cubes[rc].rules[ri].cond, fi, &keep);
                found.extend(cells.into_iter().filter(|&k| {
                    let mut c = [0u32; MAXD];
                    k.unpack(&cs.packer, &mut c[..nr]);
                    model.winning(rc, &c[..nr], true) == Some(ri)
                }));
                found.sort_unstable();
                found.dedup();
            }
            let rank = self.model.cubes[rc].rules[ri].rank;
            for k in found {
                add(dirty, rc, ri, k, rank);
            }
        }
        count
    }

    // ----- sandboxes -----------------------------------------------------------------------
    /// Open an empty sandbox over the current base.
    pub fn create_overlay(&mut self) -> u32 {
        let id = self.reserve_overlay_id();
        self.create_overlay_at(id);
        id
    }

    /// A sandbox id no overlay of this engine has or will be given (sandbox ids stay unique
    /// across the engines a server holds, stage plan 8a.3).
    pub fn reserve_overlay_id(&mut self) -> u32 {
        self.next_overlay.fetch_add(1, std::sync::atomic::Ordering::Relaxed)
    }

    /// Go on giving overlay ids after another engine's (a new base replacing it, 8a.3).
    pub fn continue_overlay_ids(&mut self, from: &Engine<K>) {
        self.next_overlay.fetch_max(from.next_overlay.load(std::sync::atomic::Ordering::Relaxed), std::sync::atomic::Ordering::Relaxed);
    }

    /// An empty overlay with a given id (one reserved from the base engine).
    pub fn create_overlay_at(&mut self, id: u32) {
        let version = if self.old_pins { None } else { Some(self.pin_version()) };
        self.create_overlay_with(id, version);
    }

    /// An empty overlay reading the base at `version` (pinned by the caller), or with None
    /// keeping its own copy of each change to the base.
    fn create_overlay_with(&mut self, id: u32, version: Option<u64>) {
        self.next_overlay.fetch_max(id + 1, std::sync::atomic::Ordering::Relaxed);
        let ov = Overlay {
            version,
            cells: vec![FxHashMap::default(); self.cubes.len()],
            deltas: self.cubes.iter().map(|cs| cs.views.iter().map(|v| v.empty_like()).collect()).collect(),
            texts: FxHashMap::default(),
            memo: None,
        };
        self.overlays.insert(id, std::sync::Arc::new(parking_lot::Mutex::new(ov)));
    }

    /// An empty overlay over the base as it is now, added with the model held shared (a plain
    /// `create_sandbox` beside other calls, docs/create-sandbox-alongside.md). It reads the base at
    /// the version its pin will get: the base changes only with the model held alone, and that
    /// first takes it in (`absorb_fresh`), pinning that version before anything changes.
    pub fn create_fresh_overlay(&self) -> u32 {
        let id = self.next_overlay.fetch_add(1, std::sync::atomic::Ordering::Relaxed);
        let version = if self.old_pins { None } else { Some(self.versions.next_pin()) };
        let ov = Overlay {
            version,
            cells: vec![FxHashMap::default(); self.cubes.len()],
            deltas: self.cubes.iter().map(|cs| cs.views.iter().map(|v| v.empty_like()).collect()).collect(),
            texts: FxHashMap::default(),
            memo: None,
        };
        self.overlays.add_fresh(id, std::sync::Arc::new(parking_lot::Mutex::new(ov)));
        id
    }

    /// Take in the overlays opened beside other calls, pinning each one's version (the model held
    /// alone, before anything changes). Their versions are the one the next pin gets.
    pub fn absorb_fresh(&mut self) {
        if !self.overlays.has_fresh() {
            return;
        }
        let fresh = self.overlays.take_fresh();
        if std::env::var("NIISA_TEST_ABSORB_UNPINNED").is_ok() {
            for (id, ov) in fresh {
                self.overlays.insert(id, ov); // tests: the planted bug, taken in without its pin
            }
            return;
        }
        for (id, ov) in fresh {
            if let Some(v) = ov.lock().version {
                let pinned = self.pin_version();
                assert_eq!(pinned, v, "a sandbox opened beside other calls reads the version its pin gets");
            }
            self.overlays.insert(id, ov);
        }
    }

    /// Commit by fold (docs/roadmap.md, Order item 0.5): make a current sandbox's cells, its rule
    /// results among them, the base's through the base's own write path (`apply_base`: history,
    /// steps for other open sandboxes, views, pending views), without working the rules out again.
    /// The sandbox already did: it reads the base at its pinned version and nothing in the base has
    /// changed since, so the cells its writes changed are exactly those a write to the base would.
    /// False, and nothing changed, when the base moved since its version (the caller recalculates).
    pub fn fold_into_base(&mut self, id: u32) -> bool {
        let Some(v) = self.overlays.get(&id).and_then(|o| o.lock().version) else { return false }; // none, or an old-style sandbox with its own copies
        let cubes: Vec<usize> = (0..self.cubes.len()).collect();
        if cubes.iter().any(|&ci| self.versions.any_changed(ci) && self.versions.changed_since(v, ci).next().is_some())
            || self.versions.texts_changed_since(v, &cubes) {
            return false;
        }
        let mut ov = owned(self.overlays.remove(&id).unwrap());
        self.unpin_version(v);
        for ((c, coord), t) in std::mem::take(&mut ov.texts) {
            let old = self.texts[c].get(&coord).copied();
            if old != t {
                self.versions.record_text(c, &coord, old);
            }
            match t {
                Some(t) => self.texts[c].insert(coord, t),
                None => self.texts[c].remove(&coord),
            };
        }
        let mut changed = Vec::new();
        for (ci, cells) in std::mem::take(&mut ov.cells).into_iter().enumerate() {
            if !cells.is_empty() {
                self.apply_base(ci, cells.into_iter().collect(), &mut changed, None);
            }
        }
        self.epoch += 1;
        self.clear_cache();
        true
    }

    /// Make a sandbox's cells the base's (8a.5: committing a sandbox whose engine is its own):
    /// each overlay cell replaces the base's, every view takes the difference, and the overlay
    /// is dropped. Only when it is the engine's one overlay (others would see the base move).
    pub fn fold_overlay(&mut self, id: u32) -> bool {
        if self.overlays.len() != 1 || !self.overlays.contains_key(&id) {
            return false;
        }
        let mut ov = owned(self.overlays.remove(&id).unwrap());
        // Every cell it sees differently from the base now: its own cells, moved, and, where the
        // base changed since its version, the values it still sees there. Then its pin goes.
        let mut seen = std::mem::take(&mut ov.cells);
        if let Some(v) = ov.version {
            for (ci, own) in seen.iter_mut().enumerate() {
                if self.versions.any_changed(ci) {
                    for (k, x) in self.versions.changed_since(v, ci) {
                        own.entry(k).or_insert(x);
                    }
                }
            }
        }
        if let Some(v) = ov.version {
            self.unpin_version(v);
        }
        for ((c, coord), v) in ov.texts {
            let old = self.texts[c].get(&coord).copied();
            if old != v {
                self.versions.record_text(c, &coord, old);
            }
            match v {
                Some(t) => self.texts[c].insert(coord, t),
                None => self.texts[c].remove(&coord),
            };
        }
        for (ci, cells) in seen.into_iter().enumerate() {
            let n = self.model.ndims(ci);
            let changes: Vec<(K, Option<i64>)> = cells.into_iter().collect();
            let applied = self.cubes[ci].leaf.apply_batch(changes);
            let CubeState { packer, views, .. } = &mut self.cubes[ci];
            for (k, old, new) in applied {
                if old != new {
                    self.versions.record(ci, k, old);
                }
                let mut c = [0u32; MAXD];
                k.unpack(packer, &mut c[..n]);
                let d = new.unwrap_or(0) - old.unwrap_or(0);
                if d != 0 {
                    for v in views.iter_mut() {
                        v.push(packer, &c[..n], d);
                    }
                    push_steps(&mut self.steps, packer, ci, &c[..n], d);
                }
            }
        }
        self.epoch += 1;
        self.clear_cache();
        true
    }

    /// Keep the base as it is now readable (docs/swarm-design.md, shared version history).
    /// Dec 11: the latest pinned version a change of the cube is kept under (Versions::latest_change).
    pub fn latest_change(&self, cube: usize) -> Option<u64> {
        self.versions.latest_change(cube)
    }

    pub fn pin_version(&mut self) -> u64 {
        let v = self.versions.pin();
        if !self.steps.contains_key(&v) {
            let empty = self.empty_steps();
            self.steps.insert(v, empty);
        }
        v
    }

    pub fn unpin_version(&mut self, version: u64) -> bool {
        use crate::versions::Release;
        match self.versions.release(version) {
            Release::NotPinned => false,
            Release::Held => true,
            Release::Gone(into) => {
                let gone = self.steps.remove(&version).expect("a step for each pinned version");
                if let Some(u) = into {
                    // Steps add: (at u less at version) + (at version less at the next).
                    let to = self.steps.get_mut(&u).expect("a step for each pinned version");
                    for (tc, gc) in to.iter_mut().zip(gone) {
                        for (t, g) in tc.iter_mut().zip(gc) {
                            t.absorb(g);
                        }
                    }
                }
                true
            }
        }
    }

    /// A step with nothing in it: an empty view in each view's shape.
    fn empty_steps(&self) -> Vec<Vec<View<K>>> {
        self.cubes.iter().map(|cs| cs.views.iter().map(|v| v.empty_like()).collect()).collect()
    }

    /// The steps of the shared history from a sandbox's version on (none without a version).
    #[inline]
    fn later_steps<'a>(&'a self, o: &Overlay<K>) -> impl Iterator<Item = &'a Vec<Vec<View<K>>>> + 'a {
        o.version.into_iter().flat_map(move |v| self.steps.range(v..).map(|(_, s)| s))
    }

    /// The cells of a cube a sandbox sees differently from the base now.
    #[inline]
    pub(crate) fn seen<'a>(&'a self, o: &'a Overlay<K>, ci: usize) -> Seen<'a, K> {
        Seen { own: &o.cells[ci], old: o.version.filter(|_| self.versions.any_changed(ci)).map(|v| (&self.versions, v, ci)) }
    }

    /// A leaf cell of the base as a sandbox reads it: at its version.
    #[inline]
    fn base_at(&self, o: &Overlay<K>, ci: usize, k: &K) -> Option<i64> {
        if let Some(v) = o.version.filter(|_| self.versions.any_changed(ci)) {
            if let Some(x) = self.versions.old_at(v, ci, k) {
                return x;
            }
        }
        self.cubes[ci].leaf.get(k)
    }

    /// Every pinned version's step of a cube's views, built afresh from the steps' cells.
    fn step_views(&self, ci: usize) -> Vec<Vec<View<K>>> {
        let pinned = self.versions.pinned();
        let leaf = &self.cubes[ci].leaf;
        (0..pinned.len())
            .map(|i| {
                let next = pinned.get(i + 1).copied();
                let at_next = |k: &K| match next.and_then(|nv| self.versions.old_at(nv, ci, k)) {
                    Some(x) => x,
                    None => leaf.get(k),
                };
                self.delta_views_against(ci, self.versions.step_cells(pinned[i], ci), at_next)
            })
            .collect()
    }

    /// Pinned versions, and old values kept for them.
    pub fn versions_size(&self) -> (usize, usize) {
        self.versions.size()
    }

    /// A pinned version of the base, in the form a sandbox takes: every read of a sandbox reads it.
    /// Step 1: built from the cells changed since, at each call.
    fn as_of(&self, version: u64) -> Result<Overlay<K>, String> {
        let (mut cells, texts) = self.versions.since(version).ok_or_else(|| format!("version {version} is not pinned"))?;
        let mut deltas = Vec::with_capacity(self.cubes.len());
        for (ci, cs) in self.cubes.iter().enumerate() {
            cells[ci].retain(|k, v| cs.leaf.get(k) != *v); // changed and changed back
            deltas.push(self.delta_views(ci, &cells[ci]));
        }
        Ok(Overlay { version: None, cells, deltas, texts, memo: None })
    }

    /// Exact value of any cell at a pinned version.
    pub fn read_at(&self, version: u64, cube: usize, coord: &[u32]) -> Result<Option<Q>, String> {
        Ok(self.read_q(Some(&self.as_of(version)?), cube, coord))
    }

    /// Every stored leaf cell of a cube at a pinned version.
    pub fn leaf_cells_at(&self, version: u64, cube: usize) -> Result<Vec<(K, i64)>, String> {
        Ok(self.leaf_cells_seen(&self.as_of(version)?, cube))
    }

    /// An open sandbox's overlay, locked (None for the base or no such sandbox). Never called for
    /// a sandbox whose lock the caller already holds: the lock is not reentrant.
    pub fn overlay_of(&self, sandbox: Option<u32>) -> Option<parking_lot::MutexGuard<'_, Overlay<K>>> {
        sandbox.and_then(|id| self.overlays.get(&id)).map(|o| o.lock())
    }

    pub fn drop_overlay(&mut self, sandbox: u32) -> bool {
        let Some(ov) = self.overlays.remove(&sandbox).map(owned) else { return false };
        if let Some(v) = ov.version {
            self.unpin_version(v);
        }
        true
    }

    /// Exact value of any cell as a sandbox sees it.
    pub fn read_in(&self, sandbox: u32, cube: usize, coord: &[u32]) -> Result<Option<Q>, String> {
        let ov = self.overlays.get(&sandbox).ok_or_else(|| format!("no sandbox {sandbox}"))?.lock();
        Ok(self.read_q(Some(&ov), cube, coord))
    }

    /// Every stored leaf cell of a cube as a sandbox sees it (fed-but-empty markers included).
    /// Leaf cells a sandbox sees as existing but empty (fed-but-empty markers): those its overlay
    /// holds, or with `all` every one it sees (a sandbox whose engine is its own), by coordinate.
    pub fn empty_cells_in(&self, sandbox: u32, cube: usize, all: bool) -> Vec<Vec<u32>> {
        let n = self.model.ndims(cube);
        if !self.overlays.contains_key(&sandbox) {
            return Vec::new();
        }
        let keys: Vec<K> = {
            let ov = self.overlays[&sandbox].lock();
            let seen = self.seen(&ov, cube);
            let mut keys: Vec<K> = seen.iter().filter(|(_, v)| *v == Some(0)).map(|(k, _)| k).collect();
            if all {
                // Dec 13: the store's empty cells picked out as it is read, not every cell listed
                // first (a 16 GB list at a billion cells ran the server out of memory when a
                // totals rule was committed).
                keys.par_extend(self.cubes[cube].leaf.par_iter().filter(|&(k, v)| v == 0 && !seen.contains_key(&k)).map(|(k, _)| k));
            }
            keys
        };
        let mut out: Vec<Vec<u32>> = keys
            .into_iter()
            .map(|k| {
                let mut c = vec![0u32; n];
                k.unpack(&self.cubes[cube].packer, &mut c);
                c
            })
            .collect();
        out.sort_unstable();
        out
    }

    /// Is this leaf cell an existing but empty rule cell in the base?
    pub fn is_empty_cell(&self, cube: usize, coord: &[u32]) -> bool {
        let m = &self.model;
        cube < m.cubes.len()
            && coord.len() == m.ndims(cube)
            && coord.iter().enumerate().all(|(p, &e)| (e as usize) < m.dim(cube, p).n())
            && self.cubes[cube].leaf.get(&K::pack(&self.cubes[cube].packer, coord)) == Some(0)
    }

    pub fn leaf_cells_in(&self, sandbox: Option<u32>, cube: usize) -> Result<Vec<(K, i64)>, String> {
        let cs = &self.cubes[cube];
        let Some(id) = sandbox else { return Ok(cs.leaf.iter().collect()) };
        let ov = self.overlays.get(&id).ok_or_else(|| format!("no sandbox {id}"))?.lock();
        Ok(self.leaf_cells_seen(&ov, cube))
    }

    fn leaf_cells_seen(&self, ov: &Overlay<K>, cube: usize) -> Vec<(K, i64)> {
        let cells = self.seen(ov, cube);
        let mut out: Vec<(K, i64)> = self.cubes[cube].leaf.iter().filter(|(k, _)| !cells.contains_key(k)).collect();
        out.extend(cells.iter().filter_map(|(k, v)| v.map(|v| (k, v))));
        out
    }

    /// Non-empty leaf cells of a cube as a sandbox (or the base) sees them, whose element in every
    /// dimension is kept by `keep`, sorted by coordinate. Values are at their storage scale.
    pub fn cells_where(&self, sandbox: Option<u32>, cube: usize, keep: &[Vec<bool>]) -> Result<Vec<(Vec<u32>, i64)>, String> {
        let cs = &self.cubes[cube];
        let n = self.model.ndims(cube);
        let guard = match sandbox {
            Some(id) => Some(self.overlays.get(&id).ok_or_else(|| format!("no sandbox {id}"))?.lock()),
            None => None,
        };
        let ov = guard.as_deref();
        let seen = ov.map(|o| self.seen(o, cube));
        let kept = |k: &K| -> Option<Vec<u32>> {
            let mut c = vec![0u32; n];
            k.unpack(&cs.packer, &mut c);
            if c.iter().enumerate().all(|(p, &e)| keep[p][e as usize]) {
                Some(c)
            } else {
                None
            }
        };
        let tables = keep_tables(self, cube, keep);
        let dw = keep_weights(self, cube, &tables);
        let mut out: Vec<(Vec<u32>, i64)> = cs
            .leaf
            .matching(&dw)
            .filter(|(k, v)| *v != 0 && seen.as_ref().is_none_or(|s| !s.contains_key(k)))
            .filter_map(|(k, v)| kept(&k).map(|c| (c, v)))
            .collect();
        if let Some(s) = &seen {
            out.extend(s.iter().filter_map(|(k, v)| match v {
                Some(v) if v != 0 => kept(&k).map(|c| (c, v)),
                _ => None,
            }));
        }
        out.par_sort_unstable();
        Ok(out)
    }

    /// Dec 9 (step 3): whether a cube stores any cell in `keep`, a zero included (a rule's zero
    /// result is a stored cell; cells_where leaves zeros out), as the sandbox sees it.
    pub fn stores_any(&self, sandbox: Option<u32>, cube: usize, keep: &[Vec<bool>]) -> Result<bool, String> {
        let cs = &self.cubes[cube];
        let n = self.model.ndims(cube);
        let guard = match sandbox {
            Some(id) => Some(self.overlays.get(&id).ok_or_else(|| format!("no sandbox {id}"))?.lock()),
            None => None,
        };
        let ov = guard.as_deref();
        let seen = ov.map(|o| self.seen(o, cube));
        let kept = |k: &K| -> bool {
            let mut c = vec![0u32; n];
            k.unpack(&cs.packer, &mut c);
            c.iter().enumerate().all(|(p, &e)| keep[p][e as usize])
        };
        if let Some(s) = &seen {
            if s.iter().any(|(k, v)| v.is_some() && kept(&k)) {
                return Ok(true);
            }
        }
        let tables = keep_tables(self, cube, keep);
        let dw = keep_weights(self, cube, &tables);
        Ok(cs.leaf.matching(&dw).any(|(k, _)| seen.as_ref().is_none_or(|s| !s.contains_key(&k)) && kept(&k)))
    }

    /// Dec 10: the base's non-zero leaf cells of a cube whose coordinate `keep` accepts, read one
    /// at a time (no list of every cell: a delete's clears at full size).
    pub fn base_cells_if(&self, cube: usize, keep: &(dyn Fn(&[u32]) -> bool + Sync)) -> Vec<(Vec<u32>, i64)> {
        let cs = &self.cubes[cube];
        let n = self.model.ndims(cube);
        let p = &cs.packer;
        let mut out: Vec<(Vec<u32>, i64)> = cs.leaf.par_iter().filter(|(_, v)| *v != 0).filter_map(|(k, v)| {
            let mut c = vec![0u32; n];
            k.unpack(p, &mut c);
            keep(&c).then_some((c, v))
        }).collect();
        out.par_sort_unstable();
        out
    }

    /// The base's non-zero leaf cells of a cube as packed keys, sorted by coordinate (first
    /// position first, as cells_where sorts), for a caller that names them one at a time (an
    /// export): 16 bytes a cell rather than a coordinate list each (Dec 6: a 100M-cell export
    /// held ~23 GB and the server died).
    pub fn base_cells_sorted(&self, cube: usize) -> Vec<(K, i64)> {
        let cs = &self.cubes[cube];
        let n = self.model.ndims(cube);
        let mut out: Vec<(K, i64)> = cs.leaf.par_iter().filter(|(_, v)| *v != 0).collect();
        let p = &cs.packer;
        out.par_sort_unstable_by(|a, b| {
            (0..n).map(|pos| a.0.get(p, pos).cmp(&b.0.get(p, pos))).find(|o| o.is_ne()).unwrap_or(std::cmp::Ordering::Equal)
        });
        out
    }

    /// `base_cells_sorted` a batch at a time (item 5, Dec 13: an export of a billion-cell cube
    /// collected every cell, 16 to 32 GB, before writing the first). A cube of up to
    /// `SORTED_BATCH` cells is one batch; a bigger one is cut by the leading coordinates (the
    /// fewest that fit a count table and bring each value's cells under the batch, so a value with
    /// more cells is a batch of its own), each batch one pass over the store. Same order.
    pub fn base_cells_sorted_iter(&self, cube: usize) -> impl Iterator<Item = (K, i64)> + '_ {
        let cs = &self.cubes[cube];
        let n = self.model.ndims(cube);
        let p = &cs.packer;
        let sizes: Vec<usize> = (0..n).map(|q| self.model.dim(cube, q).n().max(1)).collect();
        let batch = std::env::var("NIISA_SORTED_BATCH").ok().and_then(|v| v.parse().ok()).unwrap_or(SORTED_BATCH);
        // The prefix length and each prefix's cells: (lead, counts); lead 0 = one batch.
        let (lead, counts) = if cs.leaf.len() <= batch {
            (0, vec![cs.leaf.len()])
        } else {
            let mut best = (0, vec![cs.leaf.len()]);
            let mut width = 1usize;
            for j in 1..=n {
                width = width.saturating_mul(sizes[j - 1]);
                if width > 1 << 22 {
                    break;
                }
                let counts = cs
                    .leaf
                    .par_iter()
                    .filter(|(_, v)| *v != 0)
                    .fold(|| vec![0usize; width], |mut c, (k, _)| {
                        c[(0..j).fold(0, |a, q| a * sizes[q] + k.get(p, q) as usize)] += 1;
                        c
                    })
                    .reduce(|| vec![0usize; width], |mut a, b| {
                        a.iter_mut().zip(b).for_each(|(x, y)| *x += y);
                        a
                    });
                let fits = counts.iter().all(|&c| c <= batch);
                best = (j, counts);
                if fits {
                    break;
                }
            }
            best
        };
        // Consecutive prefixes grouped up to the batch: [lo, hi) ranges of prefix numbers.
        let mut ranges: Vec<(usize, usize)> = Vec::new();
        let (mut lo, mut sum) = (0usize, 0usize);
        for (i, &c) in counts.iter().enumerate() {
            if sum > 0 && sum + c > batch {
                ranges.push((lo, i));
                lo = i;
                sum = 0;
            }
            sum += c;
        }
        ranges.push((lo, counts.len()));
        let cmp = move |a: &(K, i64), b: &(K, i64)| (0..n).map(|q| a.0.get(p, q).cmp(&b.0.get(p, q))).find(|o| o.is_ne()).unwrap_or(std::cmp::Ordering::Equal);
        let sizes2 = sizes.clone();
        ranges.into_iter().flat_map(move |(lo, hi)| {
            let prefix = |k: &K| (0..lead).fold(0, |a, q| a * sizes2[q] + k.get(p, q) as usize);
            let mut out: Vec<(K, i64)> = cs.leaf.par_iter().filter(|(k, v)| *v != 0 && (lead == 0 || (lo..hi).contains(&prefix(k)))).collect();
            out.par_sort_unstable_by(cmp);
            out.into_iter()
        })
    }

    /// A packed key of a cube as its coordinate.
    pub fn unpack_key(&self, cube: usize, k: K, out: &mut [u32]) {
        k.unpack(&self.cubes[cube].packer, out);
    }

    /// The distinct combinations of the coordinates at positions `at` among the cube's stored
    /// (non-zero) cells that `keep` keeps: cells_where's cells reduced to those positions,
    /// without collecting every cell (Nov 28: a link over a 100M-cell cube collected them all).
    pub fn distinct_where(&self, cube: usize, keep: &[Vec<bool>], at: &[usize]) -> std::collections::BTreeSet<Vec<u32>> {
        let cs = &self.cubes[cube];
        let n = self.model.ndims(cube);
        let tables = keep_tables(self, cube, keep);
        let dw = keep_weights(self, cube, &tables);
        let set = cs
            .leaf
            .matching(&dw)
            .filter(|(_, v)| *v != 0)
            .fold(FxHashSet::default, |mut acc: FxHashSet<[u32; MAXD]>, (k, _)| {
                let mut c = [0u32; MAXD];
                k.unpack(&cs.packer, &mut c[..n]);
                if c[..n].iter().enumerate().all(|(p, &e)| keep[p][e as usize]) {
                    let mut g = [0u32; MAXD];
                    for (i, &p) in at.iter().enumerate() {
                        g[i] = c[p];
                    }
                    acc.insert(g);
                }
                acc
            })
            .reduce(FxHashSet::default, |mut a, mut b| {
                if b.len() > a.len() {
                    std::mem::swap(&mut a, &mut b);
                }
                a.extend(b);
                a
            });
        set.into_iter().map(|g| g[..at.len()].to_vec()).collect()
    }

    /// A link's scan of a cube (incremental links, docs/links-incremental.md): per combination of
    /// the coordinates at positions `at` among the stored non-zero cells `keep` keeps, how many
    /// there are, and their sum weighted as the total at `base` (its other positions) reads them,
    /// as group_sums sums them.
    /// A link scan's frame: the scale its sums are kept at, and the weight tables of the
    /// positions it sums (all but `at`), at `base`'s elements, with their common denominator.
    fn link_frame(&self, cube: usize, at: &[usize], base: &[u32]) -> LinkScan {
        let n = self.model.ndims(cube);
        let scale = (0..n)
            .flat_map(|p| self.model.dim(cube, p).ntype.iter().flatten().filter(|t| !t.float).map(|t| t.store_scale()))
            .chain([self.model.cubes[cube].default_type.store_scale()])
            .max()
            .unwrap();
        let fixed: Vec<(usize, std::sync::Arc<crate::model::WTable>)> =
            (0..n).filter(|p| !at.contains(p)).map(|p| (p, self.model.dim(cube, p).weight_table(base[p]))).collect();
        let den = fixed.iter().fold(1i128, |d, (_, t)| d * t.den as i128);
        LinkScan { scale, den, fixed, cells: FxHashMap::default() }
    }

    /// Dec 11: a scan made by another engine taken over by this one (a structure commit that left
    /// the cube's cells as they were): its sums stand when this engine's frame gives every element
    /// the old one knew the same weight, the same scale and denominator (new elements hold no cell
    /// of the cube). The scan then takes this engine's tables; false when anything differs.
    pub fn link_scan_carry(&self, scan: &mut LinkScan, cube: usize, at: &[usize], base: &[u32]) -> bool {
        let now = self.link_frame(cube, at, base);
        let same = now.scale == scan.scale && now.den == scan.den && now.fixed.len() == scan.fixed.len()
            && now.fixed.iter().zip(&scan.fixed).all(|((p, t), (q, u))| {
                p == q && t.den == u.den && t.num.len() >= u.num.len() && t.under.len() >= u.under.len()
                    && t.num[..u.num.len()] == u.num[..] && t.under[..u.under.len()] == u.under[..]
            });
        if same {
            scan.fixed = now.fixed;
        }
        same
    }

    pub fn link_scan(&self, cube: usize, keep: &[Vec<bool>], at: &[usize], base: &[u32]) -> LinkScan {
        let cs = &self.cubes[cube];
        let n = self.model.ndims(cube);
        let mut scan = self.link_frame(cube, at, base);
        let tables = keep_tables(self, cube, keep);
        let dw = keep_weights(self, cube, &tables);
        let s = &scan;
        let cells = cs
            .leaf
            .matching(&dw)
            .filter(|(_, v)| *v != 0)
            .fold(FxHashMap::default, |mut acc: FxHashMap<u128, (u32, i128)>, (k, v)| {
                let mut c = [0u32; MAXD];
                k.unpack(&cs.packer, &mut c[..n]);
                if c[..n].iter().enumerate().all(|(p, &e)| keep[p][e as usize]) {
                    let e = acc.entry(at_key(at, &c)).or_insert((0, 0));
                    e.0 += 1;
                    e.1 += self.link_weight(cube, s, &c[..n], v);
                }
                acc
            })
            .reduce(FxHashMap::default, |mut a, mut b| {
                if b.len() > a.len() {
                    std::mem::swap(&mut a, &mut b);
                }
                for (k, (n, w)) in b {
                    let e = a.entry(k).or_insert((0, 0));
                    e.0 += n;
                    e.1 += w;
                }
                a
            });
        scan.cells = cells;
        scan
    }

    /// A stored value's part of its combination's sum in a link scan (group_sums' weighting).
    fn link_weight(&self, cube: usize, scan: &LinkScan, c: &[u32], v: i64) -> i128 {
        if v == 0 || self.model.cell_type(cube, c).float {
            return 0;
        }
        let w = scan.fixed.iter().fold(v as i128, |w, (p, t)| w * t.num[c[*p] as usize] as i128);
        if w == 0 {
            0
        } else {
            w * pow10(scan.scale - self.model.store_scale(cube, c))
        }
    }

    /// A link scan brought up to date with the cube's cells changed since pinned `version`: the
    /// combinations whose count or sum moved. None (read in full instead) when the version is not
    /// pinned, a text of `text_cubes` changed (a link mapping an attribute reads it), or more than
    /// `limit` cells the link reads (under `keep`) changed.
    pub fn link_update(&self, scan: &mut LinkScan, version: u64, cube: usize, keep: &[Vec<bool>], at: &[usize], text_cubes: &[usize],
                       limit: usize) -> Option<FxHashSet<u128>> {
        if !self.versions.is_pinned(version) || self.versions.texts_changed_since(version, text_cubes) {
            return None;
        }
        let cs = &self.cubes[cube];
        let n = self.model.ndims(cube);
        // Only changes the link reads count toward the limit: a commit re-running an allocation
        // in another measure changed 2.9M cells, none of them read by the link, and sent it to a
        // full read of 4.2M combinations every time (Dec 4 trial, 7 to 8 s per commit).
        let mut cells: Vec<(K, Option<i64>)> = Vec::new();
        let mut c = [0u32; MAXD];
        for (k, old) in self.versions.changed_since(version, cube) {
            k.unpack(&cs.packer, &mut c[..n]);
            if !c[..n].iter().enumerate().all(|(p, &e)| keep[p][e as usize]) {
                continue;
            }
            if cells.len() >= limit {
                return None;
            }
            cells.push((k, old));
        }
        let shared: &LinkScan = scan;
        // Per change: its combination, and what it adds to the count and to the sum.
        let deltas: Vec<(u128, i64, i128)> = cells.par_iter().filter_map(|(k, old)| {
            let (old, new) = (old.unwrap_or(0), cs.leaf.get(k).unwrap_or(0));
            if old == new {
                return None;
            }
            let mut c = [0u32; MAXD];
            k.unpack(&cs.packer, &mut c[..n]);
            if !c[..n].iter().enumerate().all(|(p, &e)| keep[p][e as usize]) {
                return None;
            }
            let count = (new != 0) as i64 - (old != 0) as i64;
            let dw = self.link_weight(cube, shared, &c[..n], new) - self.link_weight(cube, shared, &c[..n], old);
            Some((at_key(at, &c), count, dw))
        }).collect();
        let mut moved = FxHashSet::default();
        for (g, count, dw) in deltas {
            let e = scan.cells.entry(g).or_insert((0, 0));
            e.0 = (e.0 as i64 + count) as u32;
            e.1 += dw;
            if e.0 == 0 {
                scan.cells.remove(&g);
            }
            moved.insert(g);
        }
        Some(moved)
    }

    /// Whether a link scan's sum gives this cell's value: a number no rule calculates (a leaf's
    /// is its stored value, a total's the weighted sum of its leaves).
    pub fn link_summable(&self, cube: usize, coord: &[u32]) -> bool {
        let t = self.model.cell_type(cube, coord);
        !t.text && !t.float && self.model.winning(cube, coord, self.model.is_leaf_coord(cube, coord)).is_none()
    }

    /// Would reading this cell scan the leaf store? True for a fixed consolidated cell with no
    /// rule that no stored view answers (the cells `grid_sums` can answer in bulk).
    pub fn scans(&self, cube: usize, coord: &[u32]) -> bool {
        !self.model.is_leaf_coord(cube, coord)
            && self.model.winning(cube, coord, false).is_none()
            && !self.model.cell_type(cube, coord).float
            && self.no_view_answers(cube, coord)
    }

    /// Dec 11: whether the leaf store answers `g` (pick_source gives None). When no report view
    /// can answer it, that is so whatever the costs, which pick_source prices with a weight
    /// table as long as each dimension per position (a 1,000 x 12 grid of totals over 250,000
    /// items rebuilt them for every cell). NIISA_CHECK_PICK=1 compares with pick_source.
    fn no_view_answers(&self, cube: usize, g: &[u32]) -> bool {
        let cs = &self.cubes[cube];
        let none_can = !cs.views.iter().any(|v| v.report && !v.broken && v.can_answer(&self.model, cube, g));
        if none_can {
            if std::env::var("NIISA_CHECK_PICK").is_ok_and(|v| v == "1") {
                assert!(self.pick_source(cube, g).0.is_none(), "NIISA_CHECK_PICK: a view answers a cell no view can answer");
            }
            return true;
        }
        self.pick_source(cube, g).0.is_none()
    }

    /// Weighted sums of a grid of consolidated cells in one leaf scan: `base` with each axis
    /// position set to each of its elements (row-major over the axes). Each sum is exact, at
    /// the largest store scale of the cube's fixed types (returned with them), over the stored leaves (inputs and materialised rule cells)
    /// as the sandbox sees them. A caller rounds it to the cell's type, as `read_q` does.
    /// Under fractional weights each sum is of integer numerators over its entry in the returned
    /// denominators (1 when the weights are whole).
    pub fn grid_sums(&self, sandbox: Option<u32>, cube: usize, base: &[u32], axes: &[(usize, Vec<u32>)]) -> Result<(Vec<i128>, u32, Vec<i128>), String> {
        let cs = &self.cubes[cube];
        let n = self.model.ndims(cube);
        let grid_scale = (0..n)
            .flat_map(|p| self.model.dim(cube, p).ntype.iter().flatten().filter(|t| !t.float).map(|t| t.store_scale()))
            .chain([self.model.cubes[cube].default_type.store_scale()])
            .max()
            .unwrap();
        let guard = match sandbox {
            Some(id) => Some(self.overlays.get(&id).ok_or_else(|| format!("no sandbox {id}"))?.lock()),
            None => None,
        };
        let ov = guard.as_deref();
        let seen = ov.map(|o| self.seen(o, cube));
        let is_axis = |p: usize| axes.iter().any(|a| a.0 == p);
        let fixed: Vec<(usize, std::sync::Arc<crate::model::WTable>)> =
            (0..n).filter(|&p| !is_axis(p)).map(|p| (p, self.model.dim(cube, p).weight_table(base[p]))).collect();
        let fixed_den = fixed.iter().fold(1i128, |d, (_, t)| d * t.den as i128);
        // Per axis: each element's weights from its own subtree (Dim::weights_under), not a
        // table as long as the dimension per element. NIISA_CHECK_GRID_WEIGHTS=1 compares them
        // with the tables.
        let check = std::env::var("NIISA_CHECK_GRID_WEIGHTS").is_ok_and(|v| v == "1");
        let axis_weights: Vec<Vec<(Vec<(u32, i32)>, i64)>> = axes.iter().map(|(p, elems)| {
            let dim = self.model.dim(cube, *p);
            elems.par_iter().map(|&e| {
                let w = dim.weights_under(e);
                if check {
                    let t = dim.weight_table(e);
                    let full: Vec<(u32, i32)> = t.num.iter().enumerate().filter(|(_, &x)| x != 0).map(|(x, &n)| (x as u32, n)).collect();
                    assert!(full == w.0 && t.den == w.1, "NIISA_CHECK_GRID_WEIGHTS: the weights under {} in {} differ", dim.names[e as usize], dim.name);
                }
                w
            }).collect()
        }).collect();
        let axis_dens: Vec<Vec<i128>> = axis_weights.iter().map(|ws| ws.iter().map(|w| w.1 as i128).collect()).collect();
        // Per axis: for each element id, the (index along the axis, weight) of every axis
        // element it sits under.
        let under: Vec<Vec<Vec<(u32, i64)>>> = axes
            .iter()
            .zip(&axis_weights)
            .map(|((p, _), ws)| {
                let dim = self.model.dim(cube, *p);
                let mut by_leaf = vec![Vec::new(); dim.n()];
                for (i, (nums, _)) in ws.iter().enumerate() {
                    for &(x, w) in nums {
                        by_leaf[x as usize].push((i as u32, w as i64));
                    }
                }
                by_leaf
            })
            .collect();
        let strides: Vec<usize> = (0..axes.len()).map(|a| axes[a + 1..].iter().map(|x| x.1.len()).product()).collect();
        let size: usize = axes.iter().map(|a| a.1.len()).product();
        let add = |acc: &mut Vec<i128>, k: K, v: i64| {
            if v == 0 {
                return;
            }
            let mut c = [0u32; MAXD];
            k.unpack(&cs.packer, &mut c[..n]);
            let mut w = v as i128;
            for (p, t) in &fixed {
                let x = t.num[c[*p] as usize];
                if x == 0 {
                    return;
                }
                w *= x as i128;
            }
            let t = self.model.cell_type(cube, &c[..n]);
            if t.float {
                return;
            }
            w *= pow10(grid_scale - self.model.store_scale(cube, &c[..n]));
            // Every combination of axis elements the cell sits under.
            let mut stack: Vec<(usize, usize, i128)> = vec![(0, 0, w)];
            while let Some((a, idx, w)) = stack.pop() {
                if a == axes.len() {
                    acc[idx] += w;
                    continue;
                }
                for &(i, x) in &under[a][c[axes[a].0] as usize] {
                    stack.push((a + 1, idx + i as usize * strides[a], w * x as i128));
                }
            }
        };
        // Only cells under the grid: each axis position keeps the leaves under any of its
        // elements, every other position the leaves under the base element.
        let keep: Vec<Vec<bool>> = (0..n)
            .map(|p| match axes.iter().position(|a| a.0 == p) {
                Some(a) => under[a].iter().map(|v| !v.is_empty()).collect(),
                None => fixed.iter().find(|f| f.0 == p).unwrap().1.num.iter().map(|&w| w != 0).collect(),
            })
            .collect();
        let tables = keep_tables(self, cube, &keep);
        let dw = keep_weights(self, cube, &tables);
        let base_part = cs
            .leaf
            .matching(&dw)
            .filter(|(k, _)| seen.as_ref().is_none_or(|s| !s.contains_key(k)))
            .fold(|| vec![0i128; size], |mut acc, (k, v)| {
                add(&mut acc, k, v);
                acc
            })
            .reduce(|| vec![0i128; size], |mut a, b| {
                a.iter_mut().zip(b).for_each(|(x, y)| *x += y);
                a
            });
        let mut sums = base_part;
        if let Some(s) = &seen {
            for (k, v) in s.iter() {
                add(&mut sums, k, v.unwrap_or(0));
            }
        }
        let mut dens = vec![fixed_den; size];
        for (idx, d) in dens.iter_mut().enumerate() {
            for (a, ad) in axis_dens.iter().enumerate() {
                *d *= ad[(idx / strides[a]) % axes[a].1.len()];
            }
        }
        Ok((sums, grid_scale, dens))
    }

    /// The base's sums of `base` with the leaf elements at `by` set to each combination the cube
    /// holds cells for, in one leaf scan: by combination, with their scale and denominator (as
    /// `grid_sums`, for combinations too sparse for a grid).
    pub fn group_sums(&self, cube: usize, base: &[u32], by: &[usize]) -> (HashMap<Vec<u32>, i128>, u32, i128) {
        let cs = &self.cubes[cube];
        let n = self.model.ndims(cube);
        let scale = (0..n)
            .flat_map(|p| self.model.dim(cube, p).ntype.iter().flatten().filter(|t| !t.float).map(|t| t.store_scale()))
            .chain([self.model.cubes[cube].default_type.store_scale()])
            .max()
            .unwrap();
        let fixed: Vec<(usize, std::sync::Arc<crate::model::WTable>)> =
            (0..n).filter(|p| !by.contains(p)).map(|p| (p, self.model.dim(cube, p).weight_table(base[p]))).collect();
        let den = fixed.iter().fold(1i128, |d, (_, t)| d * t.den as i128);
        let keep: Vec<Vec<bool>> = (0..n)
            .map(|p| match fixed.iter().find(|f| f.0 == p) {
                Some((_, t)) => t.num.iter().map(|&w| w != 0).collect(),
                None => vec![true; self.model.dim(cube, p).n()],
            })
            .collect();
        let tables = keep_tables(self, cube, &keep);
        let dw = keep_weights(self, cube, &tables);
        // Grouped by a key on the stack, not a Vec per cell (Nov 28: a link reading a 100M-cell
        // cube's totals allocated one per cell).
        let sums = cs
            .leaf
            .matching(&dw)
            .fold(FxHashMap::default, |mut acc: FxHashMap<[u32; MAXD], i128>, (k, v)| {
                let mut c = [0u32; MAXD];
                k.unpack(&cs.packer, &mut c[..n]);
                let t = self.model.cell_type(cube, &c[..n]);
                if v != 0 && !t.float {
                    let w = fixed.iter().fold(v as i128, |w, (p, t)| w * t.num[c[*p] as usize] as i128);
                    if w != 0 {
                        let mut g = [0u32; MAXD];
                        for (i, &p) in by.iter().enumerate() {
                            g[i] = c[p];
                        }
                        *acc.entry(g).or_insert(0) += w * pow10(scale - self.model.store_scale(cube, &c[..n]));
                    }
                }
                acc
            })
            .reduce(FxHashMap::default, |mut a, mut b| {
                if b.len() > a.len() {
                    std::mem::swap(&mut a, &mut b);
                }
                for (k, v) in b {
                    *a.entry(k).or_insert(0) += v;
                }
                a
            });
        let sums: HashMap<Vec<u32>, i128> = sums.into_iter().map(|(g, v)| (g[..by.len()].to_vec(), v)).collect();
        (sums, scale, den)
    }

    /// A grid sum (at `scale`, over `den`) as the cell's value, rounded to its type as `read_q` does.
    pub fn grid_value(&self, cube: usize, coord: &[u32], sum: i128, scale: u32, den: i128) -> Option<Q> {
        self.fixed_q_over(cube, coord, sum, scale, den)
    }

    fn leaf_get(&self, ov: Option<&Overlay<K>>, ci: usize, k: K) -> Option<i64> {
        if let Some(o) = ov {
            if let Some(v) = self.seen(o, ci).get(&k) {
                return v;
            }
        }
        self.cubes[ci].leaf.get(&k)
    }

    /// Set a leaf cell in a sandbox; returns the change in its value.
    fn overlay_set(&self, ov: &mut Overlay<K>, ci: usize, k: K, new: Option<i64>) -> i64 {
        let cs = &self.cubes[ci];
        let base = self.base_at(ov, ci, &k);
        let old = match ov.cells[ci].get(&k) {
            Some(&v) => v,
            None => base,
        };
        if old == new {
            return 0;
        }
        if new == base {
            ov.cells[ci].remove(&k);
        } else {
            ov.cells[ci].insert(k, new);
        }
        let delta = new.unwrap_or(0) - old.unwrap_or(0);
        if delta != 0 {
            let n = self.model.ndims(ci);
            let mut c = [0u32; MAXD];
            k.unpack(&cs.packer, &mut c[..n]);
            for v in ov.deltas[ci].iter_mut() {
                v.push(&cs.packer, &c[..n], delta);
            }
        }
        delta
    }

    /// The cube's views changed: rebuild every sandbox's delta views for it from its cells.
    fn resync_overlays(&mut self, ci: usize) {
        if self.overlays.is_empty() && self.steps.is_empty() {
            return;
        }
        let overlays = std::mem::take(&mut self.overlays);
        for ov in overlays.values() {
            let mut ov = ov.lock();
            let deltas = self.delta_views_against(ci, ov.cells[ci].iter().map(|(k, v)| (*k, *v)), |k| self.base_at(&ov, ci, k));
            ov.deltas[ci] = deltas;
        }
        self.overlays = overlays;
        let fresh = self.step_views(ci);
        for (s, f) in self.steps.values_mut().zip(fresh) {
            s[ci] = f;
        }
    }

    /// One view per view of the cube's, holding some cells' differences from the base.
    fn delta_views(&self, ci: usize, cells: &FxHashMap<K, Option<i64>>) -> Vec<View<K>> {
        let leaf = &self.cubes[ci].leaf;
        self.delta_views_against(ci, cells.iter().map(|(k, v)| (*k, *v)), |k| leaf.get(k))
    }

    /// One view per view of the cube's, holding some cells' differences from `base`.
    fn delta_views_against(&self, ci: usize, cells: impl Iterator<Item = (K, Option<i64>)>, base: impl Fn(&K) -> Option<i64>) -> Vec<View<K>> {
        let n = self.model.ndims(ci);
        let cs = &self.cubes[ci];
        let mut deltas: Vec<View<K>> = cs.views.iter().map(|v| v.empty_like()).collect();
        for (k, v) in cells {
            let k = &k;
            let d = v.unwrap_or(0) - base(k).unwrap_or(0);
            if d != 0 {
                let mut c = [0u32; MAXD];
                k.unpack(&cs.packer, &mut c[..n]);
                for view in deltas.iter_mut() {
                    view.push(&cs.packer, &c[..n], d);
                }
            }
        }
        deltas
    }

    // ----- inspection --------------------------------------------------------------------
    pub fn memory_report(&self) -> serde_json::Value {
        let mut cubes = Vec::new();
        for (ci, cs) in self.cubes.iter().enumerate() {
            let leaf_bytes = cs.leaf.allocation_size();
            let zero = cs.leaf.iter().filter(|(_, v)| *v == 0).count();
            // Counted when asked: a count kept on each write drifted (base writes did not keep
            // it, so a fold clearing a cell took it below zero and panicked).
            let n = self.model.ndims(ci);
            let inputs = if self.model.cubes[ci].rules.is_empty() {
                cs.leaf.len()
            } else {
                cs.leaf.iter().filter(|(k, _)| {
                    let mut c = [0u32; MAXD];
                    k.unpack(&cs.packer, &mut c[..n]);
                    self.model.winning(ci, &c[..n], true).is_none()
                }).count()
            };
            let views: Vec<_> = cs
                .views
                .iter()
                .map(|v| serde_json::json!({"name": v.name, "cells": v.data.len(), "bytes": v.data.allocation_size()}))
                .collect();
            let view_bytes: usize = cs.views.iter().map(|v| v.data.allocation_size()).sum();
            cubes.push(serde_json::json!({
                "cube": self.model.cubes[ci].name,
                "key_bits": cs.packer.bits,
                "key_type": format!("u{}", K::BITS),
                "input_cells": inputs,
                "leaf_cells": cs.leaf.len(),
                "leaf_chunks": cs.leaf.chunk_count(),
                "fed_empty_rule_cells": zero,
                "leaf_bytes": leaf_bytes,
                "leaf_bytes_per_cell": if cs.leaf.is_empty() { 0.0 } else { leaf_bytes as f64 / cs.leaf.len() as f64 },
                "view_cells": cs.views.iter().map(|v| v.data.len()).sum::<usize>(),
                "view_bytes": view_bytes,
                "views": views,
            }));
        }
        serde_json::json!(cubes)
    }

    /// A cube's memory (resources.rs), from allocation sizes and without reading a cell: its leaf
    /// cells (inputs and rule results), its aggregates, and how many aggregates there are.
    pub fn cube_bytes(&self, ci: usize) -> (usize, usize, usize) {
        let cs = &self.cubes[ci];
        let views: usize = cs.views.iter().map(|v| v.data.allocation_size()).sum();
        (cs.leaf.allocation_size() + cs.input_sample.capacity() * std::mem::size_of::<K>(), views, cs.views.len())
    }

    /// What an open sandbox's overlay holds in this engine, per cube: its changed cells (counted
    /// from the map's capacity: estimated) and its aggregates' differences (allocation sizes).
    pub fn overlay_bytes(&self, id: u32) -> Vec<usize> {
        let Some(o) = self.overlays.get(&id).map(|o| o.lock()) else { return vec![0; self.cubes.len()] };
        (0..self.cubes.len())
            .map(|ci| {
                let cells = o.cells.get(ci).map_or(0, |m| crate::resources::std_map_bytes::<K, Option<i64>>(m.capacity()));
                let deltas: usize = o.deltas.get(ci).map_or(0, |vs| vs.iter().map(|v| v.data.allocation_size()).sum());
                cells + deltas
            })
            .collect()
    }

    /// The cache of totals read (resources.rs), estimated from its capacity.
    pub fn cache_bytes(&self) -> usize {
        self.cache.try_lock().map_or(0, |c| crate::resources::std_map_bytes::<(usize, K), (u64, Option<Q>)>(c.capacity()))
    }

    /// Everything this engine holds, summed: cubes, open overlays and the runtime dimensions
    /// (for a sandbox's own engine, or the base's earlier one kept for its sandboxes).
    pub fn total_bytes(&self) -> usize {
        let cubes: usize = (0..self.cubes.len()).map(|ci| { let (l, v, _) = self.cube_bytes(ci); l + v }).sum();
        let overlays: usize = self.overlays.keys().map(|&id| self.overlay_bytes(id).iter().sum::<usize>()).sum();
        let steps: usize = self.steps.values().flatten().flatten().map(|v| v.data.allocation_size()).sum();
        cubes + overlays + steps + self.model.dims.iter().map(|d| d.estimated_bytes()).sum::<usize>()
    }
}

pub fn max_rss_bytes() -> u64 {
    unsafe {
        let mut usage: libc::rusage = std::mem::zeroed();
        libc::getrusage(libc::RUSAGE_SELF, &mut usage);
        usage.ru_maxrss as u64 * if cfg!(target_os = "macos") { 1 } else { 1024 } // KB on Linux
    }
}

/// Leaf-store scan weights for each dimension of a cube.
/// Per position, a 0/1 weight table of the leaves `keep` admits, and those leaves ascending.
fn keep_tables<K: Key>(e: &Engine<K>, cube: usize, keep: &[Vec<bool>]) -> Vec<(Vec<i32>, Vec<u32>, bool)> {
    keep.iter()
        .enumerate()
        .map(|(p, k)| {
            let dim = e.model.dim(cube, p);
            let table: Vec<i32> = k.iter().map(|&x| x as i32).collect();
            let nonzero: Vec<u32> = dim.leaves.iter().copied().filter(|&x| k[x as usize]).collect();
            let all = nonzero.len() == dim.leaves.len();
            (table, nonzero, all)
        })
        .collect()
}

fn keep_weights<'a, K: Key>(e: &Engine<K>, cube: usize, t: &'a [(Vec<i32>, Vec<u32>, bool)]) -> Vec<DimWeights<'a>> {
    t.iter()
        .enumerate()
        .map(|(p, (table, nonzero, all))| DimWeights { table, all_ones: *all, nonzero, leaves: e.model.dim(cube, p).leaves.len() })
        .collect()
}

fn dim_weights<'a, K: Key>(e: &'a Engine<K>, cube: usize, lw: &'a [std::sync::Arc<LeafWeights>]) -> Vec<DimWeights<'a>> {
    lw.iter()
        .enumerate()
        .map(|(p, w)| DimWeights { table: &w.table.num, all_ones: w.all_ones, nonzero: &w.nonzero, leaves: e.model.dim(cube, p).leaves.len() })
        .collect()
}

#[cfg(test)]
mod dec_q_tests {
    use super::*;

    #[test]
    fn decimals_become_fractions() {
        for (text, n, d) in [("1.5", 3, 2), ("-0.000123", -123, 1_000_000), ("1E+3", 1000, 1), ("0", 0, 1),
                             ("0.333333333333333333333333333333333333333333333333", 333_333_333_333_333_333_333_333_333_333i128, 1_000_000_000_000_000_000_000_000_000_000i128)] {
            let Some(crate::dec::Parsed::Finite(x)) = Dec::parse(text) else { panic!() };
            assert_eq!(dec_to_q(&x), Q::new(n, d), "{text}");
        }
        let Some(crate::dec::Parsed::Finite(tiny)) = Dec::parse("1E-45") else { panic!() };
        assert_eq!(dec_to_q(&tiny), Q::ZERO);
        assert_eq!(q_to_dec(Q::new(1, 8)).to_py_string(), "0.125");
    }
}

/// A link scan of one cube (Engine::link_scan): per combination, its non-zero cells and their
/// weighted sum (at `scale`, over `den`).
pub struct LinkScan {
    pub scale: u32,
    pub den: i128,
    fixed: Vec<(usize, std::sync::Arc<crate::model::WTable>)>,
    pub cells: FxHashMap<u128, (u32, i128)>,
}

/// Link scans key their combinations by at most this many coordinates, 32 bits each.
pub const LINK_KEY_DIMS: usize = 4;

/// The coordinates at positions `at` (at most LINK_KEY_DIMS), in that order, as one number.
pub fn at_key(at: &[usize], c: &[u32]) -> u128 {
    at.iter().enumerate().fold(0u128, |g, (i, &p)| g | (c[p] as u128) << (32 * i))
}

/// at_key's coordinates back, in `at`'s order.
pub fn key_coords(g: u128, n: usize) -> Vec<u32> {
    (0..n).map(|i| (g >> (32 * i)) as u32).collect()
}

#[cfg(test)]
mod view_reuse_tests {
    //! A derived engine takes views over from the old one only where they sum the same cells the
    //! same way (stage plan 8a.5e). Today's structure tools are additive, so the server's parity
    //! tests never change how existing leaves roll up; these derive across such changes directly.
    use super::*;
    use serde_json::{json, Value};

    fn doc(account: &[&str]) -> Value {
        json!({"format": 1, "name": "t",
               "dimensions": [{"name": "Account", "hierarchies": {"P": account}},
                              {"name": "Region", "hierarchies": {"G": ["All", "  R1", "  R2"]}}],
               "cubes": [{"name": "C", "dimensions": ["Account", "Region"]}]})
    }

    fn model(d: &Value) -> Model {
        let m = crate::compile::parse_model_with(d, None).unwrap_or_else(|_| panic!("bad test model"));
        Model::from_text(&crate::compile::export_model(&m).to_string()).unwrap()
    }

    fn id(m: &Model, dim: usize, name: &str) -> u32 {
        m.dims[dim].names.iter().position(|n| n == name).unwrap() as u32
    }

    fn engine(m: Model) -> Engine<u64> {
        let cells = vec![(vec![id(&m, 0, "A"), id(&m, 1, "R1")], 10), (vec![id(&m, 0, "B"), id(&m, 1, "R2")], 5)];
        Engine::load_with(None, m, &[cells]).unwrap()
    }

    fn derive(old: &Engine<u64>, new: Model) -> Engine<u64> {
        let mv = crate::structure::Move::new(&old.model, &new);
        let remap = |c: usize, coord: &mut [u32]| mv.coord_into(c, coord);
        let keeps: Vec<Option<usize>> = (0..old.model.cubes.len()).map(|c| mv.keeps_ids(c)).collect();
        old.derive(None, new, &remap, &[vec![]], &[vec![]], &keeps, false, None).unwrap().ok().unwrap()
    }

    fn reused(e: &Engine<u64>) -> usize {
        e.build_log.iter().find_map(|(s, _)| s.strip_prefix("views reused: ").map(|n| n.parse().unwrap())).unwrap_or(0)
    }

    #[test]
    fn an_unchanged_model_reuses_every_view() {
        let d = doc(&["Total", "  A", "  B"]);
        let old = engine(model(&d));
        let new = derive(&old, model(&d));
        new.check_views().unwrap();
        assert_eq!(reused(&new), old.cubes[0].views.len());
        assert!(reused(&new) > 0);
    }

    #[test]
    fn a_new_element_keeps_the_views() {
        let old = engine(model(&doc(&["Total", "  A", "  B"])));
        let new = derive(&old, model(&doc(&["Total", "  A", "  B", "  C"])));
        new.check_views().unwrap();
        assert!(reused(&new) > 0);
    }

    #[test]
    fn a_changed_weight_fills_the_views_again() {
        let old = engine(model(&doc(&["Total", "  A", "  B"])));
        let new = derive(&old, model(&doc(&["Total", "  A", "  -B"])));
        new.check_views().unwrap(); // the old views summed B at +1
    }

    #[test]
    fn renumbered_elements_fill_the_views_again() {
        let old = engine(model(&doc(&["Total", "  A", "  B"])));
        let m = model(&doc(&["Total", "  B", "  A"]));
        assert_ne!(id(&m, 0, "A"), id(&old.model, 0, "A"));
        let new = derive(&old, m);
        new.check_views().unwrap();
        assert_eq!(reused(&new), 0);
    }

    #[test]
    fn a_view_with_another_filter_is_not_the_same() {
        let m = model(&doc(&["Total", "  A", "  B"]));
        let levels = vec![Level::Leaf, Level::Leaf];
        let all = View::<u64>::new(&m, 0, "v".into(), false, levels.clone(), vec![None, None]);
        let only_a = View::<u64>::new(&m, 0, "v".into(), false, levels.clone(), vec![Some(vec![false, true, false]), None]);
        let only_b = View::<u64>::new(&m, 0, "v".into(), false, levels.clone(), vec![Some(vec![false, false, true]), None]);
        let only_a_wider = View::<u64>::new(&m, 0, "v".into(), false, levels, vec![Some(vec![false, true, false, true]), None]);
        assert!(only_a.same_as(&only_a) && all.same_as(&all));
        assert!(!only_a.same_as(&only_b) && !only_a.same_as(&all) && !all.same_as(&only_a));
        assert!(only_a_wider.same_as(&only_a)); // an element added since holds no cells
        assert!(!only_a.same_as(&only_a_wider));
    }
}

#[cfg(test)]
mod shared_history_tests {
    //! Sandboxes reading through the shared history (docs/swarm-design.md, steps 2 and 3) see
    //! exactly what sandboxes keeping their own copy of each change see (NIISA_OLD_PINS=1): pairs
    //! of the two, opened together and written alike, are compared cell by cell and total by
    //! total after every step of a random run of base writes, sandbox writes, opens, drops, read
    //! pins, adaptations and a widening. Read pins are compared with the base as it was.
    use super::*;
    use serde_json::json;

    /// Plain, or with the totals that are not plain sums: a fractional weight, mixed scales
    /// (E is fixed(4) under a fixed(2) cube) and a float measure.
    fn model(mixed: bool) -> Model {
        let account = if mixed {
            json!({"name": "Account", "hierarchies": {"P": ["Total", "  A", "  *1/3 B", "  -C", "  D", "  E", "  ~F"]},
                   "elements": {"E": {"type": "fixed(4)"}, "F": {"type": "float"}}})
        } else {
            json!({"name": "Account", "hierarchies": {"P": ["Total", "  A", "  B", "  -C", "  D"]}})
        };
        let mut cube = json!({"name": "Sales", "dimensions": ["Account", "Region", "Month"],
                              "rules": ["rule d for leaves: [Account:D] = [Account:A] * 2 + [Account:B, Region:R1]"]});
        if mixed {
            cube["type_dimensions"] = json!(["Account"]);
            cube["rules"].as_array_mut().unwrap().push(json!("rule f for leaves: [Account:F] = [Account:A] / 3 + [Account:E]"));
        }
        let d = json!({"format": 1, "name": "t",
            "dimensions": [account,
                           {"name": "Region", "hierarchies": {"G": ["All", "  R1", "  R2", "  R3"]}},
                           {"name": "Month", "hierarchies": {"Y": ["Year", "  M1", "  M2", "  M3"]}}],
            "cubes": [cube]});
        let m = crate::compile::parse_model_with(&d, None).unwrap_or_else(|e| panic!("bad test model: {}", e.problem));
        Model::from_text(&crate::compile::export_model(&m).to_string()).unwrap()
    }

    struct Run {
        seed: u64,
        /// (shared-history sandbox, own-copy sandbox)
        pairs: Vec<(u32, u32)>,
        /// Read pins and every cell's value at them.
        pins: Vec<(u64, Vec<Option<Q>>)>,
        coords: Vec<Vec<u32>>,
        leaves: Vec<Vec<u32>>,
        checked: usize,
    }

    impl Run {
        fn next(&mut self) -> usize {
            self.seed = self.seed.wrapping_mul(6364136223846793005).wrapping_add(1442695040888963407);
            (self.seed >> 33) as usize
        }

        fn writes(&mut self) -> Vec<(usize, Vec<u32>, String)> {
            let n = 1 + self.next() % 3;
            (0..n).map(|_| {
                let i = self.next() % self.leaves.len();
                let c = self.leaves[i].clone();
                let v = ["0", "1.25", "-3", "7.5", "100", "0.01"][self.next() % 6];
                (0, c, v.to_string())
            }).collect()
        }

        fn steps<K: Key>(&mut self, e: &mut Engine<K>, n: usize) {
            for step in 0..n {
                match self.next() % 10 {
                    0..=2 => {
                        let w = self.writes();
                        e.write_batch(&w).unwrap();
                    }
                    3..=4 if !self.pairs.is_empty() => {
                        let i = self.next() % self.pairs.len();
                        let (a, b) = self.pairs[i];
                        let w = self.writes();
                        e.write_batch_in(a, &w).unwrap();
                        e.write_batch_in(b, &w).unwrap();
                    }
                    5 if self.pairs.len() < 6 => {
                        e.old_pins = false;
                        let a = e.create_overlay();
                        e.old_pins = true;
                        let b = e.create_overlay();
                        e.old_pins = false;
                        self.pairs.push((a, b));
                    }
                    6 if !self.pairs.is_empty() => {
                        let i = self.next() % self.pairs.len();
                        let (a, b) = self.pairs.swap_remove(i);
                        assert!(e.drop_overlay(a) && e.drop_overlay(b));
                    }
                    7 if self.pins.len() < 3 => {
                        let v = e.pin_version();
                        let seen = self.coords.iter().map(|c| e.read_q(None, 0, c)).collect();
                        self.pins.push((v, seen));
                    }
                    8 if !self.pins.is_empty() => {
                        let i = self.next() % self.pins.len();
                        let (v, _) = self.pins.swap_remove(i);
                        assert!(e.unpin_version(v));
                    }
                    9 if step % 7 == 0 => {
                        // Read totals so views pay, then adapt: views come and go under open steps.
                        for c in &self.coords {
                            for _ in 0..4 {
                                e.read(0, c);
                            }
                        }
                        let policy = AdaptPolicy { min_reads: 1.0, write_weight: 0.0, min_windows: 0, ..AdaptPolicy::default() };
                        e.adapt_plan(&policy);
                        while e.adapt_step(usize::MAX).pending > 0 {}
                    }
                    _ => {}
                }
                self.check(e);
            }
        }

        fn check<K: Key>(&mut self, e: &Engine<K>) {
            e.check_views().unwrap_or_else(|why| panic!("after {} checks: {why}", self.checked));
            for &(a, b) in &self.pairs {
                for c in &self.coords {
                    assert_eq!(e.read_in(a, 0, c).unwrap(), e.read_in(b, 0, c).unwrap(), "sandbox {a} against {b} at {c:?}, check {}", self.checked);
                }
                let mut la = e.leaf_cells_in(Some(a), 0).unwrap();
                let mut lb = e.leaf_cells_in(Some(b), 0).unwrap();
                la.sort_unstable();
                lb.sort_unstable();
                assert_eq!(la, lb, "leaf cells of {a} and {b}");
                assert_eq!(e.empty_cells_in(a, 0, false), e.empty_cells_in(b, 0, false));
                let keep: Vec<Vec<bool>> = (0..3).map(|p| vec![true; e.model.dim(0, p).n()]).collect();
                assert_eq!(e.cells_where(Some(a), 0, &keep).unwrap(), e.cells_where(Some(b), 0, &keep).unwrap());
                let axes = vec![(1usize, (0..e.model.dim(0, 1).n() as u32).collect::<Vec<u32>>())];
                let total = self.coords.last().unwrap();
                assert_eq!(e.grid_sums(Some(a), 0, total, &axes).unwrap(), e.grid_sums(Some(b), 0, total, &axes).unwrap());
            }
            for (v, seen) in &self.pins {
                for (c, want) in self.coords.iter().zip(seen) {
                    assert_eq!(&e.read_at(*v, 0, c).unwrap(), want, "version {v} at {c:?}");
                }
            }
            self.checked += 1;
        }
    }

    #[test]
    fn shared_history_sandboxes_see_what_own_copies_see() {
        for (seed, mixed) in [(1u64, false), (2, false), (3, true), (42, true), (2026, false), (7, true)] {
            let m = model(mixed);
            let dims: Vec<usize> = (0..3).map(|p| m.dim(0, p).n()).collect();
            let mut coords = Vec::new();
            for a in 0..dims[0] as u32 {
                for r in 0..dims[1] as u32 {
                    for t in 0..dims[2] as u32 {
                        coords.push(vec![a, r, t]);
                    }
                }
            }
            let name = |p: usize, s: &str| m.dim(0, p).names.iter().position(|n| n == s).unwrap() as u32;
            let mut leaves = Vec::new();
            for a in if mixed { &["A", "B", "C", "E"][..] } else { &["A", "B", "C"][..] } {
                for r in ["R1", "R2", "R3"] {
                    for t in ["M1", "M2", "M3"] {
                        leaves.push(vec![name(0, a), name(1, r), name(2, t)]);
                    }
                }
            }
            // The grand total last (grid_sums reads from it).
            let top = vec![name(0, "Total"), name(1, "All"), name(2, "Year")];
            coords.retain(|c| *c != top);
            coords.push(top);
            let mut e: Engine<u64> = Engine::load_with(None, m, &[vec![]]).unwrap();
            e.old_pins = false;
            let mut run = Run { seed, pairs: Vec::new(), pins: Vec::new(), coords, leaves, checked: 0 };
            run.steps(&mut e, 300);
            let mut wide: Engine<u128> = e.widen().unwrap();
            run.check(&wide);
            run.steps(&mut wide, 200);
            assert!(run.checked > 400);
        }
    }

    /// Folding a sandbox (its engine's one overlay) makes the base what the sandbox saw, also
    /// when the base moved under it and read pins hold history: an engine whose sandboxes read
    /// through the shared history ends with the same cells, totals and pinned versions as one
    /// whose sandboxes keep their own copies.
    #[test]
    fn folding_a_sandbox_matches_an_own_copy_fold() {
        for (seed, mixed) in [(5u64, false), (11, true), (99, true), (123, false)] {
            let m = model(mixed);
            let name = |p: usize, s: &str| m.dim(0, p).names.iter().position(|n| n == s).unwrap() as u32;
            let mut leaves = Vec::new();
            for a in if mixed { &["A", "B", "C", "E"][..] } else { &["A", "B", "C"][..] } {
                for r in ["R1", "R2", "R3"] {
                    for t in ["M1", "M2", "M3"] {
                        leaves.push(vec![name(0, a), name(1, r), name(2, t)]);
                    }
                }
            }
            let dims: Vec<usize> = (0..3).map(|p| m.dim(0, p).n()).collect();
            let mut coords = Vec::new();
            for a in 0..dims[0] as u32 {
                for r in 0..dims[1] as u32 {
                    for t in 0..dims[2] as u32 {
                        coords.push(vec![a, r, t]);
                    }
                }
            }
            let mut shared: Engine<u64> = Engine::load_with(None, model(mixed), &[vec![]]).unwrap();
            let mut own: Engine<u64> = Engine::load_with(None, m, &[vec![]]).unwrap();
            shared.old_pins = false;
            own.old_pins = true;
            let mut run = Run { seed, pairs: Vec::new(), pins: Vec::new(), coords: coords.clone(), leaves, checked: 0 };
            let mut pins: Vec<(u64, u64)> = Vec::new();
            for round in 0..60 {
                let a = shared.create_overlay();
                let b = own.create_overlay();
                for _ in 0..(1 + run.next() % 8) {
                    let w = run.writes();
                    match run.next() % 4 {
                        0 => {
                            shared.write_batch(&w).unwrap();
                            own.write_batch(&w).unwrap();
                        }
                        1 if pins.len() < 3 => pins.push((shared.pin_version(), own.pin_version())),
                        2 if !pins.is_empty() => {
                            let i = run.next() % pins.len();
                            let (x, y) = pins.swap_remove(i);
                            assert!(shared.unpin_version(x) && own.unpin_version(y));
                        }
                        _ => {
                            shared.write_batch_in(a, &w).unwrap();
                            own.write_batch_in(b, &w).unwrap();
                        }
                    }
                }
                let before: Vec<Option<Q>> = coords.iter().map(|c| own.read_in(b, 0, c).unwrap()).collect();
                assert!(shared.fold_overlay(a) && own.fold_overlay(b), "round {round}");
                shared.check_views().unwrap_or_else(|why| panic!("seed {seed} round {round}: {why}"));
                for (c, want) in coords.iter().zip(&before) {
                    assert_eq!(&shared.read_q(None, 0, c), want, "seed {seed} round {round} at {c:?}");
                    assert_eq!(shared.read_q(None, 0, c), own.read_q(None, 0, c));
                }
                let mut la = shared.leaf_cells_in(None, 0).unwrap();
                let mut lb = own.leaf_cells_in(None, 0).unwrap();
                la.sort_unstable();
                lb.sort_unstable();
                assert_eq!(la, lb, "seed {seed} round {round}");
                for &(x, y) in &pins {
                    for c in &coords {
                        assert_eq!(shared.read_at(x, 0, c).unwrap(), own.read_at(y, 0, c).unwrap(), "pin {x} at {c:?}");
                    }
                }
            }
        }
    }
}

#[cfg(test)]
mod batched_write_tests {
    //! Input writes go in as one sorted batch per cube (apply_base). They must leave every leaf,
    //! rule cell, view and version exactly as writing the cells one at a time did (the path they
    //! replaced, kept here as the reference): accuracy first (roadmap, Nov 28).
    use super::*;
    use serde_json::json;

    fn model() -> Model {
        let items: Vec<String> = std::iter::once("All".to_string())
            .chain((0..6).flat_map(|g| std::iter::once(format!("  G{g}")).chain((0..8).map(move |i| format!("    I{g}{i}")))))
            .collect();
        let d = json!({"format": 1, "name": "t",
            "dimensions": [{"name": "Item", "hierarchies": {"P": items}},
                           {"name": "Month", "hierarchies": {"Y": ["Year", "  Q1", "    M1", "    M2", "    M3", "  Q2", "    M4", "    M5", "    M6"]}},
                           {"name": "Measure", "hierarchies": {"M": ["Measures", "  A", "  B"]}}],
            "cubes": [{"name": "C", "dimensions": ["Item", "Month", "Measure"],
                       "rules": ["rule Double for leaves: [Measure:B] = [Measure:A] * 2"]},
                      {"name": "D", "dimensions": ["Item", "Month"]}]});
        let m = crate::compile::parse_model_with(&d, None).unwrap_or_else(|_| panic!("bad test model"));
        Model::from_text(&crate::compile::export_model(&m).to_string()).unwrap()
    }

    fn leaves(m: &Model, dim: usize) -> Vec<u32> {
        (0..m.dims[dim].names.len() as u32).filter(|&e| m.dims[dim].children[e as usize].is_empty()).collect()
    }

    /// The one-at-a-time path write_parsed had before apply_base.
    fn reference(e: &mut Engine<u64>, parsed: Vec<(usize, Vec<u32>, i64)>) {
        let mut changed = Vec::new();
        for (ci, coord, v) in parsed {
            let k = <u64 as Key>::pack(&e.cubes[ci].packer, &coord);
            if e.apply_leaf(ci, k, &coord, if v == 0 { None } else { Some(v) }) != 0 {
                changed.push((ci, k));
            }
        }
        e.propagate(None, changed, &mut PropStats::default()).unwrap();
    }

    fn state(e: &Engine<u64>, items: &[u32], months: &[u32]) -> Vec<Option<i64>> {
        let mut out = Vec::new();
        for &i in items {
            for &mo in months {
                for me in 1..3u32 {
                    out.push(e.cubes[0].leaf.get(&<u64 as Key>::pack(&e.cubes[0].packer, &[i, mo, me])));
                }
                out.push(e.cubes[1].leaf.get(&<u64 as Key>::pack(&e.cubes[1].packer, &[i, mo])));
            }
        }
        out
    }

    #[test]
    fn a_batch_writes_what_one_at_a_time_wrote() {
        let m = model();
        let (items, months) = (leaves(&m, 0), leaves(&m, 1));
        let mut fast = Engine::<u64>::load_with(None, model(), &[vec![], vec![]]).unwrap();
        let mut slow = Engine::<u64>::load_with(None, m, &[vec![], vec![]]).unwrap();
        let (pf, ps) = (fast.pin_version(), slow.pin_version());
        let mut seed = 0x9e3779b97f4a7c15u64;
        let mut next = |n: u64| {
            seed ^= seed << 13;
            seed ^= seed >> 7;
            seed ^= seed << 17;
            seed % n
        };
        // Small batches (one at a time in the store) and large ones (sorted, chunks in parallel),
        // with repeated cells (the last write wins), zeros (clears) and both cubes.
        for size in [1usize, 7, 300, 1500, 2500, 4000] {
            let mut parsed = Vec::new();
            for _ in 0..size {
                let (i, mo) = (items[next(items.len() as u64) as usize], months[next(months.len() as u64) as usize]);
                let v = match next(5) { 0 => 0, 1 => -(next(1000) as i64), _ => next(1_000_000) as i64 };
                if next(3) == 0 {
                    parsed.push((1, vec![i, mo], v));
                } else {
                    parsed.push((0, vec![i, mo, 1], v));
                }
            }
            fast.write_parsed(parsed.clone()).unwrap();
            reference(&mut slow, parsed);
            assert_eq!(state(&fast, &items, &months), state(&slow, &items, &months), "after a batch of {size}");
            fast.check_views().unwrap();
            slow.check_views().unwrap();
            // What a reader pinned before the writes sees: each cell's value at the pin. (A cell
            // written and cleared again inside one batch: one at a time recorded it, unchanged; a
            // batch, which keeps only the last write, does not. Either way it reads the same.)
            let at_pin = |e: &Engine<u64>, p: u64| {
                let mut d: Vec<Vec<(u64, Option<i64>)>> = e.versions.since(p).unwrap().0.into_iter().enumerate()
                    .map(|(ci, c)| c.into_iter().filter(|(k, old)| *old != e.cubes[ci].leaf.get(k)).collect()).collect();
                d.iter_mut().for_each(|c| c.sort());
                d
            };
            assert_eq!(at_pin(&fast, pf), at_pin(&slow, ps), "values at the pinned version after a batch of {size}");
        }
    }
}
