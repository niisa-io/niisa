// SPDX-License-Identifier: AGPL-3.0-only
//! The agent API over the Rust engine: the same operations, arguments, responses and errors as
//! the Python reference (`niisa_ref/api.py`), which tests compare it against call for call.
//!
//! Cells are {dimension: element}; a dimension left out means its default element. Fixed-point
//! values are exact decimal strings, float values are numbers, empty is null. Every response
//! states its context, and every error carries the problem, valid options and a suggestion.

use crate::engine::Engine;
use crate::key::Key;
use crate::meta::{closest, normalise, DimMeta, Meta};
use crate::num::Q;
use serde_json::{json, Map, Value};
use std::cmp::Ordering;
use std::collections::{HashMap, HashSet};

pub const SPREAD_METHODS: [&str; 4] = ["proportional", "equal", "repeat", "last_pattern"];
const OUTLINE_LIMIT: usize = 60;
/// describe_model with dimension shows whole hierarchies up to this many elements.
const DIMENSION_OUTLINE_LIMIT: usize = 500;
/// search_elements lists at most this many parents of an element.
const PARENTS_SHOWN: usize = 10;
pub const MAX_ROWS: i64 = 200;
const MAX_COLUMNS: usize = 20;

// ----- errors ----------------------------------------------------------------------------------

#[derive(Debug)]
pub struct ApiError {
    pub kind: &'static str,
    pub problem: String,
    pub options: Vec<String>,
    pub suggestion: Option<String>,
}

impl ApiError {
    pub fn to_json(&self) -> Value {
        json!({"error": self.kind, "problem": self.problem, "valid_options": self.options, "suggestion": self.suggestion})
    }
}

pub type Res<T> = Result<T, ApiError>;

pub fn api_err(problem: impl Into<String>, options: Vec<String>, suggestion: impl Into<String>) -> ApiError {
    ApiError { kind: "ApiError", problem: problem.into(), options, suggestion: Some(suggestion.into()) }
}

pub(crate) fn model_err(problem: impl Into<String>, options: Vec<String>, suggestion: impl Into<String>) -> ApiError {
    ApiError { kind: "ModelError", problem: problem.into(), options, suggestion: Some(suggestion.into()) }
}

// ----- values ----------------------------------------------------------------------------------

/// A cell value as the API shows it: exact fixed-point (scaled integer, scale), float, or
/// text (an id in the string pool, `crate::text`).
#[derive(Clone, Copy, Debug, PartialEq)]
pub enum V {
    Fixed(i128, u32),
    Float(f64),
    Text(u32),
}

impl V {
    pub fn to_json(self) -> Value {
        match self {
            V::Fixed(n, s) => Value::String(dec_str(n, s)),
            V::Float(f) => json!(f),
            V::Text(id) => Value::String(crate::text::get(id).to_string()),
        }
    }

    fn abs_cmp(self, o: V) -> Ordering {
        match (self, o) {
            (V::Fixed(a, s), V::Fixed(b, t)) => {
                let m = s.max(t);
                (a.abs() * 10i128.pow(m - s)).cmp(&(b.abs() * 10i128.pow(m - t)))
            }
            _ => self.abs_f64().partial_cmp(&o.abs_f64()).unwrap_or(Ordering::Equal),
        }
    }

    /// Magnitude for sorting; text counts as 0 (api.py _size).
    fn abs_f64(self) -> f64 {
        match self {
            V::Fixed(n, s) => (n as f64 / 10f64.powi(s as i32)).abs(),
            V::Float(f) => f.abs(),
            V::Text(_) => 0.0,
        }
    }
}

pub fn out(v: Option<V>) -> Value {
    v.map_or(Value::Null, V::to_json)
}

/// Python's str(Decimal) for an integer coefficient at a scale: plain notation unless the
/// adjusted exponent is below -6, then scientific (1.234E-7).
pub fn dec_str(n: i128, scale: u32) -> String {
    let digits = n.unsigned_abs().to_string();
    let sign = if n < 0 { "-" } else { "" };
    let exp = -(scale as i64);
    let adjusted = exp + digits.len() as i64 - 1;
    if exp <= 0 && adjusted >= -6 {
        if scale == 0 {
            return format!("{sign}{digits}");
        }
        let s = scale as usize;
        if digits.len() > s {
            let (a, b) = digits.split_at(digits.len() - s);
            format!("{sign}{a}.{b}")
        } else {
            format!("{sign}0.{}{}", "0".repeat(s - digits.len()), digits)
        }
    } else {
        let (head, tail) = digits.split_at(1);
        let mantissa = if tail.is_empty() { head.to_string() } else { format!("{head}.{tail}") };
        format!("{sign}{mantissa}E{}{}", if adjusted >= 0 { "+" } else { "" }, adjusted)
    }
}

/// (a or 0) - (b or 0), as Python's Decimal subtraction gives it.
pub(crate) fn difference(a: Option<V>, b: Option<V>) -> Option<V> {
    let fixed = |v: Option<V>| match v {
        None => Some((0i128, 0u32)),
        Some(V::Fixed(n, s)) => Some((n, s)),
        Some(V::Float(_)) | Some(V::Text(_)) => None,
    };
    let ((x, s), (y, t)) = (fixed(a)?, fixed(b)?);
    let m = s.max(t);
    Some(V::Fixed(x * 10i128.pow(m - s) - y * 10i128.pow(m - t), m))
}

// ----- argument helpers ------------------------------------------------------------------------

pub(crate) fn as_str(v: &Value) -> String {
    match v {
        Value::String(s) => s.clone(),
        Value::Null => "None".into(),
        Value::Bool(b) => if *b { "True" } else { "False" }.into(),
        other => other.to_string(),
    }
}

/// Python truthiness of a JSON value.
pub(crate) fn truthy(v: Option<&Value>) -> bool {
    match v {
        None | Some(Value::Null) => false,
        Some(Value::Bool(b)) => *b,
        Some(Value::Number(n)) => n.as_f64().map_or(false, |f| f != 0.0),
        Some(Value::String(s)) => !s.is_empty(),
        Some(Value::Array(a)) => !a.is_empty(),
        Some(Value::Object(o)) => !o.is_empty(),
    }
}

/// int(x) as Python takes it from JSON: numbers (truncated) and integer strings.
pub fn as_int(v: &Value, name: &str) -> Res<i64> {
    match v {
        Value::Number(n) => n.as_i64().or_else(|| n.as_f64().map(|f| f.trunc() as i64)).ok_or_else(|| bad_int(name, v)),
        Value::String(s) => s.trim().parse::<i64>().map_err(|_| bad_int(name, v)),
        Value::Bool(b) => Ok(*b as i64),
        _ => Err(bad_int(name, v)),
    }
}

fn bad_int(name: &str, v: &Value) -> ApiError {
    api_err(format!("{name} must be a whole number, not {v}."), vec![], format!("Give {name} as a number, such as 20."))
}

// ----- the API ---------------------------------------------------------------------------------

pub type Coord = Vec<u32>;
/// (cube, coordinate)
pub type CellKey = (usize, Coord);

/// A map that keeps keys in first-insertion order, as a Python dict does. The entries sit in
/// insertion order with their values, the index (FxHash) points into them: walking the map in
/// order is a walk over a list, not a lookup per key (fix 3, Nov 28: SipHash lookups per cell
/// were high in the load and commit profiles).
#[derive(Clone)]
pub struct Ordered<V> {
    entries: Vec<(CellKey, V)>,
    index: rustc_hash::FxHashMap<CellKey, usize>,
    /// Durable sandboxes (docs/durable-sandboxes.md): when tracked, the entries changed since the
    /// sandbox's file was last written (indexes, possibly repeated). None: not tracked, as for
    /// history and for a sandbox's writes made anew, whose file then gets them all.
    touched: Option<Vec<usize>>,
}

impl<V> Default for Ordered<V> {
    fn default() -> Self {
        Ordered { entries: Vec::new(), index: Default::default(), touched: None }
    }
}

impl<V> Ordered<V> {
    pub fn with_capacity(n: usize) -> Self {
        Ordered { entries: Vec::with_capacity(n), index: rustc_hash::FxHashMap::with_capacity_and_hasher(n, Default::default()), touched: None }
    }
    pub fn insert(&mut self, k: CellKey, v: V) {
        let i = match self.index.get(&k) {
            Some(&i) => {
                self.entries[i].1 = v;
                i
            }
            None => {
                self.index.insert(k.clone(), self.entries.len());
                self.entries.push((k, v));
                self.entries.len() - 1
            }
        };
        if let Some(t) = self.touched.as_mut() {
            t.push(i);
        }
    }
    pub fn get(&self, k: &CellKey) -> Option<&V> {
        self.index.get(k).map(|&i| &self.entries[i].1)
    }
    pub fn keys(&self) -> impl Iterator<Item = &CellKey> {
        self.entries.iter().map(|(k, _)| k)
    }
    pub fn get_mut(&mut self, k: &CellKey) -> Option<&mut V> {
        match self.index.get(k) {
            Some(&i) => {
                if let Some(t) = self.touched.as_mut() {
                    t.push(i);
                }
                Some(&mut self.entries[i].1)
            }
            None => None,
        }
    }
    /// Durable sandboxes: the entries changed since the last call, or None when they were not
    /// tracked (all of them are new to the file); tracked from now on either way.
    pub fn take_touched(&mut self) -> Option<Vec<usize>> {
        self.touched.replace(Vec::new())
    }
    /// The entry at an index `take_touched` gave.
    pub fn at(&self, i: usize) -> (&CellKey, &V) {
        let (k, v) = &self.entries[i];
        (k, v)
    }
    pub fn len(&self) -> usize {
        self.entries.len()
    }
    pub fn is_empty(&self) -> bool {
        self.entries.is_empty()
    }
    /// Its entries and index, without what the values hold elsewhere (estimated, resources.rs).
    /// Each key's coordinate is held twice (in the entries and in the index); their length is
    /// taken from a sample, so a long history costs no more to count than a short one.
    pub fn bytes(&self) -> usize {
        let sample = self.sample(256);
        let coord = if sample.is_empty() { 0 } else { sample.iter().map(|(k, _)| k.1.capacity() * 4).sum::<usize>() * self.len() / sample.len() };
        self.entries.capacity() * std::mem::size_of::<(CellKey, V)>() + crate::resources::std_map_bytes::<CellKey, usize>(self.index.capacity()) + coord * 2
    }
    /// At most n entries spread evenly over the order (resources.rs estimates from them).
    pub fn sample(&self, n: usize) -> Vec<(&CellKey, &V)> {
        let step = self.entries.len().div_ceil(n.max(1)).max(1);
        self.entries.iter().step_by(step).map(|(k, v)| (k, v)).collect()
    }
    pub fn iter(&self) -> impl Iterator<Item = (&CellKey, &V)> {
        self.entries.iter().map(|(k, v)| (k, v))
    }
    /// Its entries in order, the index freed first (item 5, Dec 13: a load's planned cells move
    /// into its entries rather than being copied beside them).
    pub fn into_entries(self) -> Vec<(CellKey, V)> {
        drop(self.index);
        self.entries
    }
    pub fn retain(&mut self, mut keep: impl FnMut(&CellKey, &V) -> bool) {
        self.entries.retain(|(k, v)| keep(k, v));
        self.touched = None; // entries moved: a sandbox's file takes them all again
        self.index.clear();
        for (i, (k, _)) in self.entries.iter().enumerate() {
            self.index.insert(k.clone(), i);
        }
    }
}

/// 8b: the op_id of the clears a delete_element makes (api.py DELETED).
/// Dec 8: the op_id of the cells a remove with keep sum makes (api.py SUMMED)
pub const SUMMED: &str = "#summed";
pub const DELETED: &str = "#deleted";
/// 8b.2: the op_id of the values a type change rounds (api.py RETYPED).
pub const RETYPED: &str = "#retyped";
/// 8b.2: the op_id of the inputs a leaf becoming a total moves or clears (api.py GROWN).
pub const GROWN: &str = "#grown";
/// Dec 5 (G3): the op_id of a total's values kept as its inputs when it becomes a leaf (api.py KEPT).
pub const KEPT: &str = "#kept";

/// A value written to an input cell: an exact decimal, or text (a pool id).
#[derive(Clone, Debug)]
pub enum In {
    Num(crate::dec::Dec),
    Text(u32),
}

impl In {
    pub fn to_json(&self) -> Value {
        match self {
            In::Num(d) => json!(d.to_py_string()),
            In::Text(id) => Value::String(crate::text::get(*id).to_string()),
        }
    }
    pub fn num(&self) -> Option<&crate::dec::Dec> {
        match self {
            In::Num(d) => Some(d),
            In::Text(_) => None,
        }
    }
}

#[derive(Clone)]
pub struct Write {
    pub value: Option<In>,
    pub op_id: Value,
}

/// The exact shares a total was spread with, for spread='last_pattern'.
#[derive(Clone)]
pub struct Pattern {
    pub shares: Vec<(Coord, crate::dec::Dec)>,
    pub version: Option<u64>,
    pub method: Value,
    pub op_id: Value,
    pub shape_from: Option<Value>,
}

/// Dec 7 (restructure_cube remove; api.py set_aside): the inputs a commit dropped with a dimension
/// it took out of a cube, and their history, in the cube's shape before: its dimensions' names and
/// each dimension's element names then (coordinates map by name into whatever model brings the
/// dimension back). Dec 8: kept as records (write.rs AsideRecords), in files beside the model or
/// in memory, never as a map of cells (69M cells of the sales model did not fit).
#[derive(Clone)]
pub struct Aside {
    pub cube: String,
    pub dims: Vec<String>,
    pub tables: Vec<Vec<String>>,
    /// The dropped inputs: coordinate and value at the drop.
    pub at_drop: AsideData,
    /// Their history before it: coordinate, version and old value of each change.
    pub before: AsideData,
    pub cells: u64,
}

#[derive(Clone)]
pub enum AsideData {
    Mem(std::sync::Arc<Vec<u8>>),
    File(std::path::PathBuf),
}

#[derive(Clone)]
pub struct HistEntry {
    pub version: u64,
    pub sandbox: String,
    pub op_id: Value,
    pub old: Option<V>,
    pub new: Option<In>,
}

pub struct Sandbox {
    pub id: String,
    pub name: String,
    pub parent: String,
    pub base_version: u64,
    pub overlay: u32,
    /// What data calls change (docs/concurrency.md, Step E): behind the sandbox's own lock, so
    /// calls on different sandboxes run side by side under the model lock taken shared. Code
    /// holding the model exclusively reaches it with `work_mut` (no lock); shared code with `work`.
    /// The lock is not reentrant: take it once per call, and before the sandbox's overlay lock.
    pub work: std::sync::Mutex<Work>,
    /// Calls on this sandbox with the model held only shared take turns here (Step E, decision
    /// E1: one at a time): a write plans from the sandbox as it is, and a read never sees a write
    /// half applied. Taken before `work`; code holding the model exclusively does not take it.
    pub call: std::sync::Mutex<()>,
    /// Structure (8a): the sandbox's subsets per dimension (the base's when it branched, plus
    /// its own changes), and its structure operations in order.
    pub subsets: Vec<Vec<crate::subsets::SubsetDef>>,
    pub structure: Vec<Value>,
    /// 8a.3: the Side (Api::sides) holding this sandbox's overlay: its own model and engine when
    /// its operations change the model, or the base's old one after the base's model changed.
    /// None: the base's engine.
    pub side: Option<u32>,
    /// When it was opened (Unix seconds) and by whom (sessions::caller: the connection and the
    /// name its program gave), for the Explorer's open sandboxes (Nov 30).
    pub opened: u64,
    pub by: Value,
}

/// A sandbox's data state (Sandbox::work).
#[derive(Default)]
pub struct Work {
    pub writes: Ordered<Write>,
    /// What a refresh found this sandbox's values replace (other commits' cells, definitions,
    /// cleared inputs), one line each: its commit then needs keep_mine: true (Dec 8).
    pub contested: Vec<String>,
    /// Labels (descriptions, units) commits since it branched changed in the base's meta, as
    /// they were before ({"target", "set"} each, in commit order): a sandbox with no Side sees
    /// them while entered, until a refresh moves it onto the base (Dec 8).
    pub labels_back: Vec<Value>,
    /// op_id (as JSON text) -> result, for safe retries.
    pub ops: HashMap<String, Value>,
    /// Number of writes when last validated clean.
    pub validated: Option<usize>,
    /// Spread patterns this sandbox can repeat: the base's, plus those of its own spreads.
    /// Shared with the base until the sandbox spreads (copy on write).
    pub patterns: std::sync::Arc<HashMap<CellKey, Pattern>>,
    /// Totals spread in this sandbox.
    pub spread_here: HashSet<CellKey>,
    /// Dec 8 (load back directly): a revert or restore past a remove: the number cells it set
    /// aside are in the sandbox's engine, not in `writes` (69M at full size), and how many; a
    /// rebuild from the base brings them back again (replay_ops_with), a commit writes their
    /// history as a load (commit_brought).
    pub brought: Option<(crate::structure::BringBack, usize)>,
    /// Dec 8 (restructure_cube remove keep sum): how many cells the removes with keep sum made in
    /// the sandbox's engine when it was last built (worked out again from the base each time; not
    /// in `writes`). A commit writes their history as a load (commit_summed).
    pub summed: usize,
}

impl Sandbox {
    /// The data state, locked (a poisoned lock is taken over: its holder's call already failed).
    pub fn work(&self) -> std::sync::MutexGuard<'_, Work> {
        self.work.lock().unwrap_or_else(|e| e.into_inner())
    }

    /// The data state, with the model held exclusively: no lock is taken.
    pub fn work_mut(&mut self) -> &mut Work {
        self.work.get_mut().unwrap_or_else(|e| e.into_inner())
    }
}

/// A model and engine other than the base's (stage plan 8a.3): a sandbox's own, built from its
/// inputs under the model its document compiles to, or the base's previous one, kept for the
/// sandboxes that branched from it.
pub struct Side<K> {
    pub engine: Engine<K>,
    pub meta: Meta,
    /// The model document it was compiled from.
    pub doc: Option<Value>,
    /// Dec 10: that document's export_cubes, as its compile gave it (engine_export).
    pub export: Option<std::sync::Arc<Value>>,
}

/// Dec 10: compiled forms of the base kept between structure changes (Api::compiled).
#[derive(Default)]
pub struct Compiled {
    /// (side, version) -> export_cubes
    pub exports: std::sync::Mutex<HashMap<(Option<u32>, u64), std::sync::Arc<Value>>>,
    /// Dec 11: the base's document parsed with its ledger, for an engine id (Api::base_parsed):
    /// kept across data commits, which change neither; cleared where the document changes.
    pub base: std::sync::Mutex<Option<(u64, std::sync::Arc<crate::compile::Model>)>>,
    /// Dec 11: the last structure compile: its operations, the base engine it was made on, and
    /// the document it parsed; a structure commit of exactly those operations keeps it as the
    /// new base's (Api::seed_base_parsed).
    pub last: std::sync::Mutex<Option<(Vec<Value>, u64, std::sync::Arc<crate::compile::Model>)>>,
    /// Dec 25: the base's ledger (every element name, in id order) for (engine id, version):
    /// 0.2 s to make at 1M elements, and every structure change used it.
    pub ledger: std::sync::Mutex<Option<((u64, u64), std::sync::Arc<Value>)>>,
    /// Dec 26 (option 1, the user Dec 25): (sandbox, dimension, element), normalised, while
    /// delete_element's replay runs after it cleared the element's cells through the write path:
    /// that delete then takes the derive as an empty delete would (Api::clear_then_delete).
    pub cleared_for_delete: std::sync::Mutex<Option<(String, String, String)>>,
    /// Dec 26: a compile made ahead (operations, engine id, version, its result), taken by the
    /// next compile of exactly those operations: delete_element checks the delete compiles
    /// before it clears any cell, and the delete then uses that compile.
    pub ahead: std::sync::Mutex<Option<(Vec<Value>, u64, u64, (crate::model::Model, crate::meta::Meta, Value, Value))>>,
}

pub struct Api<K> {
    pub engine: Engine<K>,
    pub meta: Meta,
    pub version: u64,
    /// Grows with the model held shared too (a plain `create_sandbox`, docs/create-sandbox-alongside.md).
    pub sandboxes: crate::append::AppendList<Sandbox>,
    /// Committed changes per input cell.
    pub history: Ordered<Vec<HistEntry>>,
    /// The histories of load_data commits, in version order, kept apart from `history` (loadhist.rs).
    pub loads: Vec<crate::loadhist::LoadHist>,
    /// Per total: the shares it was last spread with (committed). Sandboxes share it until
    /// either side changes (copy on write).
    pub patterns: std::sync::Arc<HashMap<CellKey, Pattern>>,
    /// The next sandbox number (taken with the model held shared too).
    pub next: std::sync::atomic::AtomicU32,
    /// load_dimension is writing: its steps hold more cells than write_cells takes.
    pub loading: bool,
    /// op_id -> result, for write_cells without a sandbox.
    pub direct_ops: HashMap<String, Value>,
    /// read_slice answers its uncovered totals with one leaf scan when at least this many would
    /// each scan (NIISA_GRID_MIN; tests set 1 to send every such slice down that path).
    pub grid_min: usize,
    /// The commit log of a durable server (None: changes live in memory only).
    pub persist: Option<crate::persist::Persist>,
    /// The record of a direct write's commit, logged once its result is known.
    pub pending: Option<Value>,
    /// Text cells, beside the engine's numeric cells.
    pub text: crate::text::TextStore,
    /// Committed structure operations, each with its version and what it replaced (for revert).
    pub structure_history: Vec<Value>,
    /// Dec 7: what removes dropped, by the commit's version (Aside), for a revert or restore.
    pub set_aside: std::collections::BTreeMap<u64, Vec<Aside>>,
    /// version -> when it was committed (ISO 8601 UTC), from the log and each commit since.
    pub commit_times: std::collections::BTreeMap<u64, String>,
    /// Dec 8, the history cutoff (persist::history_days): versions up to this one have no history
    /// kept (no undo, no restore to before it); their cell counts per cube stay for Activity.
    pub history_floor: u64,
    pub dropped: Vec<(u64, usize, bool, usize)>,
    /// The log has grown past its checkpoint size: a checkpoint runs after the call, with other
    /// calls let in (hub.rs checkpoints_in; Dec 4: 2.5 to 3.5 s at full size, readers waiting).
    pub checkpoint_wanted: bool,
    /// version -> who made the commit, through which call and sandbox (activity.rs).
    pub commit_about: std::collections::BTreeMap<u64, Value>,
    /// Versions whose commit changed no value (no cell, no spread, and no structure, or only
    /// structure that kept every value: a new dimension, a one-element add or its undo): a link
    /// whose source moved only by such versions holds the same values, so it is not filled again
    /// (Dec 6: each such commit re-read a 4.17M-row link at full size, 11 s, changing nothing).
    pub empty_versions: std::collections::BTreeSet<u64>,
    /// Dec 11: the last structure commit's engine change, for link caches read from the engine it
    /// replaced (links.rs link_read): (old engine id, new engine id, a version pinned on the new
    /// engine at the swap, per cube: whether its cells came over exactly, and if so the latest
    /// version the old engine kept a change of it under). The links fill right after the commit;
    /// the next commit lets the pin go.
    pub link_carry: Option<(u64, u64, u64, Vec<Option<Option<u64>>>)>,
    /// Sandboxes open when a link fill changed the base (links.rs): their base moved with no new
    /// version, so a refresh replays them even when their base version is current (Dec 8).
    pub filled_since: std::collections::HashSet<String>,
    /// Durable sandboxes (step 4): sandboxes this start brought back, by id: when, and the version
    /// it refreshed one from when the base's structure had changed since it opened (or null).
    pub restored: HashMap<String, Value>,
    /// Per version, cells changed per cube (numbers, text): built when Activity is first asked
    /// for, then kept up to date by each commit (activity.rs).
    pub activity_index: std::sync::Mutex<Option<crate::activity::Index>>,
    /// Security step 4b: rights rules worked out from the committed base, per (cube, rights rule
    /// of the cube), for the version and model they were worked out at (rights.rs rights_tables).
    pub rights_cache: std::sync::Mutex<Option<crate::rights::RightsCache>>,
    /// Security step 6: what each set of roles' grants give, per element (rights.rs viewer), kept
    /// while the engine, structure, document and sandbox they were worked out from are the same.
    pub grants_cache: std::sync::Mutex<crate::rights::GrantsCache>,
    /// Durable sandboxes: each open sandbox's file (sandbox_files.rs), by id.
    pub sandbox_files: std::sync::Mutex<HashMap<String, crate::sandbox_files::SbFile>>,
    /// Step 4d: per cube, how many times cells of the base changed (commits, direct writes,
    /// loads, link fills); a rights table is kept while the cubes it may depend on are unchanged.
    pub cube_changes: Vec<u64>,
    /// Per cube, its latest changes: (the change's count, the cells, None where too many), so a
    /// rights table works out only the combinations that read them (rights.rs rights_update).
    pub cube_log: Vec<std::collections::VecDeque<(u64, Option<Vec<Vec<u32>>>)>>,
    /// A load planned beside readers for the call now running (docs/concurrency.md, step B):
    /// its arguments and plan, taken by load_data and cleared after the call (Server::handle).
    pub prepared: std::sync::Mutex<Option<(Map<String, Value>, Res<crate::load_data::LoadStep>)>>,
    /// 5b.1 (docs/sandbox-rebuilds.md): a structure call's plan pass records the rebuild it needs
    /// here (`planning`), the build beside readers makes it, and the publish installs it.
    pub planning: bool,
    pub rebuild_slot: std::sync::Mutex<Option<crate::structure::RebuildSlot<K>>>,
    /// The model document (engine dir source.json), which structure changes are checked against,
    /// with every committed structure operation applied (8a.3).
    pub source: Option<Value>,
    /// For a call that may commit structure on a server holding other models: every model's
    /// (name, committed document, None for this one), in the server's order (check_peer_cycles).
    pub peers: Option<Vec<(String, Option<Value>)>>,
    /// Engines other than the base's, by id (8a.3), and the next id.
    pub sides: HashMap<u32, Side<K>>,
    pub next_side: u32,
    /// Dec 10: what a structure change compiles from the base, kept until the next commit (the
    /// version): the export_cubes of the base or of a side, by side id (engine_export): 1.6 s at
    /// full size, on every change.
    pub compiled: Compiled,
    /// The side whose meta is swapped in while a call reads a sandbox that has one (Api::enter).
    pub entered: Option<u32>,
    /// Descriptions a sandbox set without a rebuild, applied to the meta for the call it is
    /// entered for (fix 2): what each one replaced, to put back at `leave`.
    pub entered_labels: Vec<Value>,
    /// (dimension, normalised subset) pairs the base's rule targets name: changing one changes the model.
    pub rule_subsets: HashSet<(String, String)>,
    /// Set when a structure change failed only because a cube would need more key bits than this
    /// server's keys have: the server widens its keys and runs the call again (8a.5).
    pub wants_wider: std::sync::atomic::AtomicBool,
    /// load_data's files (8a.6): `import` beside the engine directory; NIISA_IMPORT_DIR overrides it.
    pub import_dir: Option<std::path::PathBuf>,
}

impl<K: Key> Api<K> {
    pub fn new(engine: Engine<K>, meta: Meta) -> Api<K> {
        let cubes = engine.model.cubes.len();
        Api {
            engine,
            meta,
            version: 0,
            sandboxes: crate::append::AppendList::new(),
            history: Ordered::default(),
            loads: Vec::new(),
            patterns: std::sync::Arc::new(HashMap::new()),
            next: 1.into(),
            checkpoint_wanted: false,
            commit_times: Default::default(),
            history_floor: 0,
            dropped: Vec::new(),
            commit_about: Default::default(),
            empty_versions: Default::default(),
            link_carry: None,
            filled_since: Default::default(),
            restored: Default::default(),
            activity_index: Default::default(),
            rights_cache: Default::default(),
            grants_cache: Default::default(),
            sandbox_files: Default::default(),
            cube_changes: Vec::new(),
            cube_log: Vec::new(),
            prepared: Default::default(),
            planning: false,
            rebuild_slot: Default::default(),
            loading: false,
            direct_ops: HashMap::new(),
            grid_min: std::env::var("NIISA_GRID_MIN").ok().and_then(|v| v.parse().ok()).unwrap_or(2),
            persist: None,
            pending: None,
            text: crate::text::TextStore::new(cubes),
            structure_history: Vec::new(),
            set_aside: Default::default(),
            source: None,
            peers: None,
            sides: HashMap::new(),
            next_side: 1,
            compiled: Compiled::default(),
            entered: None,
            entered_labels: Vec::new(),
            rule_subsets: HashSet::new(),
            wants_wider: std::sync::atomic::AtomicBool::new(false),
            import_dir: None,
        }
        .with_rule_subsets()
    }

    /// The same API with wider cell keys (8a.5): every engine (the base's and each sandbox's
    /// own) widened, everything else as it was.
    pub fn widen<K2: Key>(self) -> Result<Api<K2>, String> {
        let mut sides = HashMap::new();
        for (id, s) in self.sides {
            sides.insert(id, Side { engine: s.engine.widen::<K2>()?, meta: s.meta, doc: s.doc, export: s.export });
        }
        Ok(Api {
            engine: self.engine.widen::<K2>()?,
            meta: self.meta,
            version: self.version,
            sandboxes: self.sandboxes,
            history: self.history,
            loads: self.loads,
            patterns: self.patterns,
            next: self.next,
            checkpoint_wanted: self.checkpoint_wanted,
            commit_times: self.commit_times,
            history_floor: self.history_floor,
            dropped: self.dropped,
            commit_about: self.commit_about,
            empty_versions: self.empty_versions,
            link_carry: None, // the engine is widened: its key type changes
            filled_since: self.filled_since,
            restored: self.restored,
            activity_index: self.activity_index,
            rights_cache: Default::default(), // the engine is widened: worked out again
            grants_cache: Default::default(),
            sandbox_files: Default::default(),
            cube_changes: self.cube_changes,
            cube_log: self.cube_log,
            prepared: Default::default(), // a plan is for one call, which widening ends
            planning: false,
            rebuild_slot: Default::default(),
            loading: self.loading,
            direct_ops: self.direct_ops,
            grid_min: self.grid_min,
            persist: self.persist,
            pending: self.pending,
            text: self.text,
            structure_history: self.structure_history,
            set_aside: self.set_aside,
            source: self.source,
            peers: self.peers,
            sides,
            next_side: self.next_side,
            compiled: Compiled::default(),
            entered: self.entered,
            entered_labels: self.entered_labels,
            rule_subsets: self.rule_subsets,
            wants_wider: std::sync::atomic::AtomicBool::new(false),
            import_dir: self.import_dir,
        })
    }

    pub(crate) fn with_rule_subsets(mut self) -> Self {
        self.rule_subsets = self.meta.dimensions.iter()
            .flat_map(|d| d.subsets.iter().filter(|s| s.in_rules).map(move |s| (d.name.clone(), normalise(&s.name))))
            .collect();
        self
    }

    // ----- sides (8a.3) ------------------------------------------------------------------------
    /// The engine that holds an overlay (None: the base's).
    /// Of a cube's stored leaf cells, those that are inputs as they show (4b.2c): cells no rule
    /// calculates, and cells held under a rule where it stets, which are ordinary inputs there
    /// (api.py `_shown_inputs`). Inputs held where the rule calculates stay hidden. Copies,
    /// exports and drill-through read these.
    pub fn shown_inputs(&self, overlay: Option<u32>, c: usize, cells: Vec<(Vec<u32>, i64)>) -> Vec<(Vec<u32>, i64)> {
        let model = self.model();
        if model.cubes[c].rules.is_empty() {
            return cells;
        }
        if std::env::var("NIISA_TEST_STET_HIDDEN").is_ok() {
            // tests: the old check, which read a cell where its rule stets as a rule result
            return cells.into_iter().filter(|(k, _)| model.winning(c, k, true).is_none()).collect();
        }
        let eng = self.eng(overlay);
        let g = eng.overlay_of(overlay);
        cells
            .into_iter()
            .filter(|(k, v)| match model.winning(c, k, true) {
                None => true,
                Some(ri) => *v != 0 && eng.stets(g.as_deref(), c, ri, k, true),
            })
            .collect()
    }

    pub fn eng(&self, overlay: Option<u32>) -> &Engine<K> {
        match overlay.and_then(|o| self.sandboxes.iter().find(|s| s.overlay == o)).and_then(|s| s.side) {
            Some(side) => &self.sides[&side].engine,
            None => &self.engine,
        }
    }

    pub fn eng_mut(&mut self, overlay: Option<u32>) -> &mut Engine<K> {
        match overlay.and_then(|o| self.sandboxes.iter().find(|s| s.overlay == o)).and_then(|s| s.side) {
            Some(side) => &mut self.sides.get_mut(&side).unwrap().engine,
            None => &mut self.engine,
        }
    }

    /// The compiled model the current call reads: the entered sandbox's, else the base's.
    pub fn model(&self) -> &crate::model::Model {
        match self.entered {
            Some(side) => &self.sides[&side].engine.model,
            None => &self.engine.model,
        }
    }

    /// For a call that reads a sandbox with a side: swap that side's meta in (names, labels,
    /// rules as the sandbox sees them) until `leave`.
    pub fn enter(&mut self, sandbox: &str) {
        self.leave();
        let Some(sb) = self.sandboxes.iter().find(|s| s.id == sandbox) else { return };
        let own_side = sb.side.is_some_and(|id| self.sides[&id].doc.is_some());
        if let Some(side) = sb.side {
            std::mem::swap(&mut self.meta, &mut self.sides.get_mut(&side).unwrap().meta);
            self.entered = Some(side);
        }
        // Descriptions set without a rebuild (fix 2): a sandbox's own engine has them in its meta;
        // otherwise they are applied to the meta it sees for this call only (the call holds the
        // model alone: Server::can_share), and put back at leave.
        if !own_side {
            // First the base's labels as they were when it branched (labels_back, latest first),
            // then its own.
            let mut ops: Vec<Value> = if sb.side.is_none() { sb.work().labels_back.iter().rev().cloned().collect() } else { Vec::new() };
            ops.extend(sb.structure.iter().filter(|op| crate::structure::is_sandbox_label(op)).cloned());
            for op in ops {
                let back = crate::structure::apply_label_undo(&mut self.meta, &op);
                self.entered_labels.push(back);
            }
        }
    }

    pub fn leave(&mut self) {
        while let Some(back) = self.entered_labels.pop() {
            crate::structure::apply_label(&mut self.meta, &back);
        }
        if let Some(side) = self.entered.take() {
            std::mem::swap(&mut self.meta, &mut self.sides.get_mut(&side).unwrap().meta);
        }
    }

    /// Whether a sandbox has descriptions applied only while it is entered (fix 2): its reads
    /// then take the model alone.
    pub fn has_entered_labels(sb: &Sandbox) -> bool {
        sb.structure.iter().any(crate::structure::is_sandbox_label) || !sb.work().labels_back.is_empty()
    }

    pub fn base_meta(&self) -> &Meta {
        match self.entered {
            Some(side) => &self.sides[&side].meta,
            None => &self.meta,
        }
    }

    /// The meta a sandbox sees: its Side's, which is swapped into `meta` while a call is entered
    /// in it (`enter`), or the base's when it has no Side.
    pub(crate) fn sandbox_meta(&self, si: usize) -> &Meta {
        match self.sandboxes[si].side {
            Some(sd) if self.entered != Some(sd) => &self.sides[&sd].meta,
            _ => &self.meta,
        }
    }

    /// Drop the sides no open sandbox uses.
    pub(crate) fn drop_unused_sides(&mut self) {
        let used: HashSet<u32> = self.sandboxes.iter().filter_map(|s| s.side).collect();
        self.sides.retain(|id, _| used.contains(id));
    }

    /// Values of a grid of cells: `base` with position `row_pos` set to each row and, when
    /// `col_pos` is given, that position set to each column (row-major). Totals that no view
    /// answers are summed together in one leaf scan instead of one scan each.
    pub fn grid(&self, overlay: Option<u32>, c: usize, base: &[u32], row_pos: usize, rows: &[u32], col_pos: Option<usize>, cols: &[Option<u32>])
                -> Res<Vec<Option<V>>> {
        let mut coords = Vec::with_capacity(rows.len() * cols.len());
        for &r in rows {
            for col in cols {
                let mut coord = base.to_vec();
                coord[row_pos] = r;
                if let (Some(p), Some(x)) = (col_pos, col) {
                    coord[p] = *x;
                }
                coords.push(coord);
            }
        }
        let scans: Vec<bool> = coords.iter().map(|k| self.eng(overlay).scans(c, k)).collect();
        if scans.iter().filter(|&&x| x).count() < self.grid_min.max(1) {
            return Ok(coords.iter().map(|k| self.value(overlay, c, k)).collect());
        }
        let mut axes = vec![(row_pos, rows.to_vec())];
        if let Some(p) = col_pos {
            axes.push((p, cols.iter().map(|x| x.unwrap()).collect()));
        }
        let (sums, scale, dens) = self.eng(overlay).grid_sums(overlay, c, base, &axes).map_err(crate::write::internal)?;
        Ok(coords
            .iter()
            .zip(scans)
            .zip(sums.into_iter().zip(dens))
            .map(|((k, scan), (sum, den))| {
                if !scan {
                    return self.value(overlay, c, k);
                }
                let t = self.model().cell_type(c, k);
                self.eng(overlay).grid_value(c, k, sum, scale, den).map(|q| V::Fixed(q.round_scaled(t.scale), t.scale))
            })
            .collect())
    }

    /// Values of any list of cells (read_cells, the Explorer's read_grid). The totals among
    /// them that would each scan the leaf store are summed together in one scan, over the
    /// positions where they differ, as `grid` does; the rest are read one by one.
    pub fn values(&self, overlay: Option<u32>, c: usize, coords: &[Vec<u32>]) -> Vec<Option<V>> {
        use rayon::prelude::*;
        let eng = self.eng(overlay);
        // Each parallel pass takes the sandbox's overlay once, on this thread: a lock taken inside
        // a rayon job can deadlock, as a thread waiting in a nested parallel sum runs a sibling
        // job that wants the lock it holds (Dec 2).
        let par = |todo: Vec<&Vec<u32>>| -> Vec<Option<V>> {
            let g = eng.overlay_of(overlay);
            let ov = g.as_deref();
            todo.into_par_iter().map(|k| self.value_with(overlay, ov, c, k)).collect()
        };
        let all = || coords.iter().collect::<Vec<_>>();
        let scans: Vec<usize> = (0..coords.len()).filter(|&i| !self.model().cell_type(c, &coords[i]).text && eng.scans(c, &coords[i])).collect();
        if scans.len() < self.grid_min.max(2) {
            return par(all());
        }
        // The positions where the totals differ become the axes, each with its elements in
        // first-seen order; the grid is their cross product, so keep it near the cells asked.
        let base = coords[scans[0]].clone();
        let mut axes: Vec<(usize, Vec<u32>)> = Vec::new();
        for p in 0..base.len() {
            let mut seen: Vec<u32> = Vec::new();
            for &i in &scans {
                let e = coords[i][p];
                if !seen.contains(&e) {
                    seen.push(e);
                }
            }
            if seen.len() > 1 {
                axes.push((p, seen));
            }
        }
        let size: usize = axes.iter().map(|a| a.1.len()).product();
        if size > (scans.len() * 4).max(4096) {
            return par(all());
        }
        let Ok((sums, scale, dens)) = eng.grid_sums(overlay, c, &base, &axes) else {
            return par(all());
        };
        let mut out: Vec<Option<Option<V>>> = vec![None; coords.len()];
        for &i in &scans {
            let k = &coords[i];
            let mut idx = 0;
            for (p, elems) in &axes {
                idx = idx * elems.len() + elems.iter().position(|&e| e == k[*p]).unwrap();
            }
            let t = self.model().cell_type(c, k);
            let q = eng.grid_value(c, k, sums[idx], scale, dens[idx]);
            if overlay.is_none() {
                eng.cache_put(c, k, q);
            }
            out[i] = Some(q.map(|q| V::Fixed(q.round_scaled(t.scale), t.scale)));
        }
        // Cells the grid answered keep its value (Some(None): an empty total); the rest are read.
        let mut read = par(out.iter().zip(coords).filter(|(v, _)| v.is_none()).map(|(_, k)| k).collect()).into_iter();
        out.into_iter().map(|v| v.unwrap_or_else(|| read.next().expect("one read per cell the grid left"))).collect()
    }

    // ----- helpers -----------------------------------------------------------------------------
    pub(crate) fn dim(&self, cube: usize, pos: usize) -> &DimMeta {
        &self.meta.dimensions[self.meta.cubes[cube].dims[pos]]
    }

    pub(crate) fn default_element_of(dim: &DimMeta) -> Option<u32> {
        Self::default_element(dim)
    }

    fn default_element(dim: &DimMeta) -> Option<u32> {
        if dim.default.is_some() {
            return dim.default;
        }
        if let Some(h) = dim.hierarchies.first() {
            return Some(h.1);
        }
        let roots = dim.roots();
        if roots.len() == 1 {
            return Some(roots[0]);
        }
        let live = dim.live();
        if live.len() == 1 {
            Some(live[0])
        } else {
            None
        }
    }

    /// The default element's name, unless the caller cannot see it (security step 1c).
    pub(crate) fn default_name(dim: &DimMeta) -> Option<String> {
        Self::default_element(dim).filter(|&e| crate::rights::sees(dim, e)).map(|e| dim.elements[e as usize].name.clone())
    }

    pub fn cube(&self, name: &Value) -> Res<usize> {
        let key = normalise(&as_str(name));
        // input companions are internal (4b.2c); 8b: deleted; step 5a: a dimension of it hidden from the caller
        self.meta
            .cubes
            .iter()
            .position(|c| normalise(&c.name) == key && c.kind != "input" && !c.deleted)
            .filter(|&c| !crate::rights::hides_cube(&self.dim_names(c)))
            .ok_or_else(|| model_err(format!("There is no cube '{}'.", as_str(name)), self.seen_cube_names(), "Use one of the model's cubes."))
    }

    /// api.py _seen_cube_names: the cubes the call's caller can name (step 5a).
    pub(crate) fn seen_cube_names(&self) -> Vec<String> {
        (0..self.meta.cubes.len()).filter(|&c| { let x = &self.meta.cubes[c]; x.kind != "input" && !x.deleted })
            .filter(|&c| !crate::rights::hides_cube(&self.dim_names(c)) && crate::rights::reads_cube(&self.meta.cubes[c].name, &self.dim_names(c)))
            .map(|c| self.meta.cubes[c].name.clone()).collect()
    }

    pub(crate) fn cube_names(&self) -> Vec<String> {
        self.meta.cubes.iter().filter(|c| c.kind != "input" && !c.deleted).map(|c| c.name.clone()).collect()
    }

    pub(crate) fn dim_names(&self, cube: usize) -> Vec<String> {
        self.meta.cubes[cube].dims.iter().map(|&d| self.meta.dimensions[d].name.clone()).collect()
    }

    pub fn dim_index(&self, cube: usize, name: &str) -> Res<usize> {
        let key = normalise(name);
        self.meta.cubes[cube].dims.iter().position(|&d| normalise(&self.meta.dimensions[d].name) == key).ok_or_else(|| {
            model_err(format!("Cube '{}' has no dimension '{}'.", self.meta.cubes[cube].name, name), self.dim_names(cube), "Use one of the cube's dimensions.")
        })
    }

    /// A name the caller gives: an element it cannot see is refused as unknown, the same answer
    /// as a misspelling, and close matches come only from what it can see (security step 1c).
    pub fn resolve(dim: &DimMeta, name: &str) -> Res<u32> {
        dim.find(name).filter(|&e| crate::rights::sees(dim, e) && !crate::rights::hidden_alias(dim, name)).ok_or_else(|| {
            let names = Self::seen_names(dim);
            let mut options = closest(name, &names, 5);
            if options.is_empty() {
                options = names.into_iter().take(10).collect();
            }
            model_err(
                format!("'{}' is not an element of dimension '{}'.", name, dim.name),
                options,
                "Use one of the closest matches above, or search_elements to find the right name.",
            )
        })
    }

    /// A dimension's live element names the caller can see.
    pub(crate) fn seen_names(dim: &DimMeta) -> Vec<String> {
        if !crate::rights::limited(dim) {
            return dim.names();
        }
        dim.elements.iter().enumerate().filter(|(e, x)| !x.deleted && crate::rights::sees(dim, *e as u32)).map(|(_, x)| x.name.clone()).collect()
    }

    /// {dimension: element} to element ids, defaults filled in.
    pub fn coord(&self, cube: usize, cell: &Value) -> Res<Coord> {
        let Some(obj) = cell.as_object() else {
            return Err(api_err(
                format!("A cell must be an object of dimension to element, not {cell}."),
                self.dim_names(cube),
                r#"Give a cell like {"Entity": "Group", "Time": "Jan"}."#,
            ));
        };
        let n = self.meta.cubes[cube].dims.len();
        let mut given: Vec<Option<String>> = vec![None; n];
        for (d, name) in obj {
            given[self.dim_index(cube, d)?] = Some(as_str(name));
        }
        let mut ids = Vec::with_capacity(n);
        for (i, g) in given.into_iter().enumerate() {
            let dim = self.dim(cube, i);
            let name = match g.filter(|s| !s.is_empty()).or_else(|| Self::default_name(dim)) {
                Some(name) => name,
                None => {
                    return Err(api_err(
                        format!("No element given for dimension '{}', which has no single top element.", dim.name),
                        Self::seen_names(dim),
                        format!(r#"Add "{}": "<element>" to the cell."#, dim.name),
                    ))
                }
            };
            ids.push(Self::resolve(dim, &name)?);
        }
        Ok(ids)
    }

    pub fn names(&self, cube: usize, coord: &[u32]) -> Value {
        let mut m = Map::new();
        for (p, &e) in coord.iter().enumerate() {
            let dim = self.dim(cube, p);
            m.insert(dim.name.clone(), Value::String(dim.elements[e as usize].name.clone()));
        }
        Value::Object(m)
    }

    /// api.py resolve_sandbox_names: a tool call's sandbox arguments may give a sandbox's name
    /// (from create_sandbox) instead of its id. Ids win; a name must belong to one open sandbox.
    pub fn resolve_sandbox_names(&self, args: &mut Map<String, Value>) -> Res<()> {
        for key in ["sandbox", "from_sandbox", "against"] {
            let Some(given) = args.get(key).and_then(|v| v.as_str()).map(str::to_string) else { continue };
            if given.is_empty() || self.sandboxes.iter().any(|s| s.id == given) {
                continue;
            }
            let hits: Vec<String> = self.sandboxes.iter().filter(|s| normalise(&s.name) == normalise(&given)).map(|s| s.id.clone()).collect();
            match hits.len() {
                0 => {}
                1 => {
                    args.insert(key.into(), json!(hits[0]));
                }
                n => {
                    return Err(api_err(format!("{n} open sandboxes are named '{given}'."), hits,
                                       "Use the sandbox's id (create_sandbox returns it); a name works as a handle only when one open sandbox has it."))
                }
            }
        }
        Ok(())
    }

    pub fn sandbox(&self, id: &str) -> Res<&Sandbox> {
        self.sandboxes.iter().find(|s| s.id == id).ok_or_else(|| {
            let open: Vec<String> = self.sandboxes.iter().map(|s| s.id.clone()).collect();
            api_err(
                format!("There is no open sandbox '{id}'."),
                if open.is_empty() { vec!["(no open sandboxes)".into()] } else { open },
                "Use create_sandbox to start one, or one of the open sandboxes listed.",
            )
        })
    }

    /// The sandbox argument: None, or an open sandbox's overlay.
    pub fn overlay_of(&self, sandbox: Option<&Value>) -> Res<Option<u32>> {
        match sandbox {
            None | Some(Value::Null) => Ok(None),
            Some(v) if !truthy(Some(v)) => Ok(None),
            Some(v) => Ok(Some(self.sandbox(&as_str(v))?.overlay)),
        }
    }

    pub fn context(&self, cube: Option<usize>, sandbox: Option<&str>) -> Res<Value> {
        let mut ctx = Map::new();
        if let Some(c) = cube {
            // A cube the sandbox added is only in its Side's meta, which is swapped in while the
            // call is entered and kept in the Side otherwise (after a rebuild has left it).
            let side = sandbox.and_then(|s| self.sandbox(s).ok()).and_then(|sb| sb.side).filter(|id| self.entered != Some(*id));
            let cubes = match side {
                Some(id) => &self.sides[&id].meta.cubes,
                None => &self.meta.cubes,
            };
            ctx.insert("cube".into(), json!(cubes[c].name));
        }
        ctx.insert("state".into(), json!(sandbox.map_or("base".to_string(), |s| format!("sandbox {s}"))));
        ctx.insert("base_version".into(), json!(self.version));
        if let Some(s) = sandbox {
            let sb = self.sandbox(s)?;
            ctx.insert("branched_at_version".into(), json!(sb.base_version));
            ctx.insert("sandbox_writes".into(), json!(sb.work().writes.len()));
            if sb.base_version != self.version {
                ctx.insert("note".into(), json!("The base has changed since this sandbox branched; refresh_sandbox to rebase."));
            }
        }
        Ok(Value::Object(ctx))
    }

    pub fn type_name(&self, cube: usize, coord: &[u32]) -> String {
        let t = self.model().cell_type(cube, coord);
        if t.text {
            "text".into()
        } else if t.float {
            "float".into()
        } else {
            format!("fixed({})", t.scale)
        }
    }

    pub(crate) fn unit(&self, cube: usize, coord: &[u32]) -> Option<String> {
        // Display formats: through the cube's type_dimensions, in their order, as type and format are.
        self.meta.cubes[cube].type_dims.iter().find_map(|&p| self.dim(cube, p).elements[coord[p] as usize].unit.clone().filter(|u| !u.is_empty()))
    }

    /// A cell's value, in the base or a sandbox.
    pub fn value(&self, overlay: Option<u32>, cube: usize, coord: &[u32]) -> Option<V> {
        let g = self.eng(overlay).overlay_of(overlay);
        self.value_with(overlay, g.as_deref(), cube, coord)
    }

    /// `value` with the sandbox's overlay already taken (`ov`, for `overlay`), as parallel reads
    /// need: they take no lock of their own.
    pub fn value_with(&self, overlay: Option<u32>, ov: Option<&crate::engine::Overlay<K>>, cube: usize, coord: &[u32]) -> Option<V> {
        let model = &self.eng(overlay).model; // the engine holding the overlay knows its cells (8a.4: new elements and cubes)
        let t = model.cell_type(cube, coord);
        if t.text {
            // Text never consolidates: a total over text is empty.
            return if model.is_leaf_coord(cube, coord) { self.text.get(overlay, cube, coord).map(V::Text) } else { None };
        }
        let q: Option<Q> = match (overlay, ov) {
            (None, _) => self.engine.read(cube, coord),
            (Some(_), Some(ov)) => self.eng(overlay).read_q(Some(ov), cube, coord),
            (Some(_), None) => None, // no such sandbox
        };
        // As its own engine types it (8b.2: a sandbox may have changed the type).
        let q = q?;
        Some(if t.float { V::Float(q.to_f64()) } else { V::Fixed(q.round_scaled(t.scale), t.scale) })
    }

    /// An exact numeric value as a cell of this type shows it.
    pub fn q_value(&self, cube: usize, coord: &[u32], q: Option<Q>) -> Option<V> {
        let q = q?;
        let t = self.model().cell_type(cube, coord);
        if t.float {
            Some(V::Float(q.to_f64()))
        } else {
            Some(V::Fixed(q.round_scaled(t.scale), t.scale))
        }
    }

    /// model.py cell_format: the format a cell takes (docs/display-formats.md): the first type
    /// dimension's element at the cell that declares one, else the cube's default_format.
    pub(crate) fn cell_format(&self, cube: usize, coord: &[u32]) -> Option<String> {
        let c = &self.meta.cubes[cube];
        c.type_dims.iter().find_map(|&p| self.dim(cube, p).elements[coord[p] as usize].format.clone()).or_else(|| c.default_format.clone())
    }

    /// api.py _display: a cell's value as its format shows it in a locale (display formats, build
    /// step 2): a number through the cell's format (or its type's default), a date attribute's
    /// value in the locale's form; None for other text and for an empty cell.
    pub(crate) fn display(&self, cube: usize, coord: &[u32], v: Option<V>, loc: &str) -> Option<String> {
        let num = match v? {
            V::Fixed(n, s) => crate::formats::Num::fixed(n, s),
            V::Float(f) => crate::formats::Num::float(f),
            V::Text(id) => {
                let c = &self.meta.cubes[cube];
                if c.kind != "attribute" {
                    return None;
                }
                let of = c.of.as_deref().and_then(|o| self.meta.dimensions.iter().find(|d| d.name == o))?;
                let attr = &self.dim(cube, 1).elements[coord[1] as usize].name;
                let date = of.attr_kinds().iter().any(|(n, k)| n == attr && k == "date");
                return date.then(|| crate::formats::display_date(&crate::text::get(id), loc));
            }
        };
        let t = self.model().cell_type(cube, coord);
        Some(crate::formats::display(&num, self.cell_format(cube, coord).as_deref(), (!t.float).then_some(t.scale), loc))
    }

    /// api.py _locale: the locale a read shows values in (formatted: true), or None for raw values only.
    pub(crate) fn locale(args: &Map<String, Value>) -> Res<Option<String>> {
        let formatted = args.get("formatted").filter(|f| !f.is_null());
        if let Some(f) = formatted.filter(|f| !f.is_boolean()) {
            return Err(api_err(format!("formatted must be true or false, not {}.", crate::write::py_repr(f)), vec!["true".into(), "false".into()],
                               "Pass formatted: true to get each value's display text too."));
        }
        let on = formatted == Some(&Value::Bool(true));
        let locale = args.get("locale").filter(|l| !l.is_null());
        if locale.is_some() && !on {
            return Err(api_err("locale goes with formatted: true.", vec!["formatted".into()], "Pass formatted: true with locale, or leave locale out."));
        }
        if !on {
            return Ok(None);
        }
        match locale {
            None => Ok(Some(crate::formats::DEFAULT_LOCALE.into())),
            Some(Value::String(l)) if crate::formats::LOCALES.iter().any(|x| x.0 == l) => Ok(Some(l.clone())),
            Some(l) => Err(api_err(format!("Locale {} is not one niisa shows.", crate::write::py_repr(l)), crate::formats::locale_names(),
                                   "Use one of the locales listed, or leave locale out for en-US.")),
        }
    }

    pub fn cell_out(&self, cube: usize, coord: &[u32], v: Option<V>) -> Map<String, Value> {
        let mut m = Map::new();
        m.insert("cell".into(), self.names(cube, coord));
        m.insert("value".into(), out(v));
        m.insert("type".into(), json!(self.type_name(cube, coord)));
        if let Some(u) = self.unit(cube, coord) {
            m.insert("unit".into(), json!(u));
        }
        m
    }

    // ----- 1. describe_model -------------------------------------------------------------------
    pub fn describe_model(&self, args: &Map<String, Value>) -> Res<Value> {
        let sandbox = args.get("sandbox").filter(|s| truthy(Some(s))).map(as_str);
        let overlay = self.overlay_of(args.get("sandbox"))?;
        let cube_arg = args.get("cube").filter(|s| truthy(Some(s)));
        let dim_arg = args.get("dimension").filter(|s| truthy(Some(s)));
        if truthy(args.get("document")) && (cube_arg.is_some() || dim_arg.is_some()) {
            return Err(api_err("describe_model gives the document, or one cube or dimension, not both.",
                               vec!["document".into(), "cube".into(), "dimension".into()],
                               "Call it with document: true for the whole document, or with cube or dimension for that part."));
        }
        if truthy(args.get("document")) {
            if crate::rights::active() {
                // Security step 3: every element and grant.
                return Err(api_err("The whole model document is for model admins: it holds every element and grant.", vec![], "Call describe_model without document for the summary, or ask a model admin."));
            }
            if self.source.is_none() {
                return Err(Self::no_document());
            }
            let doc = match &sandbox {
                Some(sid) => self.sandbox_document(self.sandbox_index(sid)?)?,
                None => self.source.clone().unwrap(),
            };
            // 8a.5c: the document alone; the summary would repeat it.
            return Ok(json!({"context": self.context(None, sandbox.as_deref())?, "document": doc, "model": self.meta.name,
                             "open_sandboxes": self.open_sandboxes(),
                             "note": "The model document only; describe_model without document gives the summary and conventions."}));
        }
        let only_cube = cube_arg.map(|c| self.cube(c)).transpose()?;
        let only_dim = dim_arg.map(|d| self.dimension_index(d)).transpose()?;
        let limit = if only_dim.is_some() { DIMENSION_OUTLINE_LIMIT } else { OUTLINE_LIMIT };
        let mut dims = Vec::new();
        for (di, d) in self.meta.dimensions.iter().enumerate() {
            if only_dim.is_some_and(|x| x != di) || only_cube.is_some_and(|c| !self.meta.cubes[c].dims.contains(&di)) || d.deleted
                || crate::rights::hides_dimension(&d.name) {
                continue;
            }
            let mut e = Map::new();
            e.insert("name".into(), json!(d.name));
            e.insert("description".into(), json!(d.description));
            // Security step 1c: a limited caller sees only what it can read, and counts of only that.
            let flags = crate::rights::seen_of(d);
            let limited = flags.is_some();
            let seen = |x: u32| flags.as_ref().is_none_or(|f| f.get(x as usize).copied().unwrap_or(true));
            let live: Vec<u32> = if limited { d.live().into_iter().filter(|&x| seen(x)).collect() } else { d.live() };
            e.insert("elements".into(), json!(live.len()));
            e.insert("leaves".into(), json!(if limited { d.leaf_ids().iter().filter(|&&x| seen(x)).count() } else { d.leaf_ids().len() }));
            let hier: Map<String, Value> = d.hierarchies.iter().filter(|(_, r)| seen(*r)).map(|(h, r)| (h.clone(), json!(d.elements[*r as usize].name))).collect();
            let hiers = hier.len();
            e.insert("hierarchies".into(), Value::Object(hier));
            let roots = if limited {
                live.iter().filter(|&&x| !d.is_leaf(x) && crate::rights::seen_parents(d, x).is_empty()).count() // readable tops
            } else {
                d.roots().len()
            };
            if roots > hiers {
                e.insert("roots".into(), json!(roots));
            }
            e.insert("depth".into(), json!(d.depth()));
            e.insert("default".into(), json!(Self::default_name(d)));
            if let Some(a) = d.display_alias.as_ref().filter(|a| !crate::rights::hides_attribute(&d.name, a)) {
                e.insert("display_alias".into(), json!(a));
            }
            if let Some(x) = d.closed_through.filter(|&x| seen(x)) {
                e.insert("closed_through".into(), json!(d.elements[x as usize].name));
            }
            let tops = d.tops();
            if tops.is_empty() {
                e.insert("elements_list".into(), json!(live.iter().take(limit).map(|&x| &d.elements[x as usize].name).collect::<Vec<_>>()));
            } else if live.len() <= limit {
                let outline: Map<String, Value> = if limited {
                    crate::rights::seen_outlines(d, &tops)
                } else {
                    tops.iter().map(|(h, r)| (h.clone(), json!(d.outline(*r)))).collect()
                };
                e.insert("outline".into(), Value::Object(outline));
                let placed: std::collections::HashSet<u32> = tops.iter().flat_map(|(_, r)| d.descendants(*r)).collect();
                let standalone: Vec<&String> = live.iter().filter(|x| !placed.contains(x)).map(|&x| &d.elements[x as usize].name).collect();
                if !standalone.is_empty() {
                    e.insert("standalone".into(), json!(standalone));
                }
            }
            let shown = |a: &String| !d.attr_gone(a) && !crate::rights::hides_attribute(&d.name, a);
            if d.attributes.iter().any(|a| shown(&a.0)) {
                let attrs: Vec<Value> = d.attributes.iter().filter(|a| shown(&a.0)).map(|(n, k, ty)| {
                    let mut a = json!({"name": n, "kind": k});
                    if let Some(ty) = ty.as_ref().filter(|_| k == "numeric") {
                        a["type"] = json!(ty);
                    }
                    if let Some(text) = d.attribute_descriptions.get(n) {
                        a["description"] = json!(text);
                    }
                    a
                }).collect();
                e.insert("attributes".into(), json!(attrs));
                e.insert("attribute_cube".into(), json!(crate::meta::attribute_cube_name(&d.name)));
            }
            let own: Vec<Value> = self.seen_subsets(overlay, di).iter().filter(|s| !s.standard).map(subset_entry).collect();
            if !own.is_empty() {
                e.insert("subsets".into(), json!(own));
            }
            dims.push(Value::Object(e));
        }
        let mut cubes = Vec::new();
        for (ci, c) in self.meta.cubes.iter().enumerate() {
            if only_cube.is_some_and(|x| x != ci) || only_dim.is_some_and(|d| !c.dims.contains(&d)) || c.kind == "input" || c.deleted
                || crate::rights::hides_cube(&self.dim_names(ci)) {
                continue;
            }
            let mut typed = Vec::new();
            for &p in &c.type_dims {
                let dim = &self.meta.dimensions[c.dims[p]];
                let flags = crate::rights::seen_of(dim);
                for (xi, x) in dim.elements.iter().enumerate() {
                    let unit = x.unit.as_ref().filter(|u| !u.is_empty());
                    let seen = flags.as_ref().is_none_or(|f| f.get(xi).copied().unwrap_or(true));
                    if (x.ntype.is_some() || unit.is_some() || x.format.is_some()) && !x.deleted && seen {
                        let mut t = Map::new();
                        t.insert("element".into(), json!(x.name));
                        t.insert("dimension".into(), json!(dim.name));
                        t.insert("type".into(), json!(x.ntype.clone().unwrap_or_else(|| "None".into())));
                        if let Some(u) = unit {
                            t.insert("unit".into(), json!(u));
                        }
                        if let Some(f) = &x.format {
                            t.insert("format".into(), json!(f));
                        }
                        typed.push(Value::Object(t));
                    }
                }
            }
            typed.truncate(30);
            let mut entry = json!({"name": c.name, "kind": c.kind});
            if let Some(of) = &c.of {
                entry["of"] = json!(of);
            }
            if let Some(l) = self.meta.links.iter().find(|l| c.kind == "link" && l.name == c.name) {
                entry["link"] = json!({"pins": l.pins, "map": l.map}); // 4b.5: what the link reads, as declared
            }
            // Security step 3: a rule naming an element the caller cannot see is counted, not shown.
            let hidden: Vec<bool> = (0..c.rules.len()).map(|ri| self.rule_hidden(ci, ri)).collect();
            let described: Map<String, Value> = c.rules.iter().zip(&c.rule_descriptions).zip(&hidden).filter(|(_, h)| !**h)
                .filter_map(|((text, d), _)| d.as_ref().map(|d| (rule_name(text), json!(d)))).collect();
            let shown_rules: Vec<&String> = c.rules.iter().zip(&hidden).filter(|(_, h)| !**h).map(|(t, _)| t).collect();
            let mut fields = vec![("description", json!(c.description)),
                                  ("dimensions", json!(c.shown_dims().iter().map(|&d| &self.meta.dimensions[d].name).collect::<Vec<_>>())),
                                  ("rules", json!(shown_rules))];
            let unread = hidden.iter().filter(|h| **h).count();
            if unread > 0 {
                fields.push(("rules_you_cannot_read", json!(unread)));
            }
            if !described.is_empty() {
                fields.push(("rule_descriptions", Value::Object(described)));
            }
            fields.extend([("typed_elements", json!(typed)), ("default_type", json!(c.default_type))]);
            if let Some(f) = &c.default_format {
                fields.push(("default_format", json!(f)));
            }
            // Display formats: a dimension of the cube whose formats it does not use (not in its type_dimensions).
            let unused: Vec<&String> = c.dims.iter().enumerate().filter(|(p, _)| !c.type_dims.contains(p))
                .map(|(_, &d)| &self.meta.dimensions[d]).filter(|d| d.elements.iter().any(|e| e.format.is_some() && !e.deleted)).map(|d| &d.name).collect();
            if !unused.is_empty() {
                fields.push(("formats_not_used", json!(unused)));
            }
            let units_unused: Vec<&String> = c.dims.iter().enumerate().filter(|(p, _)| !c.type_dims.contains(p))
                .map(|(_, &d)| &self.meta.dimensions[d]).filter(|d| d.elements.iter().any(|e| e.unit.as_deref().is_some_and(|u| !u.is_empty()) && !e.deleted)).map(|d| &d.name).collect();
            if !units_unused.is_empty() {
                fields.push(("units_not_used", json!(units_unused)));
            }
            for (k, v) in fields {
                entry[k] = v;
            }
            cubes.push(entry);
        }
        let mut result = json!({
            "context": self.context(None, sandbox.as_deref())?,
            "model": self.meta.name,
            "description": self.meta.description,
            "settings": self.meta.settings,
            "dimensions": dims,
            "cubes": cubes,
            "open_sandboxes": self.open_sandboxes(),
        });
        if !self.meta.rights.is_empty() && cube_arg.is_none() && dim_arg.is_none() && !crate::rights::active() {
            // Security step 4a: after the cubes, as the reference orders it.
            let obj = result.as_object_mut().unwrap();
            let mut out = Map::new();
            for (k, v) in std::mem::take(obj) {
                let after = k == "cubes";
                out.insert(k, v);
                if after {
                    out.insert("rights".into(), json!(self.meta.rights));
                }
            }
            *obj = out;
        }
        let closed: Map<String, Value> = self.meta.dimensions.iter().filter(|d| !d.deleted && !crate::rights::hides_dimension(&d.name))
            .filter_map(|d| d.closed_through.filter(|&x| crate::rights::sees(d, x)).map(|x| (d.name.clone(), json!(d.elements[x as usize].name)))).collect();
        if !closed.is_empty() {
            // After settings, as the reference orders it.
            let obj = result.as_object_mut().unwrap();
            let mut out = Map::new();
            for (k, v) in std::mem::take(obj) {
                let after = k == "settings";
                out.insert(k, v);
                if after {
                    out.insert("closed_through".into(), Value::Object(closed.clone()));
                }
            }
            *obj = out;
        }
        if only_cube.is_some() || only_dim.is_some() {
            return Ok(result); // a part: the conventions were in the first, whole answer
        }
        result["conventions"] = json!([
                "A cell is {dimension: element}; a dimension left out means its 'default' element.",
                "Outlines indent two spaces per level; '-' before a name means it is subtracted from its parent, '~' that it has weight 0, and '*w ' that it has weight w (such as '*1/12 Jan'). An element can sit under several parents.",
                "Fixed-point values are exact decimal strings; float values (ratios) are numbers; text values are strings; empty is null.",
                "A dimension's closed_through (such as Month: Nov-26) is the last element whose data is complete; later elements may be \
partial or empty, and a read that mixes the two says so in its notes.",
                "Inputs go to leaf cells that no rule calculates, or where a rule stets. Totals and rule results are calculated.",
                format!("Writes go to a sandbox, or straight to the base (one commit) when write_cells has no sandbox. \
A write to a total must name a spread method: {}; a proportional spread can follow another slice with shape_from \
(a leaf for a leaf, or a total for a total of the same outline, such as one year for another), 'repeat' writes the \
value itself into every leaf (such as one price for many products), and 'last_pattern' repeats the \
shares a total was last spread with. mode 'set', 'add', or 'scale' (multiply what is there by the value, e.g. 0.97; totals keep their shape). \
A spread may fill at most settings.max_new_spread_cells cells that hold no input.",
                    SPREAD_METHODS.join(", ")),
                "commit_sandbox validates and commits. Roll back commit N with create_sandbox(revert_version=N).",
                "A read_slice axis can take a subset in place of parent: {\"dimension\": \"Entity\", \"subset\": \"#_Leaves\"}. \
Every dimension has the standard subsets #_All, #_Leaves, #_Totals, '#_<root> tree' for each root, '#_Level n' (0 = leaves) \
and #_Default; a dimension's 'subsets' lists the model's own.",
                "Names starting '#_' are generated by niisa. A dimension's attributes are cells of cube '#_<Dimension>' over the dimension \
and '#_<Dimension>_' (the attribute names), read and written like any cube; in rules, #_Entity![#_Entity_:Exclude FX].",
        ]);
        Ok(result)
    }

    /// Rights at commit (milestone 10 step 2): the cubes a sandbox has written cells in, by name,
    /// and whether it holds structure changes. None: no such sandbox.
    pub fn sandbox_reach(&self, sandbox: &str) -> Option<(Vec<String>, Vec<Value>, Value)> {
        // its id, or a name one open sandbox has (resolve_sandbox_names)
        let named: Vec<&crate::api::Sandbox> = self.sandboxes.iter().filter(|s| normalise(&s.name) == normalise(sandbox)).collect();
        let s = self.sandboxes.iter().find(|s| s.id == sandbox).or(if named.len() == 1 { Some(named[0]) } else { None })?;
        let mut cubes: Vec<usize> = s.work().writes.keys().map(|k| k.0).collect();
        cubes.sort_unstable();
        cubes.dedup();
        let names = cubes.into_iter().map(|ci| self.meta.cubes.get(ci).map_or_else(|| format!("#{ci}"), |c| c.name.clone())).collect();
        Some((names, s.structure.clone(), s.by.clone()))
    }

    /// Open sandboxes as the Explorer lists them: who opened each and when, what it holds.
    pub fn sandbox_details(&self) -> Vec<Value> {
        self.sandboxes.iter().map(|s| {
            json!({"id": s.id, "name": s.name, "branched_from": s.parent, "base_version": s.base_version, "behind": self.version.saturating_sub(s.base_version),
                   "writes": s.work().writes.len(), "structure_changes": s.structure.len(), "opened": s.opened, "by": s.by,
                   "connected": crate::sessions::creator(&self.meta.name, &s.id).is_some(),
                   "restored": self.restored.get(&s.id), "lost_on_restart": self.lost_on_restart(s)})
        }).collect()
    }

    fn open_sandboxes(&self) -> Vec<Value> {
        self.sandboxes.iter().map(|s| {
            let mut o = json!({"id": s.id, "name": s.name, "writes": s.work().writes.len()});
            if !s.structure.is_empty() {
                o["structure_changes"] = json!(s.structure.len());
            }
            o
        }).collect()
    }

    // ----- 2. search_elements ------------------------------------------------------------------
    pub fn search_elements(&self, query: &Value, dimension: Option<&Value>, limit: Option<&Value>, sandbox: Option<&Value>) -> Res<Value> {
        let limit = limit.map_or(Ok(20), |l| as_int(l, "limit"))?.clamp(1, 100) as usize;
        let sandbox_id = sandbox.filter(|s| truthy(Some(s))).map(as_str);
        let overlay = self.overlay_of(sandbox)?;
        let dims: Vec<&DimMeta> = match dimension.filter(|d| truthy(Some(d))) {
            Some(d) => {
                let d = as_str(d);
                let key = normalise(&d);
                let found: Vec<&DimMeta> = self.meta.dimensions.iter().filter(|x| normalise(&x.name) == key && !x.deleted && !crate::rights::hides_dimension(&x.name)).collect();
                if found.is_empty() {
                    let all: Vec<String> = self.meta.dimensions.iter().filter(|x| !x.deleted && !crate::rights::hides_dimension(&x.name)).map(|x| x.name.clone()).collect();
                    let near = closest(&d, &all, 5);
                    return Err(api_err(
                        format!("There is no dimension '{d}'."),
                        if near.is_empty() { all } else { near },
                        "Use one of the dimensions listed, or leave dimension out to search all.",
                    ));
                }
                found
            }
            None => self.meta.dimensions.iter().filter(|x| !x.deleted && !crate::rights::hides_dimension(&x.name)).collect(),
        };
        let q = normalise(&as_str(query));
        let (mut exact, mut partial, mut fuzzy): (Vec<(&DimMeta, u32)>, Vec<(&DimMeta, u32)>, Vec<(&DimMeta, u32)>) = Default::default();
        for d in &dims {
            for (i, e) in d.elements.iter().enumerate().filter(|(i, e)| !e.deleted && crate::rights::sees(d, *i as u32)) {
                let attr_aliases = d.alias_values.get(&(i as u32)).map(|v| v.iter().filter(|x| !crate::rights::hides_attribute(&d.name, &x.0)).map(|x| &x.1).collect::<Vec<_>>()).unwrap_or_default();
                let lowered: Vec<String> =
                    std::iter::once(&e.name).chain(&e.aliases).chain(attr_aliases).map(|n| n.to_lowercase()).collect();
                if lowered.iter().any(|n| *n == q) {
                    exact.push((d, i as u32));
                } else if lowered.iter().any(|n| n.contains(&q)) {
                    partial.push((d, i as u32));
                }
            }
        }
        if exact.is_empty() && partial.is_empty() {
            for d in &dims {
                for name in closest(&q, &Self::seen_names(d), limit) {
                    fuzzy.push((d, d.find(&name).unwrap()));
                }
            }
        }
        let n_exact = exact.len();
        let n_partial = partial.len();
        let found: Vec<(&DimMeta, u32)> = exact.into_iter().chain(partial).chain(fuzzy).collect();
        let mut matches = Vec::new();
        for (i, &(d, eid)) in found.iter().enumerate().take(limit) {
            let e = &d.elements[eid as usize];
            let mut m = Map::new();
            m.insert("dimension".into(), json!(d.name));
            m.insert("element".into(), json!(e.name));
            m.insert("leaf".into(), json!(e.children.is_empty()));
            m.insert("match".into(), json!(if i < n_exact { "exact" } else if i < n_exact + n_partial { "contains" } else { "close" }));
            if !e.aliases.is_empty() {
                m.insert("aliases".into(), json!(e.aliases));
            }
            if let Some(values) = d.alias_values.get(&eid) {
                let obj: Map<String, Value> = values.iter().filter(|(a, _)| !crate::rights::hides_attribute(&d.name, a)).map(|(a, v)| (a.clone(), json!(v))).collect();
                if !obj.is_empty() {
                    m.insert("alias_attributes".into(), Value::Object(obj));
                }
            }
            if !e.parents.is_empty() {
                let parents: Vec<&String> = e.parents.iter().take(PARENTS_SHOWN).map(|(p, _)| &d.elements[*p as usize].name).collect();
                m.insert("parents".into(), json!(parents));
                if e.parents.len() > PARENTS_SHOWN {
                    m.insert("parents_total".into(), json!(e.parents.len()));
                }
            }
            if !e.children.is_empty() {
                m.insert("hierarchy".into(), json!(e.hierarchy));
                m.insert("children".into(), json!(e.children.len()));
            }
            if !e.description.is_empty() {
                m.insert("description".into(), json!(e.description));
            }
            if let Some(u) = e.unit.as_ref().filter(|u| !u.is_empty()) {
                m.insert("unit".into(), json!(u));
            }
            if let Some(t) = &e.ntype {
                m.insert("type".into(), json!(t));
            }
            matches.push(Value::Object(m));
        }
        let mut result = Map::new();
        result.insert("context".into(), self.context(None, sandbox_id.as_deref())?);
        result.insert("query".into(), query.clone());
        let empty = matches.is_empty();
        result.insert("matches".into(), Value::Array(matches));
        // Model subsets whose name is the query (first) or contains it, as the base or the sandbox has them.
        let pools: Vec<std::borrow::Cow<'_, [crate::subsets::SubsetDef]>> = (0..self.meta.dimensions.len()).map(|di| self.seen_subsets(overlay, di)).collect();
        let pool = |d: &DimMeta| -> &[crate::subsets::SubsetDef] {
            let di = self.meta.dimensions.iter().position(|x| std::ptr::eq(x, d)).unwrap();
            &pools[di]
        };
        let own = || dims.iter().flat_map(|d| pool(d).iter().filter(|s| !s.standard).map(move |s| (*d, s)));
        let found_subsets: Vec<Value> = own().filter(|(_, s)| normalise(&s.name) == q)
            .chain(own().filter(|(_, s)| s.name.to_lowercase().contains(&q) && normalise(&s.name) != q))
            .take(limit)
            .map(|(d, s)| {
                let mut m = json!({"dimension": d.name, "subset": s.name});
                if !s.description.is_empty() {
                    m["description"] = json!(s.description);
                }
                m
            })
            .collect();
        if !found_subsets.is_empty() {
            result.insert("subsets".into(), Value::Array(found_subsets));
        }
        if found.len() > limit {
            result.insert(
                "truncated".into(),
                json!(format!("{} matches, showing {limit}. Give a dimension or a longer query to narrow it.", found.len())),
            );
        }
        if empty {
            result.insert("suggestion".into(), json!("No element matches. Try part of the name, or describe_model to see the dimensions."));
        }
        Ok(Value::Object(result))
    }

    // ----- 3. read_slice -----------------------------------------------------------------------
    fn axis_parent(&self, cube: usize, axis: &Map<String, Value>, pos: usize) -> Option<String> {
        axis.get("parent").filter(|p| truthy(Some(p))).map(as_str).or_else(|| Self::default_name(self.dim(cube, pos)))
    }

    /// Weights of an axis's children in their parent, when not 1 (for example -1 under EBITDA).
    fn weights(&self, cube: usize, axis: &Map<String, Value>) -> Res<Vec<(u32, Q)>> {
        let pos = self.dim_index(cube, &as_str(&axis["dimension"]))?;
        let dim = self.dim(cube, pos);
        let Some(parent) = self.axis_parent(cube, axis, pos) else { return Ok(vec![]) };
        if truthy(axis.get("leaves")) || axis.get("subset").is_some_and(|s| !s.is_null()) {
            return Ok(vec![]);
        }
        let p = Self::resolve(dim, &parent)?;
        Ok(dim.elements[p as usize].children.iter().filter(|c| c.1 != Q::new(1, 1)).copied().collect())
    }

    fn members(&self, cube: usize, axis: Option<&Value>, role: &str, overlay: Option<u32>) -> Res<(usize, Vec<u32>)> {
        let (pos, mut ids) = self.axis_members(cube, axis, role, overlay)?;
        // Security step 1c: hidden elements are left out of an axis, as if not there.
        if let Some(seen) = crate::rights::seen_of(self.dim(cube, pos)) {
            ids.retain(|&i| seen.get(i as usize).copied().unwrap_or(true));
        }
        match axis.and_then(|a| a.get("where")).filter(|w| truthy(Some(w))) {
            Some(spec) => Ok((pos, self.where_(cube, pos, ids, spec, overlay)?)),
            None => Ok((pos, ids)),
        }
    }

    /// api.py _where: the members whose attributes meet every condition, as the read sees them.
    fn where_(&self, cube: usize, pos: usize, ids: Vec<u32>, spec: &Value, overlay: Option<u32>) -> Res<Vec<u32>> {
        let di = self.meta.cubes[cube].dims[pos];
        let kinds: Vec<(String, String)> = self.meta.dimensions[di].attr_kinds();
        let d = &self.meta.dimensions[di];
        if let Some(spec) = spec.as_object().filter(|_| d.attributes.iter().any(|a| !d.attr_gone(&a.0) && crate::rights::hides_attribute(&d.name, &a.0))) {
            // step 5a: a hidden attribute is not there
            let shown: Vec<String> = d.attributes.iter().filter(|a| !d.attr_gone(&a.0) && !crate::rights::hides_attribute(&d.name, &a.0)).map(|a| a.0.clone()).collect();
            for name in spec.keys() {
                if crate::rights::hides_attribute(&d.name, name) || !d.attributes.iter().any(|a| !d.attr_gone(&a.0) && normalise(&a.0) == normalise(name)) {
                    return Err(api_err(format!("Dimension '{}' has no attribute '{name}'.", d.name), shown, "Use one of its attributes (listed)."));
                }
            }
        }
        let tests = parse_where(&self.meta.dimensions[di].name, &kinds, spec).map_err(|(p, o, s)| api_err(p, o, s))?;
        Ok(self.where_filter(di, &tests, ids, overlay))
    }

    /// subsets.py where_filter: the members whose attributes meet every test.
    pub(crate) fn where_filter(&self, di: usize, tests: &[WhereTest], ids: Vec<u32>, overlay: Option<u32>) -> Vec<u32> {
        if tests.is_empty() {
            return ids;
        }
        let ac = self.attribute_cube(di);
        let meets = |e: u32| -> bool {
            tests.iter().all(|(aid, op, targets)| {
                let v: Option<Cmp> = match self.value(overlay, ac, &[e, *aid]) {
                    None => None,
                    Some(V::Text(id)) => Some(Cmp::Text(normalise(&crate::text::get(id)))),
                    Some(V::Fixed(n, s)) => Some(Cmp::Num(crate::dec::Dec::scaled(n, s))),
                    Some(V::Float(_)) => None,
                };
                match *op {
                    "=" | "in" => targets.iter().any(|t| Cmp::same(&v, t)),
                    "!=" => !Cmp::same(&v, &targets[0]),
                    "contains" => matches!((&v, &targets[0]), (Some(Cmp::Text(a)), Some(Cmp::Text(b))) if a.contains(b.as_str())),
                    _ => match (&v, &targets[0]) {
                        (Some(Cmp::Num(a)), Some(Cmp::Num(b))) => {
                            let o = a.cmp_value(b);
                            match *op {
                                "<" => o == Ordering::Less,
                                "<=" => o != Ordering::Greater,
                                ">" => o == Ordering::Greater,
                                _ => o != Ordering::Less,
                            }
                        }
                        _ => false,
                    },
                }
            })
        };
        ids.into_iter().filter(|&e| meets(e)).collect()
    }

    /// The attribute cube of dimension di (which has attributes).
    pub(crate) fn attribute_cube(&self, di: usize) -> usize {
        let name = &self.meta.dimensions[di].name;
        self.meta.cubes.iter().position(|c| c.kind == "attribute" && c.of.as_deref() == Some(name.as_str())).expect("attribute cube")
    }

    // ----- attributes: aliases -----------------------------------------------------------------
    /// The text values of an attribute cube as a sandbox (or the base) sees them.
    pub(crate) fn attribute_texts(&self, overlay: Option<u32>, ac: usize) -> Vec<(Vec<u32>, String)> {
        self.text.cells(overlay, ac).into_iter().map(|(k, id)| (k, crate::text::get(id).to_string())).collect()
    }

    /// model.py Dimension.alias_problem over the given values of an attribute cube.
    pub(crate) fn alias_problem(&self, ac: usize, values: &[(Vec<u32>, String)]) -> Option<(String, String)> {
        let dim = &self.meta.dimensions[self.meta.cubes[ac].dims[0]];
        let kinds: Vec<(String, String)> = dim.attr_kinds();
        crate::compile::alias_problem(&dim.name, &kinds, &|k| dim.find_name(k), &|e| dim.elements[e as usize].name.clone(), values)
    }

    /// Make an attribute cube's committed alias values the names its dimension resolves.
    pub fn refresh_aliases(&mut self, ac: usize) {
        if self.meta.cubes[ac].of.is_none() {
            return;
        }
        let values = self.attribute_texts(None, ac);
        let di = self.meta.cubes[ac].dims[0];
        self.meta.dimensions[di].set_aliases(&values);
        // text naming an element resolves aliases too (4b.3a)
        let aliases = self.meta.dimensions[di].attr_aliases.iter().map(|(k, v)| (k.clone(), *v)).collect();
        self.engine.set_aliases(di, aliases);
    }

    /// rename_model in memory (8a.6b): the model's name and its document's.
    pub fn rename(&mut self, name: &str) {
        self.meta.name = name.to_string();
        self.compiled.exports.lock().unwrap().clear(); // the document changes
        *self.compiled.base.lock().unwrap() = None;
        if let Some(doc) = self.source.as_mut().and_then(|d| d.as_object_mut()) {
            doc.insert("name".into(), json!(name));
        }
    }

    pub fn refresh_all_aliases(&mut self) {
        for ac in 0..self.meta.cubes.len() {
            self.refresh_aliases(ac);
        }
    }

    /// Give an engine the text cells its rules read (4b.3a), as `overlay` (or the base) sees
    /// them, into its base: a new engine (load, a sandbox's own engine) starts without them.
    pub(crate) fn feed_texts(&self, engine: &mut crate::engine::Engine<K>, overlay: Option<u32>) -> Result<(), String> {
        let own = overlay.and_then(|o| self.text.overlay(o));
        self.feed_texts_with(engine, own.as_deref())
    }

    /// `feed_texts` with a sandbox's own text cells given (5b.1: at the new numbers, before they
    /// are moved there).
    pub(crate) fn feed_texts_with(&self, engine: &mut crate::engine::Engine<K>, own: Option<&Vec<std::collections::BTreeMap<Vec<u32>, Option<u32>>>>) -> Result<(), String> {
        let writes = self.texts_to_feed(engine, own);
        engine.give_texts(writes).map(|_| ())
    }

    /// feed_texts_with's cells (and the aliases it sets), for an engine that has not worked out
    /// its rules yet (Dec 8: a derived engine, given them before it builds).
    pub(crate) fn prep_texts(&self, engine: &mut crate::engine::Engine<K>, own: Option<&Vec<std::collections::BTreeMap<Vec<u32>, Option<u32>>>>) {
        let writes = self.texts_to_feed(engine, own);
        engine.preload_texts(writes);
    }

    fn texts_to_feed(&self, engine: &mut crate::engine::Engine<K>, own: Option<&Vec<std::collections::BTreeMap<Vec<u32>, Option<u32>>>>)
                     -> Vec<(usize, Vec<u32>, Option<u32>)> {
        let mut writes = Vec::new();
        for (c, _) in engine.reads_text.iter().enumerate().filter(|x| *x.1) {
            writes.extend(self.text.cells_with(own, c).into_iter().map(|(k, id)| (c, k, Some(id))));
            // The sandbox's clears too: an engine already given the base's text (the rebuild
            // path's give_base_texts) kept a cleared cell's base text (Dec 6).
            if let Some(m) = own.and_then(|o| o.get(c)) {
                writes.extend(m.iter().filter(|(k, v)| v.is_none() && !k.is_empty()).map(|(k, _)| (c, k.clone(), None)));
            }
        }
        for (d, dim) in self.meta.dimensions.iter().enumerate() {
            engine.set_aliases(d, dim.attr_aliases.iter().map(|(k, v)| (k.clone(), *v)).collect());
        }
        writes
    }

    /// The same for the base's own engine (its aliases come from refresh_all_aliases).
    pub(crate) fn feed_base_texts(&mut self) -> Result<(), String> {
        let mut lap = crate::startup::Lap::start();
        let writes = self.texts_read(&self.engine.reads_text, None);
        lap.phase("text cells rules read");
        self.engine.give_texts(writes).map(|_| ())
    }

    fn texts_read(&self, reads_text: &[bool], overlay: Option<u32>) -> Vec<(usize, Vec<u32>, Option<u32>)> {
        let mut writes = Vec::new();
        for (c, _) in reads_text.iter().enumerate().filter(|x| *x.1) {
            writes.extend(self.text.cells(overlay, c).into_iter().map(|(k, id)| (c, k, Some(id))));
        }
        writes
    }

    fn axis_members(&self, cube: usize, axis: Option<&Value>, role: &str, overlay: Option<u32>) -> Res<(usize, Vec<u32>)> {
        let Some(axis) = axis.and_then(|a| a.as_object()).filter(|a| a.contains_key("dimension")) else {
            return Err(api_err(
                format!("The {role} must name a dimension."),
                self.dim_names(cube),
                format!(r#"Give {role} like {{"dimension": "Account", "parent": "EBITDA"}}."#),
            ));
        };
        let pos = self.dim_index(cube, &as_str(&axis["dimension"]))?;
        let dim = self.dim(cube, pos);
        if let Some(name) = axis.get("subset").filter(|s| !s.is_null()) {
            for key in ["parent", "leaves"] {
                if truthy(axis.get(key)) {
                    return Err(api_err(format!("The {role} give both 'subset' and '{key}'."), vec!["subset".into(), key.into()],
                                       "Give a subset, or a parent (with leaves if you want them), not both; 'where' still applies after a subset."));
                }
            }
            let di = self.meta.cubes[cube].dims[pos];
            let seen = self.seen_subsets(overlay, di);
            let subset = self.find_subset_in(di, name, &seen)?;
            return Ok((pos, self.subset_members(di, subset, overlay)?));
        }
        let Some(parent_name) = self.axis_parent(cube, axis, pos) else {
            return Ok((pos, dim.live()));
        };
        let parent = Self::resolve(dim, &parent_name)?;
        if truthy(axis.get("leaves")) {
            return Ok((pos, dim.leaf_set_under(parent)));
        }
        let el = &dim.elements[parent as usize];
        if el.children.is_empty() {
            return Err(api_err(
                format!("'{}' in '{}' is a leaf, so it has no children to list.", el.name, dim.name),
                el.parents.iter().filter(|(p, _)| crate::rights::sees(dim, *p)).map(|(p, _)| dim.elements[*p as usize].name.clone()).collect(),
                "Use one of its parents (listed) as the parent, or read_cells for the leaf itself.",
            ));
        }
        Ok((pos, el.children.iter().map(|c| c.0).collect()))
    }

    #[allow(clippy::too_many_arguments)]
    pub fn read_slice(&self, args: &Map<String, Value>) -> Res<Value> {
        let c = self.cube(args.get("cube").unwrap_or(&Value::Null))?;
        let sandbox_arg = args.get("sandbox").filter(|s| truthy(Some(s))).map(as_str);
        let overlay = self.overlay_of(args.get("sandbox"))?;
        let filter = args.get("filter").filter(|f| !f.is_null()).cloned().unwrap_or_else(|| json!({}));
        let loc = Self::locale(args)?;
        let (row_pos, row_ids) = self.members(c, args.get("rows"), "rows", overlay)?;
        let mut col_pos: Option<usize> = None;
        let mut col_ids: Vec<Option<u32>> = vec![None];
        let columns = args.get("columns").filter(|x| truthy(Some(x)));
        let compare_with = args.get("compare_with").filter(|x| truthy(Some(x)));
        let mut all_columns = 0;
        if let Some(cols) = columns {
            if compare_with.is_some() {
                return Err(api_err("compare_with cannot be combined with columns.", vec!["columns".into(), "compare_with".into()],
                                   "Drop columns to get value, comparison and variance per row."));
            }
            let (p, ids) = self.members(c, Some(cols), "columns", overlay)?;
            if p == row_pos {
                return Err(api_err("Rows and columns use the same dimension.", self.dim_names(c), "Put a different dimension on the columns."));
            }
            all_columns = ids.len();
            col_pos = Some(p);
            col_ids = ids.into_iter().take(MAX_COLUMNS).map(Some).collect();
        }
        let filter_obj = filter.as_object().cloned().unwrap_or_default();
        for p in [Some(row_pos), col_pos].into_iter().flatten() {
            for d in filter_obj.keys() {
                if self.dim_index(c, d)? == p {
                    return Err(api_err(
                        format!("Dimension '{}' is on an axis and also in filter.", self.dim(c, p).name),
                        self.dim_names(c),
                        "Remove it from filter; use the axis 'parent' to choose where it starts.",
                    ));
                }
            }
        }
        // The axis dimensions at their first member: a flat dimension has no default to fall back on.
        let mut pinned = filter_obj.clone();
        for (p, first) in [(Some(row_pos), row_ids.first().copied()), (col_pos, col_ids.first().copied().flatten())] {
            if let Some(p) = p {
                let dim = self.dim(c, p);
                pinned.insert(dim.name.clone(), json!(dim.elements[first.unwrap_or_else(|| crate::rights::first_seen(dim)) as usize].name));
            }
        }
        let base = self.coord(c, &Value::Object(pinned.clone()))?;
        let other = match compare_with {
            Some(cw) => {
                let mut merged = pinned.clone();
                for (k, v) in cw.as_object().cloned().unwrap_or_default() {
                    merged.insert(k, v);
                }
                Some(self.coord(c, &Value::Object(merged))?)
            }
            None => None,
        };
        let limit = args.get("limit").map_or(Ok(25), |l| as_int(l, "limit"))?.clamp(1, MAX_ROWS) as usize;
        let offset = args.get("offset").filter(|o| !o.is_null()).map_or(Ok(0), |o| as_int(o, "offset"))?.max(0) as usize;
        let rows_axis = args["rows"].as_object().unwrap();
        let row_weights = self.weights(c, rows_axis)?;
        let mut out_rows: Vec<(Option<V>, Map<String, Value>)> = Vec::new();
        let include_empty = truthy(args.get("include_empty"));
        let grid = self.grid(overlay, c, &base, row_pos, &row_ids, col_pos, &col_ids)?;
        let compare = match &other {
            Some(o) => Some(self.grid(overlay, c, o, row_pos, &row_ids, None, &[None])?),
            None => None,
        };
        let rights = self.cube_rights_of(c); // security step 2: a cell the caller may not read is no access
        let no_access = || json!({"access": "none"});
        for (ri, &r) in row_ids.iter().enumerate() {
            let mut values: Vec<Option<V>> = grid[ri * col_ids.len()..(ri + 1) * col_ids.len()].to_vec();
            let mut entry = Map::new();
            entry.insert("row".into(), json!(self.dim(c, row_pos).elements[r as usize].name));
            if let Some(w) = row_weights.iter().find(|w| w.0 == r) {
                entry.insert("weight_in_parent".into(), crate::meta::weight_json(w.1));
            }
            // The cell each value is at (the comparison and the variance show in the row's cell's format).
            let at = |col: Option<u32>| {
                let mut k = base.clone();
                k[row_pos] = r;
                if let (Some(p), Some(x)) = (col_pos, col) {
                    k[p] = x;
                }
                k
            };
            // Each cell's right, looked up once (none when nothing limits the caller).
            let lvs: Vec<u8> = match &rights {
                Some(x) => col_ids.iter().map(|col| x.level(&at(*col))).collect(),
                None => Vec::new(),
            };
            let denied = |i: usize| lvs.get(i) == Some(&0); // no allocation when nothing limits the caller
            for (i, v) in values.iter_mut().enumerate() {
                if denied(i) {
                    *v = None;
                }
            }
            let shown_out = |v: Option<V>, d: bool| if d { no_access() } else { out(v) };
            let show = |v: Option<V>, col: Option<u32>| loc.as_deref().and_then(|l| self.display(c, &at(col), v, l));
            let mut any_denied = lvs.contains(&0);
            if let Some(cmps) = &compare {
                let cmp_denied = rights.as_ref().is_some_and(|x| {
                    let mut k = other.clone().unwrap();
                    k[row_pos] = r;
                    x.level(&k) == 0
                });
                any_denied |= cmp_denied;
                let cmp = if cmp_denied { None } else { cmps[ri] };
                entry.insert("value".into(), shown_out(values[0], denied(0)));
                entry.insert("compare".into(), shown_out(cmp, cmp_denied));
                let text = matches!(values[0], Some(V::Text(_))) || matches!(cmp, Some(V::Text(_)));
                let variance = ((matches!(values[0], Some(V::Fixed(..))) || matches!(cmp, Some(V::Fixed(..)))) && !text && !denied(0) && !cmp_denied)
                    .then(|| difference(values[0], cmp));
                if let Some(d) = variance {
                    entry.insert("variance".into(), out(d));
                }
                if loc.is_some() {
                    for (key, v) in [("text", values[0]), ("compare_text", cmp)] {
                        if let Some(t) = show(v, None) {
                            entry.insert(key.into(), json!(t));
                        }
                    }
                    if let Some(d) = variance {
                        entry.insert("variance_text".into(), json!(show(d, None)));
                    }
                }
                values = vec![values[0], cmp];
            } else if col_pos.is_none() {
                entry.insert("value".into(), shown_out(values[0], denied(0)));
                if let Some(t) = show(values[0], None) {
                    entry.insert("text".into(), json!(t));
                }
            } else {
                entry.insert("values".into(), Value::Array(values.iter().enumerate().map(|(i, v)| shown_out(*v, denied(i))).collect()));
                if loc.is_some() {
                    entry.insert("texts".into(), Value::Array(values.iter().zip(&col_ids).map(|(v, col)| json!(show(*v, *col))).collect()));
                }
            }
            if !lvs.is_empty() {
                // Security step 2: cells the caller may read but not write.
                let ro: Vec<Option<u32>> = col_ids.iter().copied().zip(&lvs).filter(|(_, lv)| **lv == 1).map(|(col, _)| col).collect();
                if !ro.is_empty() {
                    entry.insert("read_only".into(), match col_pos {
                        Some(p) => json!(ro.iter().map(|col| &self.dim(c, p).elements[col.unwrap() as usize].name).collect::<Vec<_>>()),
                        None => json!(true),
                    });
                }
            }
            if include_empty || any_denied || values.iter().any(|v| v.is_some()) {
                let key = values.iter().flatten().copied().max_by(|a, b| a.abs_cmp(*b));
                out_rows.push((key, entry));
            }
        }
        let top = args.get("top").filter(|t| truthy(Some(t)));
        if let Some(t) = top {
            // Python's sort(reverse=True) is stable: equal keys keep their order.
            out_rows.sort_by(|a, b| match (b.0, a.0) {
                (None, None) => Ordering::Equal,
                (None, Some(x)) => V::Fixed(0, 0).abs_cmp(x),
                (Some(x), None) => x.abs_cmp(V::Fixed(0, 0)),
                (Some(x), Some(y)) => x.abs_cmp(y),
            });
            out_rows.truncate(as_int(t, "top")?.max(1) as usize);
        }
        let total_rows = out_rows.len();
        let shown: Vec<Value> = out_rows.into_iter().skip(offset).take(limit).map(|(_, e)| Value::Object(e)).collect();
        let mut fixed = Map::new();
        for (p, &e) in base.iter().enumerate() {
            if p != row_pos && Some(p) != col_pos {
                let dim = self.dim(c, p);
                fixed.insert(dim.name.clone(), json!(dim.elements[e as usize].name));
            }
        }
        let mut result = Map::new();
        result.insert("context".into(), self.context(Some(c), sandbox_arg.as_deref())?);
        result.insert("rows_dimension".into(), json!(self.dim(c, row_pos).name));
        result.insert("fixed".into(), Value::Object(fixed.clone()));
        let shown_len = shown.len();
        result.insert("rows".into(), Value::Array(shown));
        if let Some(p) = col_pos {
            let dim = self.dim(c, p);
            result.insert("columns_dimension".into(), json!(dim.name));
            result.insert("columns".into(), json!(col_ids.iter().map(|x| &dim.elements[x.unwrap() as usize].name).collect::<Vec<_>>()));
        }
        if let Some(o) = &other {
            let names = self.names(c, o);
            // Each row compares with itself, so the rows' parent is not part of the comparison.
            let rows_dim = self.dim(c, row_pos).name.clone();
            let diff: Map<String, Value> = names.as_object().unwrap().iter()
                .filter(|(k, v)| **k != rows_dim && fixed.get(*k) != Some(*v)).map(|(k, v)| (k.clone(), v.clone())).collect();
            result.insert("compare_with".into(), Value::Object(diff));
        }
        let mut notes = Vec::new();
        let n_shown = shown_len;
        if offset > 0 {
            notes.push(if n_shown > 0 { format!("{total_rows} rows, showing rows {} to {}.", offset + 1, offset + n_shown) }
                       else { format!("{total_rows} rows: offset {offset} is past the last.") });
        } else if total_rows > limit {
            notes.push(format!("{total_rows} rows, showing {limit}. Use top, a lower parent, or a higher limit (up to {MAX_ROWS}), or offset for the next page."));
        }
        if offset > 0 || total_rows > limit {
            result.insert("total_rows".into(), json!(total_rows));
        }
        if offset + n_shown < total_rows {
            result.insert("next_offset".into(), json!(offset + n_shown));
        }
        if columns.is_some() && all_columns > MAX_COLUMNS {
            notes.push(format!("Columns cut to {MAX_COLUMNS}. Choose a lower parent for the columns."));
        }
        if top.is_none() {
            let skipped = row_ids.len() - total_rows;
            if skipped > 0 {
                notes.push(format!("{skipped} empty rows left out; set include_empty to show them."));
            }
        }
        if !notes.is_empty() {
            result.insert("truncated".into(), json!(notes.join(" ")));
        }
        let mut by_pos: HashMap<usize, Vec<u32>> = HashMap::new();
        by_pos.insert(row_pos, row_ids.clone());
        if let Some(p) = col_pos {
            by_pos.insert(p, col_ids.iter().flatten().copied().collect());
        }
        let closed = self.closed_notes(c, &by_pos, Some(&base));
        if !closed.is_empty() {
            result.insert("notes".into(), json!(closed));
        }
        Ok(Value::Object(result))
    }

    /// api.py _closed_notes (Dec 8): for each dimension with a closed_through, a note when the
    /// elements a read covers reach both the closed leaves (up to the mark, by element id) and
    /// later ones.
    fn closed_notes(&self, c: usize, by_pos: &HashMap<usize, Vec<u32>>, base: Option<&[u32]>) -> Vec<String> {
        let mut notes = Vec::new();
        for p in 0..self.meta.cubes[c].dims.len() {
            let d = self.dim(c, p);
            let (Some(mark), Some(through)) = (d.closed_mark(), d.closed_through.filter(|&t| crate::rights::sees(d, t))) else { continue };
            let ids: Vec<u32> = match (by_pos.get(&p), base) {
                (Some(ids), _) => ids.clone(),
                (None, Some(b)) => vec![b[p]],
                (None, None) => Vec::new(),
            };
            let (mut later, mut earlier) = (std::collections::BTreeSet::new(), false);
            for e in ids {
                for leaf in d.leaf_set_under(e) {
                    if leaf > mark {
                        later.insert(leaf);
                    } else {
                        earlier = true;
                    }
                }
            }
            if earlier && !later.is_empty() {
                // Security step 1c: only names the caller can read.
                let shown: Vec<u32> = later.iter().copied().filter(|&x| crate::rights::sees(d, x)).collect();
                let mut names: Vec<&str> = shown.iter().take(3).map(|&x| d.elements[x as usize].name.as_str()).collect();
                if shown.len() > 3 {
                    names.push("...");
                }
                let listed = if shown.is_empty() { String::new() } else { format!(" ({})", names.join(", ")) };
                notes.push(format!("{} is closed through {}: this read also covers later elements{}, whose data may be partial or missing.",
                                   d.name, d.elements[through as usize].name, listed));
            }
        }
        notes
    }

    // ----- 4. read_cells -----------------------------------------------------------------------
    /// This call's caller's rights in cube `c` (None: every cell writable).
    /// api.py _rule_hidden: whether rule `ri` of cube `c` names an element the caller cannot see,
    /// by a reference or a target covering it. Always false for a caller no grant limits.
    pub(crate) fn rule_hidden(&self, c: usize, ri: usize) -> bool {
        if !crate::rights::active() {
            return false;
        }
        let model = self.model();
        let Some(rule) = model.cubes.get(c).filter(|x| ri < x.rules.len() + x.rights.len()).map(|_| model.rule(c, ri)) else { return false };
        rule.refs.iter().any(|r| r.overrides.iter().any(|&(p, e)| !crate::rights::sees(self.dim(r.cube, p), e)))
            || rule.refs.iter().any(|r| r.cube != c && self.meta.cubes.get(r.cube).is_some_and(|x| {
                !crate::rights::reads_cube(&x.name, &(0..x.dims.len()).map(|p| self.dim(r.cube, p).name.clone()).collect::<Vec<_>>())
            }))
            || rule.target.iter().enumerate().any(|(p, t)| {
                t.as_ref().is_some_and(|set| set.iter().enumerate().any(|(e, &on)| on && !crate::rights::sees(self.dim(c, p), e as u32)))
            })
    }

    /// api.py _rights_rule_text: rights rule k of base cube ci as a refusal names it: whose and
    /// on which cube, and ": its text" unless it names an element the caller cannot see.
    fn rights_rule_text(&self, ci: usize, k: usize) -> (String, String) {
        let model = &self.engine.model;
        let cname = &model.cubes[ci].name;
        let listed = self.base_meta().rights.iter().filter(|r| r["cube"].as_str().is_some_and(|x| normalise(x) == normalise(cname))).nth(k);
        let role = listed.and_then(|r| r["role"].as_str()).unwrap_or_default();
        let slice = listed.and_then(|r| r["slice"].as_object()).filter(|m| !m.is_empty())
            .map_or(String::new(), |m| format!(" ({})", m.iter().map(|(d, e)| format!("{d}: {}", crate::compile::py_str_pub(e))).collect::<Vec<_>>().join(", ")));
        let who = format!("role '{role}' on cube '{cname}'{slice}");
        let hidden = self.rule_hidden(ci, model.cubes[ci].rules.len() + k);
        (who, if hidden { String::new() } else { format!(": {}", listed.and_then(|r| r["rule"].as_str()).unwrap_or_default()) })
    }

    /// api.py _unwritable_cell: the refusal of a write to a cell the caller may not write, with
    /// the rights rule that keeps it when one does (security step 4c), else the grants.
    pub(crate) fn unwritable_cell(&self, c: usize, coord: &[u32], rights: &crate::rights::CubeRights) -> ApiError {
        let label = self.label(c, coord);
        match rights.why_not(coord) {
            Some(crate::rights::WhyNot::Rule((ci, k), level)) => {
                let (who, text) = self.rights_rule_text(ci, k);
                api_err(format!("You may not write cell {label}: the rights rule of {who} gives \"{}\" there{text}.", crate::rights::RIGHTS[level as usize]), vec![],
                        "Leave it out. The right follows the committed cells the rule reads; a model admin or one of its deciders may change them.")
            }
            Some(crate::rights::WhyNot::Deciding((ci, k))) => {
                let (who, text) = self.rights_rule_text(ci, k);
                api_err(format!("You may not write cell {label}: only model admins and the rule's deciders write the cells the rights rule of {who} reads{text}."), vec![],
                        "Leave it out, or ask a model admin or one of the rule's deciders to write it.")
            }
            None => api_err(format!("You may not write cell {label}."), vec![], "Your roles do not give write on it. Leave it out, or ask a model admin to change the grants."),
        }
    }

    /// api.py _read_only_reason: why the caller may read a cell but not write it, for
    /// explain_cell (the reason a write there is refused with).
    pub(crate) fn read_only_reason(&self, coord: &[u32], rights: &crate::rights::CubeRights) -> String {
        match rights.why_not(coord) {
            Some(crate::rights::WhyNot::Rule((ci, k), level)) => {
                let (who, text) = self.rights_rule_text(ci, k);
                format!("the rights rule of {who} gives \"{}\" there{text}.", crate::rights::RIGHTS[level as usize])
            }
            Some(crate::rights::WhyNot::Deciding((ci, k))) => {
                let (who, text) = self.rights_rule_text(ci, k);
                format!("only model admins and the rule's deciders write the cells the rights rule of {who} reads{text}.")
            }
            None => "your roles do not give write on it.".to_string(),
        }
    }

    pub(crate) fn cube_rights_of(&self, c: usize) -> Option<crate::rights::CubeRights> {
        let dims: Vec<&DimMeta> = (0..self.meta.cubes[c].dims.len()).map(|p| self.dim(c, p)).collect();
        crate::rights::cube_rights(&self.meta.cubes[c].name, &dims)
    }

    pub fn read_cells(&self, args: &Map<String, Value>) -> Res<Value> {
        let c = self.cube(args.get("cube").unwrap_or(&Value::Null))?;
        let sandbox_arg = args.get("sandbox").filter(|s| truthy(Some(s))).map(as_str);
        let overlay = self.overlay_of(args.get("sandbox"))?;
        let cells = args.get("cells").and_then(|c| c.as_array()).cloned().unwrap_or_default();
        if cells.is_empty() || cells.len() > 500 {
            return Err(api_err(format!("read_cells takes 1 to 500 cells, not {}.", cells.len()), vec![], "Use read_slice for larger areas."));
        }
        // Names first, in order (the first bad cell is the error), then the values in parallel.
        let loc = Self::locale(args)?;
        let coords = cells.iter().map(|cell| self.coord(c, cell)).collect::<Res<Vec<_>>>()?;
        let values: Vec<Option<V>> = self.values(overlay, c, &coords);
        let rights = self.cube_rights_of(c); // security step 2
        let out_cells: Vec<Value> = coords.iter().zip(values).map(|(coord, v)| {
            if rights.as_ref().is_some_and(|x| x.level(coord) == 0) {
                let mut m = self.cell_out(c, coord, None);
                m.insert("value".into(), json!({"access": "none"}));
                return Value::Object(m);
            }
            let mut m = self.cell_out(c, coord, v);
            if let Some(t) = loc.as_deref().and_then(|l| self.display(c, coord, v, l)) {
                m.insert("text".into(), json!(t));
            }
            if rights.as_ref().is_some_and(|x| x.level(coord) == 1) {
                m.insert("access".into(), json!("read"));
            }
            Value::Object(m)
        }).collect();
        let mut result = Map::new();
        result.insert("context".into(), self.context(Some(c), sandbox_arg.as_deref())?);
        result.insert("cells".into(), Value::Array(out_cells));
        let mut result = with_fixed(result, "cells");
        let by_pos: HashMap<usize, Vec<u32>> = (0..self.meta.cubes[c].dims.len()).map(|p| (p, coords.iter().map(|k| k[p]).collect())).collect();
        let closed = self.closed_notes(c, &by_pos, None);
        if !closed.is_empty() {
            result.insert("notes".into(), json!(closed));
        }
        Ok(Value::Object(result))
    }
}

/// api.py _compact / _with_fixed (8a.5c): with two or more entries in result[key], the dimensions
/// every entry's cell has at the same element move to one "fixed" map, placed just before key,
/// and each cell keeps only the others. Unchanged for fewer entries or when nothing is shared.
pub(crate) fn with_fixed(result: Map<String, Value>, key: &str) -> Map<String, Value> {
    let Some(Value::Array(entries)) = result.get(key) else { return result };
    if entries.len() < 2 {
        return result;
    }
    let Some(first) = entries[0]["cell"].as_object() else { return result };
    let fixed: Map<String, Value> = first
        .iter()
        .filter(|(d, e)| entries[1..].iter().all(|x| x["cell"].get(d.as_str()) == Some(e)))
        .map(|(d, e)| (d.clone(), e.clone()))
        .collect();
    if fixed.is_empty() {
        return result;
    }
    let mut out = Map::new();
    for (k, v) in result {
        if k == key {
            out.insert("fixed".into(), Value::Object(fixed.clone()));
            let mut list = v;
            for x in list.as_array_mut().unwrap() {
                if let Some(cell) = x.get_mut("cell").and_then(|c| c.as_object_mut()) {
                    cell.retain(|d, _| !fixed.contains_key(d));
                }
            }
            out.insert(k, list);
        } else {
            out.insert(k, v);
        }
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn decimal_strings_follow_python() {
        // Expected values from Python's str(Decimal(n).scaleb(-s)).
        assert_eq!(dec_str(10000, 2), "100.00");
        assert_eq!(dec_str(-550, 2), "-5.50");
        assert_eq!(dec_str(5, 2), "0.05");
        assert_eq!(dec_str(0, 2), "0.00");
        assert_eq!(dec_str(42, 0), "42");
        assert_eq!(dec_str(1234, 10), "1.234E-7");
        assert_eq!(dec_str(1, 7), "1E-7");
        assert_eq!(dec_str(1, 6), "0.000001");
        assert_eq!(dec_str(-12345678, 16), "-1.2345678E-9");
    }
}

/// A where-condition operand: a number (numeric attributes) or normalised text.
#[derive(Clone, Debug)]
pub(crate) enum Cmp {
    Num(crate::dec::Dec),
    Text(String),
}

impl Cmp {
    fn same(a: &Option<Cmp>, b: &Option<Cmp>) -> bool {
        match (a, b) {
            (None, None) => true,
            (Some(Cmp::Num(x)), Some(Cmp::Num(y))) => x.eq_value(y),
            (Some(Cmp::Text(x)), Some(Cmp::Text(y))) => x == y,
            _ => false,
        }
    }
}

/// A model subset as describe_model lists it: its name, and its description if it has one.
fn subset_entry(s: &crate::subsets::SubsetDef) -> Value {
    let mut m = json!({"name": s.name});
    if !s.description.is_empty() {
        m["description"] = json!(s.description);
    }
    if s.scope != "shared" {
        m["scope"] = json!(s.scope);
    }
    if let Some(o) = &s.owner {
        m["owner"] = json!(o);
    }
    // subsets.py subset_kind: "fixed list" (a picklist of only its own members, perhaps sorted)
    // or "dynamic", the stages that define it, and what besides structure its members change with.
    let present = [("hierarchy", s.hierarchy.is_some()), ("text", s.text.is_some()), ("where", s.where_.is_some()),
                   ("data", s.data.is_some()), ("picklist", s.picklist.is_some()), ("sort", s.sort.is_some())];
    let stages: Vec<&str> = present.iter().filter(|(_, on)| *on).map(|(n, _)| *n).collect();
    let fixed = s.picklist.as_ref().is_some_and(|p| p.mode == "only") && stages.iter().all(|n| matches!(*n, "picklist" | "sort"));
    m["kind"] = json!(if fixed { "fixed list" } else { "dynamic" });
    m["stages"] = json!(stages);
    if let Some(w) = crate::subsets::changes_with(s) {
        m["changes_with"] = json!(w);
    }
    m
}

/// One attribute condition: (attribute id, op, targets with None for empty).
pub(crate) type WhereTest = (u32, &'static str, Vec<Option<Cmp>>);

const WHERE_OPS: [&str; 8] = ["=", "!=", "in", "<", "<=", ">", ">=", "contains"];

/// subsets.py parse_where: attribute conditions as tests, or the problem as (problem, options,
/// suggestion), which read_slice raises as an ApiError and a subset definition as a ModelError.
/// `attributes` are the dimension's (name, kind) in declaration order.
pub(crate) fn parse_where(dim_name: &str, attributes: &[(String, String)], spec: &Value) -> Result<Vec<WhereTest>, (String, Vec<String>, String)> {
    if attributes.is_empty() {
        return Err((format!("Dimension '{dim_name}' has no attributes, so 'where' cannot select on it."), vec![],
                    "Declare attributes on the dimension, or drop 'where'.".into()));
    }
    let Some(spec) = spec.as_object() else {
        return Err((format!("'where' must be an object of attribute to condition, not {}.", crate::write::py_repr(spec)), vec![],
                    r#"Give where like {"Region": "APAC"} or {"Headcount": {">": 10}}."#.into()));
    };
    let mut tests = Vec::new();
    for (name, cond) in spec {
        let Some(aid) = attributes.iter().position(|a| normalise(&a.0) == normalise(name)) else {
            return Err((format!("Dimension '{dim_name}' has no attribute '{name}'."), attributes.iter().map(|a| a.0.clone()).collect(),
                        "Use one of its attributes (listed).".into()));
        };
        let (attr, kind) = (&attributes[aid].0, attributes[aid].1.as_str());
        let (op, target): (&'static str, Value) = match cond.as_object() {
            None => ("=", cond.clone()),
            Some(o) => match o.iter().next().filter(|_| o.len() == 1).and_then(|(k, v)| WHERE_OPS.iter().find(|x| **x == k.as_str()).map(|x| (*x, v.clone()))) {
                Some(x) => x,
                None => {
                    return Err((format!("Condition {} on '{attr}' is not understood.", crate::write::py_repr(cond)),
                                WHERE_OPS.iter().map(|x| x.to_string()).collect(),
                                r#"Give a value for equality, or one operator such as {"!=": "APAC"}, {"in": ["APAC", "EMEA"]} or {">": 10}."#.into()))
                }
            },
        };
        if ["<", "<=", ">", ">="].contains(&op) && kind != "numeric" {
            return Err((format!("Attribute '{attr}' is {kind}, so it cannot be compared with '{op}'."), vec!["=".into(), "!=".into(), "in".into(), "contains".into()],
                        "Compare text and alias attributes with =, !=, in or contains.".into()));
        }
        if op == "contains" && kind == "numeric" {
            return Err((format!("Attribute '{attr}' is numeric, so it cannot be compared with 'contains'."), vec!["=".into(), "!=".into(), "in".into(), "<".into(), "<=".into(), ">".into(), ">=".into()],
                        "Compare numeric attributes with =, !=, in, <, <=, > or >=.".into()));
        }
        if op == "contains" && !target.as_str().is_some_and(|t| !t.trim().is_empty()) {
            return Err((format!("Condition 'contains' on '{attr}' needs some text, not {}.", crate::write::py_repr(&target)), vec![],
                        r#"Give text such as {"contains": "fab"}."#.into()));
        }
        if op == "in" && !target.is_array() {
            return Err((format!("Condition 'in' on '{attr}' needs a list, not {}.", crate::write::py_repr(&target)), vec![],
                        r#"Give a list such as {"in": ["APAC", "EMEA"]}."#.into()));
        }
        let raw: Vec<Value> = if op == "in" { target.as_array().unwrap().clone() } else { vec![target.clone()] };
        let mut targets = Vec::new();
        for t in &raw {
            let s = match t {
                Value::Null => None,
                Value::String(s) => Some(s.clone()),
                other => Some(crate::compile::py_str_pub(other)),
            };
            targets.push(match s {
                None => None,
                Some(s) if kind == "numeric" && s.trim().is_empty() => None,
                Some(s) if kind != "numeric" && s.is_empty() => None,
                Some(s) if kind == "numeric" => match crate::dec::Dec::parse(s.trim()) {
                    Some(crate::dec::Parsed::Finite(d)) => Some(Cmp::Num(d)),
                    _ => {
                        return Err((format!("Condition value {} for '{attr}' is not a number.", crate::write::py_repr(&target)), vec![],
                                    r#"Give a number such as 10 or "2.5"."#.into()))
                    }
                },
                Some(s) => Some(Cmp::Text(normalise(&s))),
            });
        }
        tests.push((aid as u32, op, targets));
    }
    Ok(tests)
}

/// A rule's name from its text, `rule <name> at|for ...` (compiled texts are whitespace-normalised).
fn rule_name(text: &str) -> String {
    text.split_whitespace().nth(1).unwrap_or_default().to_string()
}
