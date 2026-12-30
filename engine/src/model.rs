// SPDX-License-Identifier: AGPL-3.0-only
//! Model loading from the Python exporter's compiled form (engine/model.json).

use crate::num::{parse_scaled, Q};
use rustc_hash::FxHashMap;
use serde::Deserialize;
use std::sync::{Arc, Mutex};

pub const MAXD: usize = 16;

// ----- exported JSON ---------------------------------------------------------------------
#[derive(Deserialize)]
struct XModel {
    dims: Vec<XDim>,
    cubes: Vec<XCube>,
}

#[derive(Deserialize)]
pub(crate) struct XDim {
    pub(crate) name: String,
    pub(crate) hierarchies: Vec<XHier>,
    pub(crate) elements: Vec<XElem>,
    /// Dec 25: no two elements share a normalised name (the compiler knows it from its name
    /// index; Dim::distinct). False when not known, as for a model read from disk.
    #[serde(default)]
    pub(crate) distinct: bool,
}

#[derive(Deserialize)]
pub(crate) struct XHier {
    pub(crate) name: String,
    pub(crate) root: u32,
}

#[derive(Deserialize)]
pub(crate) struct XElem {
    pub(crate) name: String,
    #[serde(rename = "type")]
    pub(crate) ty: Option<XType>,
    pub(crate) children: Vec<(u32, XWeight)>,
    /// 8b: a deleted element keeps its id but is no leaf of anything: rules never reach it.
    #[serde(default)]
    pub(crate) deleted: bool,
}

/// A weight in model.json: an integer, or an exact fraction "n/d".
#[derive(Deserialize, Clone)]
#[serde(untagged)]
pub enum XWeight {
    Int(i64),
    Frac(String),
}

impl XWeight {
    pub fn to_q(&self) -> Result<Q, String> {
        match self {
            XWeight::Int(v) => Ok(Q::new(*v as i128, 1)),
            XWeight::Frac(t) => {
                let (n, d) = t.split_once('/').ok_or(format!("bad weight {t}"))?;
                let (n, d): (i128, i128) = (n.trim().parse().map_err(|_| format!("bad weight {t}"))?, d.trim().parse().map_err(|_| format!("bad weight {t}"))?);
                if d == 0 {
                    return Err(format!("bad weight {t}"));
                }
                Ok(Q::new(n, d))
            }
        }
    }
}

#[derive(Deserialize)]
pub(crate) struct XType {
    pub(crate) kind: String,
    pub(crate) scale: u32,
}

#[derive(Deserialize)]
struct XCube {
    name: String,
    #[serde(default)]
    kind: Option<String>,
    /// An input companion's cube (4b.2c); an attribute cube's dimension.
    #[serde(default)]
    of: Option<usize>,
    dims: Vec<usize>,
    type_dims: Vec<usize>,
    #[serde(default)]
    default_type: Option<XType>,
    scale: u32,
    rules: Vec<XRule>,
    views: Vec<XView>,
    /// restructure_cube add (Dec 6): (position, element id) where the cube put its cells.
    #[serde(default)]
    added_at: Vec<(usize, u32)>,
    /// restructure_cube remove (Dec 7): (dimension name normalised, element name) it kept.
    #[serde(default)]
    removed_at: Vec<(String, String)>,
    /// Security step 4b: the cube's rights rules (compile.rs RightsRule).
    #[serde(default)]
    rights: Vec<XRights>,
}

#[derive(Deserialize)]
struct XRights {
    role: String,
    slice: Vec<(usize, Vec<u32>)>,
    depends: Vec<usize>,
    #[serde(default)]
    deciders: Vec<String>,
    rule: XRule,
}

/// A rights rule of a cube (security step 4b): whose, which cells (per position, the elements
/// covered), the positions it varies over, and the rule giving the right's code.
pub struct RightsRule {
    pub role: String,
    pub slice: Vec<(usize, Vec<bool>)>,
    pub depends: Vec<usize>,
    pub deciders: Vec<String>,
    pub rule: Rule,
}

#[derive(Deserialize)]
struct XRule {
    name: String,
    level: String,
    materialise: bool,
    rank: usize,
    target: Vec<(usize, Vec<u32>)>,
    refs: Vec<XRef>,
    drivers: Vec<usize>,
    expr: XExpr,
    #[serde(default)]
    stet_ref: Option<usize>,
}

#[derive(Deserialize)]
struct XRef {
    cube: usize,
    same_cube: bool,
    overrides: Vec<(usize, u32)>,
    shared: Vec<(usize, usize)>,
    #[serde(default)]
    held: u8,
    /// 4b.3a: (position in the read cube, a reference or parent()).
    #[serde(default)]
    lookups: Vec<(usize, XExpr)>,
    #[serde(default)]
    attr: bool,
}

#[derive(Deserialize)]
#[serde(tag = "t", rename_all = "lowercase")]
enum XExpr {
    Parent { p: usize, of: Vec<(u32, u32)>, #[serde(default)] f: Option<String>, #[serde(default)] n: Option<u32> },
    Lookup { x: Box<XExpr>, p: usize },
    #[serde(rename = "text_is")]
    TextIs { i: usize, v: String, neg: bool },
    Date { i: usize, explicit: bool },
    Leaves { f: String, i: usize, p: Option<usize> },
    Num { v: String },
    Ref { i: usize },
    Bin { op: String, l: Box<XExpr>, r: Box<XExpr> },
    Neg { x: Box<XExpr> },
    Call { f: String, a: Vec<XExpr> },
    Elem { p: usize, e: Option<u32> },
    Stet {},
}

#[derive(Deserialize)]
struct XView {
    name: String,
    levels: Vec<XLevel>,
}

#[derive(Deserialize)]
struct XLevel {
    kind: String,
    hierarchy: Option<String>,
    depth: Option<u16>,
}

// ----- runtime model -----------------------------------------------------------------------
/// A cell type. Text cells hold input only, in the text store (`crate::text`); on every
/// numeric path they count as float (no stored number, never consolidated), so `float` is set
/// for text too and only the API and storage look at `text`.
#[derive(Clone, Copy, Debug, PartialEq)]
pub struct NType {
    pub float: bool,
    pub text: bool,
    pub scale: u32,
}

pub const DEFAULT_TYPE: NType = NType { float: false, text: false, scale: 2 };

impl XType {
    fn ntype(&self) -> NType {
        NType { float: self.kind == "float" || self.kind == "text", text: self.kind == "text", scale: self.scale }
    }
}

/// Values are never stored below this scale, so measures at 0 or 1 places sit with the usual
/// 2-place amounts and only measures with more places make totals and views mix scales.
pub const MIN_STORE_SCALE: u32 = 2;

impl NType {
    /// The scale a fixed-point value of this type is stored at.
    #[inline]
    pub fn store_scale(self) -> u32 {
        self.scale.max(MIN_STORE_SCALE)
    }
}

/// One tree-shaped hierarchy an element belongs to: its depth and its ancestors (parent first)
/// with the cumulative weight from the element to each ancestor. Only hierarchies whose outline
/// is a tree with integer weights get paths (they are what precomputed views aggregate by).
pub struct HPath {
    pub h: u16,
    pub depth: u16,
    pub up: Vec<(u32, i32)>,
}

pub struct Dim {
    pub name: String,
    pub names: Vec<String>,
    pub is_leaf: Vec<bool>,
    pub ntype: Vec<Option<NType>>,
    pub leaves: Vec<u32>,
    /// 8b: deleted elements (no children, so in `leaves`, which sums and weight tables rely on);
    /// a rule's fan leaves them out (Dec 21).
    pub deleted: Vec<bool>,
    pub hier_names: Vec<String>,
    pub roots: Vec<u32>,
    pub paths: Vec<Vec<HPath>>,
    /// Per element: (child, exact weight), in definition order. A child can have many parents.
    pub children: Vec<Vec<(u32, Q)>>,
    /// Elements in an order where every parent comes before its children.
    topo: Vec<u32>,
    /// Position of each element in `topo`.
    topo_pos: Vec<u32>,
    /// Per element: the fixed-point scales of typed leaves under it with a non-zero weight (bit
    /// s set for scale s), and whether any untyped leaf sits under it with a non-zero weight.
    /// Float leaves never consolidate, so they count as neither.
    pub under_scales: Vec<(u32, bool)>,
    /// Dec 25: known that no two elements, deleted ones included, share a normalised name, so
    /// an element's id by name is its id (structure::Move::new's quick way). False: not known.
    pub distinct: bool,
    weight_cache: Mutex<FxHashMap<u32, Arc<WTable>>>,
    leaf_cache: Mutex<FxHashMap<u32, Arc<LeafWeights>>>,
    /// The totals whose tables are cached, oldest first: the cache keeps at most
    /// `TABLE_CACHE_BYTES` of tables (each is 5 bytes per element), dropping the oldest.
    cache_order: Mutex<std::collections::VecDeque<u32>>,
    /// Per element: 0 for a leaf, a total one more than its highest child (functions.py _level).
    levels: std::sync::OnceLock<Vec<u32>>,
}

/// At most this much of a dimension's totals' weight tables stays cached (the oldest go first),
/// and never fewer than MIN_TABLES_CACHED tables.
const TABLE_CACHE_BYTES: usize = 256 << 20;
const MIN_TABLES_CACHED: usize = 16;

/// The effective weight of every element under one element g (the sum over all paths of the
/// product of the weights), as integer numerators over one common denominator, and which
/// elements sit under g at all (any weight, zero included).
pub struct WTable {
    pub num: Vec<i32>,
    pub den: i64,
    pub under: Vec<bool>,
}

/// Weights of the leaves under an element, for scans of the leaf store.
pub struct LeafWeights {
    pub table: Arc<WTable>,
    /// Every leaf weighs 1 over a denominator of 1 (a plain sum).
    pub all_ones: bool,
    /// Leaves with a non-zero weight, ascending.
    pub nonzero: Vec<u32>,
}

impl Dim {
    /// Elements in an order where every parent comes before its children.
    pub fn topo(&self) -> &[u32] {
        &self.topo
    }

    pub fn n(&self) -> usize {
        self.names.len()
    }

    /// Dec 9 (a reorder without a rebuild): `child` of `parent` moved to just before `before`
    /// (None: last), as the compiler orders children from the document. Weights, paths, leaves
    /// and levels do not depend on the order; the parent-before-child order is worked out again
    /// as `build_dim` works it out. False if `child` is not under `parent`.
    pub fn reorder(&mut self, parent: u32, child: u32, before: Option<u32>) -> bool {
        let row = &mut self.children[parent as usize];
        let Some(at) = row.iter().position(|c| c.0 == child) else { return false };
        let item = row.remove(at);
        let to = before.and_then(|b| row.iter().position(|c| c.0 == b)).unwrap_or(row.len());
        row.insert(to, item);
        if let Some((topo, pos)) = topo_order(&self.children) {
            self.topo = topo;
            self.topo_pos = pos;
        }
        true
    }

    /// What the runtime dimension holds, estimated from lengths and capacities (resources.rs):
    /// names, flags, types, outlines, children, and the weight tables cached for its totals.
    pub fn estimated_bytes(&self) -> usize {
        use crate::resources::{str_bytes, vec_bytes};
        let names: usize = vec_bytes(&self.names) + self.names.iter().map(|s| str_bytes(s)).sum::<usize>();
        let paths: usize = vec_bytes(&self.paths) + self.paths.iter().map(vec_bytes).sum::<usize>();
        let children: usize = vec_bytes(&self.children) + self.children.iter().map(vec_bytes).sum::<usize>();
        let flat = vec_bytes(&self.is_leaf) + vec_bytes(&self.deleted) + vec_bytes(&self.ntype) + vec_bytes(&self.leaves) + vec_bytes(&self.roots)
            + vec_bytes(&self.topo) + vec_bytes(&self.topo_pos) + vec_bytes(&self.under_scales)
            + self.levels.get().map_or(0, vec_bytes);
        let tables: usize = self.weight_cache.try_lock().map_or(0, |c| c.values().map(|t| vec_bytes(&t.num) + vec_bytes(&t.under) + 48).sum());
        let leaf_tables: usize = self.leaf_cache.try_lock().map_or(0, |c| c.values().map(|l| vec_bytes(&l.nonzero) + 48).sum());
        names + paths + children + flat + tables + leaf_tables
    }

    pub fn find(&self, name: &str) -> Option<u32> {
        self.names.iter().position(|n| n.eq_ignore_ascii_case(name)).map(|i| i as u32)
    }

    pub fn hier(&self, name: &str) -> Option<u16> {
        self.hier_names.iter().position(|n| n == name).map(|i| i as u16)
    }

    /// x is g, or x sits below g (any weight, zero included).
    pub fn is_under(&self, x: u32, g: u32) -> bool {
        x == g || (!self.is_leaf[g as usize] && self.weight_table(g).under[x as usize])
    }

    /// The element's level (4b.2b level()): children come after their parents in `topo`.
    pub fn level(&self, e: u32) -> u32 {
        self.levels.get_or_init(|| {
            let mut out = vec![0u32; self.n()];
            for &x in self.topo.iter().rev() {
                out[x as usize] = self.children[x as usize].iter().map(|&(c, _)| out[c as usize] + 1).max().unwrap_or(0);
            }
            out
        })[e as usize]
    }

    /// Effective weights of every element under g. Cached per element.
    pub fn weight_table(&self, g: u32) -> Arc<WTable> {
        // A leaf weighs 1 under itself and nothing else does: built on the spot, never cached
        // (a read at every customer cached one table per customer, each as long as the
        // dimension: 0.5 GB at 10,000 customers, scale test Nov 27).
        if self.is_leaf[g as usize] {
            return Arc::new(self.leaf_table(g));
        }
        if let Some(t) = self.weight_cache.lock().unwrap().get(&g) {
            return t.clone();
        }
        let arc = Arc::new(self.compute_weights(g));
        let mut cache = self.weight_cache.lock().unwrap();
        if cache.insert(g, arc.clone()).is_none() {
            let mut order = self.cache_order.lock().unwrap();
            order.push_back(g);
            let keep = (TABLE_CACHE_BYTES / (5 * self.n()).max(1)).max(MIN_TABLES_CACHED);
            while order.len() > keep {
                let old = order.pop_front().unwrap();
                cache.remove(&old);
                self.leaf_cache.lock().unwrap().remove(&old);
            }
        }
        arc
    }

    /// The weight table of leaf g: 1 for itself, 0 for every other element.
    fn leaf_table(&self, g: u32) -> WTable {
        let mut num = vec![0i32; self.n()];
        let mut under = vec![false; self.n()];
        num[g as usize] = 1;
        under[g as usize] = true;
        WTable { num, den: 1, under }
    }

    /// Push weights down from g in parent-before-child order, so every path is counted once.
    fn compute_weights(&self, g: u32) -> WTable {
        let n = self.n();
        let mut w: Vec<Option<Q>> = vec![None; n];
        w[g as usize] = Some(Q::new(1, 1));
        for &x in &self.topo[self.topo_pos[g as usize] as usize..] {
            let Some(wx) = w[x as usize] else { continue };
            for &(c, cw) in &self.children[x as usize] {
                let add = wx.try_mul(cw).expect("weight overflow");
                let slot = &mut w[c as usize];
                *slot = Some(match *slot {
                    None => add,
                    Some(prev) => prev.try_add(add).expect("weight overflow"),
                });
            }
        }
        let mut den: i128 = 1;
        for q in w.iter().flatten() {
            if !q.is_zero() {
                den = lcm(den, q.d);
            }
        }
        let fit = |v: i128| -> i32 {
            i32::try_from(v).unwrap_or_else(|_| panic!("the weights under '{}' in '{}' are too fine to sum exactly", self.names[g as usize], self.name))
        };
        let num = w.iter().map(|q| q.map_or(0, |q| fit(q.n * (den / q.d)))).collect();
        let under = w.iter().map(|q| q.is_some()).collect();
        WTable { num, den: i64::try_from(den).expect("weight denominator overflow"), under }
    }

    /// Dec 11: the weights under g as `compute_weights` gives them, from g's own subtree only:
    /// (element, numerator) for every element with a weight other than zero, and the common
    /// denominator. A grid of totals took one table as long as the dimension per row (1,000
    /// rows over 250,000 items: 2.4 s at 3M cells, nearly all of a 1,000 x 12 read).
    pub fn weights_under(&self, g: u32) -> (Vec<(u32, i32)>, i64) {
        if self.is_leaf[g as usize] {
            return (vec![(g, 1)], 1);
        }
        let mut nodes = vec![g];
        let mut seen: rustc_hash::FxHashSet<u32> = [g].into_iter().collect();
        let mut i = 0;
        while i < nodes.len() {
            let x = nodes[i];
            i += 1;
            for &(c, _) in &self.children[x as usize] {
                if seen.insert(c) {
                    nodes.push(c);
                }
            }
        }
        nodes.sort_unstable_by_key(|&x| self.topo_pos[x as usize]);
        let mut w: FxHashMap<u32, Q> = FxHashMap::default();
        w.insert(g, Q::new(1, 1));
        for &x in &nodes {
            let Some(wx) = w.get(&x).copied() else { continue };
            for &(c, cw) in &self.children[x as usize] {
                let add = wx.try_mul(cw).expect("weight overflow");
                let next = match w.get(&c) {
                    None => add,
                    Some(prev) => prev.try_add(add).expect("weight overflow"),
                };
                w.insert(c, next);
            }
        }
        let mut den: i128 = 1;
        for q in w.values() {
            if !q.is_zero() {
                den = lcm(den, q.d);
            }
        }
        let mut out: Vec<(u32, i32)> = w.iter().filter(|(_, q)| !q.is_zero()).map(|(&x, q)| {
            (x, i32::try_from(q.n * (den / q.d)).unwrap_or_else(|_| panic!("the weights under '{}' in '{}' are too fine to sum exactly", self.names[g as usize], self.name)))
        }).collect();
        out.sort_unstable();
        (out, i64::try_from(den).expect("weight denominator overflow"))
    }

    /// Leaf weights under g, cached per element.
    pub fn leaf_weights(&self, g: u32) -> Arc<LeafWeights> {
        if self.is_leaf[g as usize] {
            return Arc::new(LeafWeights { table: self.weight_table(g), all_ones: self.leaves.len() == 1, nonzero: vec![g] });
        }
        if let Some(t) = self.leaf_cache.lock().unwrap().get(&g) {
            return t.clone();
        }
        let table = self.weight_table(g);
        let nonzero: Vec<u32> = self.leaves.iter().copied().filter(|&x| table.num[x as usize] != 0).collect();
        let all_ones = table.den == 1 && self.leaves.iter().all(|&x| table.num[x as usize] == 1);
        let arc = Arc::new(LeafWeights { table, all_ones, nonzero });
        self.leaf_cache.lock().unwrap().insert(g, arc.clone());
        arc
    }

    /// `leaf_weights(g)` when g's weight table is already cached, without building one: a total's
    /// read caches its tables first, and a total over most of a large dimension should not walk
    /// its subtree again for the scan estimate (Dec 26: 0.37 s a grand total at 1M items).
    pub fn cached_leaf_weights(&self, g: u32) -> Option<Arc<LeafWeights>> {
        if self.is_leaf[g as usize] {
            return None;
        }
        if let Some(t) = self.leaf_cache.lock().unwrap().get(&g) {
            return Some(t.clone());
        }
        if !self.weight_cache.lock().unwrap().contains_key(&g) {
            return None;
        }
        Some(self.leaf_weights(g))
    }

    /// The view level a consolidated element sits at: its depth in the first tree-shaped
    /// hierarchy that holds it, or None if no tree-shaped hierarchy does.
    pub fn tree_level(&self, e: u32) -> Option<(u16, u16)> {
        self.paths[e as usize].first().map(|p| (p.h, p.depth))
    }

    /// Whether hierarchy h is a tree with integer weights (it can carry views).
    pub fn is_tree(&self, h: u16) -> bool {
        self.paths[self.roots[h as usize] as usize].iter().any(|p| p.h == h)
    }

    pub fn depth_in(&self, x: u32, h: u16) -> Option<u16> {
        self.paths[x as usize].iter().find(|p| p.h == h).map(|p| p.depth)
    }

    /// The element representing leaf x at depth `level` of hierarchy h, with x's weight under it.
    /// Leaves shallower than the level represent themselves (ragged hierarchies).
    pub fn at_depth(&self, x: u32, h: u16, level: u16) -> Option<(u32, i32)> {
        let p = self.paths[x as usize].iter().find(|p| p.h == h)?;
        if p.depth <= level {
            return Some((x, 1));
        }
        let idx = (p.depth - 1 - level) as usize;
        Some(p.up[idx])
    }
}

pub use crate::functions::Func;
use crate::functions::Existence;

pub enum Expr {
    /// A number and its text as explain_cell's formula shows it (Python's str(Decimal)).
    Num(Q, String),
    Ref(usize),
    Bin(char, Box<Expr>, Box<Expr>),
    Neg(Box<Expr>),
    Call(Func, Vec<Expr>),
    /// An element as a value (4b.2b): the cell's own at position p (None) or a named one.
    Elem(usize, Option<u32>),
    /// stet (4b.2c): the rule does not calculate the cell; it holds an input (`Rule::stet_ref`).
    Stet,
    /// parent(Dim) (4b.3a): the parent of the cell's element at position p, per element
    /// (NO_ELEMENT: a root).
    Parent(usize, Vec<u32>, Option<(String, u32)>),
    /// A text read (the expression, a reference) as an element of position p of the rule's cube.
    Lookup(Box<Expr>, usize),
    /// A text read (reference i) compared with a quoted text, as names compare; negated for <>.
    TextIs(usize, String, bool),
    /// A text read (reference i) as a date's day number (4b.3); written date(...) or not.
    Date(usize, bool),
    /// avgleaves / countleaves / lastleaf (reference i; lastleaf's dimension position): the
    /// stored leaves under the cell the reference points at. Rules for totals only.
    Leaves(LeafFn, usize, Option<usize>),
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum LeafFn {
    Avg,
    Count,
    Last,
}

/// No element: a root's parent, a text that names none (4b.3a).
pub const NO_ELEMENT: u32 = u32::MAX;

impl Expr {
    /// Every function call in the expression, outer before inner.
    pub fn each_call(&self, f: &mut dyn FnMut(Func)) {
        match self {
            Expr::Num(..) | Expr::Ref(_) | Expr::Elem(..) | Expr::Stet | Expr::Parent(..) | Expr::TextIs(..) | Expr::Date(..) | Expr::Leaves(..) => {}
            Expr::Lookup(x, _) => x.each_call(f),
            Expr::Bin(_, l, r) => {
                l.each_call(f);
                r.each_call(f);
            }
            Expr::Neg(x) => x.each_call(f),
            Expr::Call(g, a) => {
                f(*g);
                a.iter().for_each(|x| x.each_call(f));
            }
        }
    }
}

pub struct RefDef {
    pub cube: usize,
    pub same_cube: bool,
    pub overrides: Vec<(usize, u32)>,
    pub shared: Vec<(usize, usize)>, // (ref cube pos, rule cube pos)
    /// input([X]) (4b.2c): 0 an ordinary reference; 1 input of this cube's cell, 2 of another
    /// cube's (`cube` is then the companion holding the inputs under its rules that stet).
    pub held: u8,
    /// Lookups (4b.3a): positions of the read cube given per cell by a text read or parent();
    /// `cell` leaves them for the engine to fill (Engine::ref_cell).
    pub lookups: Vec<(usize, Expr)>,
    /// Read as text (a lookup's reference, or a text comparison's), not as a number.
    pub text: bool,
    /// Written attr(Dim, "Attribute") (explain shows it so).
    pub attr: bool,
}

impl RefDef {
    /// The cell this reference reads from a rule cell at `coord` (as `IncrementalEngine._ref_target`),
    /// lookup positions not filled in.
    pub fn cell(&self, ndims: usize, coord: &[u32]) -> Vec<u32> {
        let mut t = if self.same_cube { coord.to_vec() } else { vec![0u32; ndims] };
        if !self.same_cube {
            for &(rp, mp) in &self.shared {
                t[rp] = coord[mp];
            }
        }
        for &(p, e) in &self.overrides {
            t[p] = e;
        }
        t
    }
}

/// When a leaf rule cell exists (the reference's condition_tree). A product needs every factor,
/// a sum, min or max any term, and safe_div its numerator. At each node only the parts with the
/// strongest kind of reference count (stage plan 4b.0): same-cube references, else references
/// to other cubes; constants never count. So `[X] - 1` and `[X] * FX![Rate]` exist where `[X]`
/// is non-empty, and `Attr![FTE] * Assignment![Flag]` where both are. A rule of constants alone
/// gets `And([])`, which always holds: it covers its target. A rule cell is tracked (fed)
/// exactly when its condition holds.
pub enum Cond {
    Atom(usize),
    And(Vec<Cond>),
    Or(Vec<Cond>),
}

impl Cond {
    fn atoms(&self, out: &mut Vec<usize>) {
        match self {
            Cond::Atom(i) => out.push(*i),
            Cond::And(v) | Cond::Or(v) => v.iter().for_each(|c| c.atoms(out)),
        }
    }

    /// Does reference `fi` appear in the condition?
    pub fn has(&self, fi: usize) -> bool {
        match self {
            Cond::Atom(i) => *i == fi,
            Cond::And(v) | Cond::Or(v) => v.iter().any(|c| c.has(fi)),
        }
    }

    /// Can the condition only start to hold, after reference `fi` changes, where some other part
    /// already holds? True when every path to `fi` passes an AND with a part without it.
    pub fn bounded_without(&self, fi: usize) -> bool {
        match self {
            Cond::Atom(i) => *i != fi,
            Cond::Or(v) => v.iter().filter(|c| c.has(fi)).all(|c| c.bounded_without(fi)),
            Cond::And(v) => v.iter().any(|c| !c.has(fi)) || v.iter().filter(|c| c.has(fi)).all(|c| c.bounded_without(fi)),
        }
    }

    /// A rule of constants alone: the condition holds on every cell of the target.
    pub fn everywhere(&self) -> bool {
        matches!(self, Cond::And(v) if v.is_empty())
    }
}

const SAME_CUBE: u8 = 2;
const OTHER_CUBE: u8 = 1;

/// The condition with its strength, or None when the expression has no reference (constants).
/// `exact` turns false when a sum, min or max drops terms that do not count: only then can the
/// expression be non-zero where its condition does not hold (`[X] - 1`, `[X] + FX![Rate]`).
fn build_cond(e: &Expr, refs: &[RefDef], exact: &mut bool) -> Option<(u8, Cond)> {
    match e {
        // stet: the cell holds an input there, which drives it (`Rule::stet_ref` is an atom).
        Expr::Num(..) | Expr::Elem(..) | Expr::Stet | Expr::Parent(..) | Expr::Leaves(..) => None,
        Expr::Lookup(x, _) => build_cond(x, refs, exact),
        Expr::Date(i, _) => build_cond(&Expr::Ref(*i), refs, exact),
        Expr::TextIs(i, _, negate) => {
            if *negate {
                *exact = false; // an empty text differs from any name: 1 where the read is empty
            }
            build_cond(&Expr::Ref(*i), refs, exact)
        }
        Expr::Ref(i) => {
            let strength = if refs[*i].same_cube { SAME_CUBE } else { OTHER_CUBE };
            // A reference with lookups (4b.3a) needs its lookups' text as well as its own cell.
            let mut inner: Vec<Cond> = refs[*i].lookups.iter().filter_map(|l| build_cond(&l.1, refs, exact)).map(|c| c.1).collect();
            if inner.is_empty() {
                return Some((strength, Cond::Atom(*i)));
            }
            inner.push(Cond::Atom(*i));
            Some((strength, Cond::And(inner)))
        }
        Expr::Neg(x) => build_cond(x, refs, exact),
        Expr::Call(f, a) => {
            let spec = f.spec();
            if !spec.keeps_zero {
                // not, isempty, comparisons, ^: non-zero where every argument is zero, so a
                // non-zero result no longer proves the condition holds.
                *exact = false;
            }
            match spec.existence {
                Existence::First => build_cond(&a[0], refs, exact),
                Existence::Never => None,
                Existence::Branches => {
                    let parts = a[1..].iter().map(|x| build_cond(x, refs, exact)).collect();
                    combine(false, parts, exact).or_else(|| {
                        // if(condition, 1, 0): no branch reads a cell, so the condition decides.
                        *exact = false;
                        build_cond(&a[0], refs, exact)
                    })
                }
                Existence::Any | Existence::All => {
                    let parts = a.iter().map(|x| build_cond(x, refs, exact)).collect();
                    combine(spec.existence == Existence::All, parts, exact)
                }
            }
        }
        Expr::Bin(op, l, r) => {
            let parts = vec![build_cond(l, refs, exact), build_cond(r, refs, exact)];
            combine(*op == '*', parts, exact)
        }
    }
}

/// The parts with the strongest kind of reference, all of them (a product) or any (a sum, min, max).
fn combine(all: bool, parts: Vec<Option<(u8, Cond)>>, exact: &mut bool) -> Option<(u8, Cond)> {
    let n = parts.len();
    let strongest = parts.iter().flatten().map(|p| p.0).max()?;
    let mut kept: Vec<Cond> = parts.into_iter().flatten().filter(|p| p.0 == strongest).map(|p| p.1).collect();
    if !all && kept.len() < n {
        *exact = false;
    }
    Some((strongest, if kept.len() == 1 { kept.pop().unwrap() } else if all { Cond::And(kept) } else { Cond::Or(kept) }))
}

pub struct Rule {
    pub name: String,
    /// The rule calculates leaf cells (leaf_only, all_levels) and cells with a consolidated
    /// element (all_levels, totals_only).
    pub leaves: bool,
    pub totals: bool,
    pub materialise: bool,
    pub rank: usize,
    pub target: Vec<Option<Vec<bool>>>,
    pub fan: Vec<Vec<u32>>, // leaf elements each position may take within the target
    pub refs: Vec<RefDef>,
    pub cond: Cond,
    /// The expression is zero wherever `cond` does not hold, so a non-zero result proves it holds.
    pub exact: bool,
    /// Evaluate on the reference's 50-digit decimals, never exact fractions: the expression has a
    /// function that jumps (a comparison, if, round) and one that rounds (a division, a negative
    /// power), so the exact value could fall on the other side of a jump (`[A] / 3 * 3 = [A]`).
    pub dec_only: bool,
    pub atom: Vec<bool>, // per reference: does it appear in the feeding condition
    pub expr: Expr,
    /// A rule with stet (4b.2c): the reference to its own cell in the cube's input companion,
    /// where the inputs under it are held. A held input keeps the cell tracked (an atom).
    pub stet_ref: Option<usize>,
    /// Per reference: is it one of the compiler's chosen drivers (rules.py tree_drivers: an AND's
    /// cheapest part, every part of an OR, and the held input)? Their fans are bounded by
    /// max_rule_fan_cells. The other atoms of the condition can still make a cell exist, but only
    /// where the rest of their AND holds, so the scheduler finds those cells from it.
    pub chosen: Vec<bool>,
}

impl Rule {
    pub fn matches(&self, coord: &[u32], is_leaf: bool) -> bool {
        if if is_leaf { !self.leaves } else { !self.totals } {
            return false;
        }
        self.target.iter().enumerate().all(|(p, t)| match t {
            Some(bits) => bits[coord[p] as usize],
            None => true,
        })
    }
}

#[derive(Clone, Debug, PartialEq, Eq, Hash)]
pub enum Level {
    Leaf,
    Depth(u16, u16),
}

pub struct ViewDef {
    pub name: String,
    pub levels: Vec<Level>,
}

pub struct Cube {
    pub name: String,
    /// An attribute cube (the attributes of a dimension): every element is its own cell there,
    /// totals included, and nothing is summed.
    pub attribute: bool,
    /// An input companion (4b.2c): the inputs under cube `held_of`'s rule cells that stet.
    pub held_of: Option<usize>,
    /// This cube's input companion, when its rules stet.
    pub held: Option<usize>,
    pub dims: Vec<usize>,
    pub type_dims: Vec<usize>,
    /// The type of cells no type-dimension element types (always fixed).
    pub default_type: NType,
    pub scale: u32,
    pub rules: Vec<Rule>,
    pub views: Vec<ViewDef>,
    /// Where the cube put its cells when a dimension was added to it (restructure_cube add,
    /// Dec 6): (position, element id). Cells move by it between a model with the dimension
    /// and one without (structure::Move), in both directions.
    pub added_at: Vec<(usize, u32)>,
    /// Where the cube kept its cells when a dimension was removed from it (restructure_cube
    /// remove, Dec 7): (dimension name normalised, element name). Cells move by it between a
    /// model without the dimension and one with it (structure::Move), as by added_at.
    pub removed_at: Vec<(String, String)>,
    /// Security step 4b: rights rules, evaluated as rules rules.len() + k (`Model::rule`).
    pub rights: Vec<RightsRule>,
    /// Which rules can match a cell: per position, per element, a bit set over rules; plus the
    /// rules that also apply to totals. `winning` intersects these instead of trying every rule.
    pub rule_index: RuleIndex,
}

pub struct RuleIndex {
    words: usize,
    by_elem: Vec<Vec<Vec<u64>>>,
    leaves: Vec<u64>,
    totals: Vec<u64>,
}

impl RuleIndex {
    fn build(rules: &[Rule], sizes: &[usize]) -> RuleIndex {
        let words = rules.len().div_ceil(64).max(1);
        let mut by_elem: Vec<Vec<Vec<u64>>> = sizes.iter().map(|&n| vec![vec![0u64; words]; n]).collect();
        let (mut leaves, mut totals) = (vec![0u64; words], vec![0u64; words]);
        for (ri, r) in rules.iter().enumerate() {
            let (w, bit) = (ri / 64, 1u64 << (ri % 64));
            if r.leaves {
                leaves[w] |= bit;
            }
            if r.totals {
                totals[w] |= bit;
            }
            for (p, t) in r.target.iter().enumerate() {
                for e in 0..sizes[p] {
                    if t.as_ref().map_or(true, |b| b[e]) {
                        by_elem[p][e][w] |= bit;
                    }
                }
            }
        }
        RuleIndex { words, by_elem, leaves, totals }
    }

    /// The first rule (in rule order) whose target holds the cell, at its level.
    #[inline]
    pub fn first(&self, coord: &[u32], is_leaf: bool) -> Option<usize> {
        for w in 0..self.words {
            let mut acc = if is_leaf { self.leaves[w] } else { self.totals[w] };
            for (p, &e) in coord.iter().enumerate() {
                acc &= self.by_elem[p][e as usize][w];
                if acc == 0 {
                    break;
                }
            }
            if acc != 0 {
                return Some(w * 64 + acc.trailing_zeros() as usize);
            }
        }
        None
    }
}

pub struct Model {
    pub dims: Vec<Dim>,
    pub cubes: Vec<Cube>,
    /// 8b.1: the renames that give this model's names, counted from the server's first
    /// structure (renames.rs Translate); empty for a model as loaded.
    pub renames: crate::renames::Renames,
    /// Dec 6: the committed reshapes of cubes (structure::Reshape), for reading what was written
    /// in an older shape; empty for a model as loaded.
    pub reshapes: std::sync::Arc<Vec<crate::structure::Reshape>>,
}

impl Model {
    /// A cube's rule by index; past the cube's own rules, its rights rules (security step 4b).
    #[inline]
    pub fn rule(&self, c: usize, ri: usize) -> &Rule {
        let cube = &self.cubes[c];
        if ri < cube.rules.len() { &cube.rules[ri] } else { &cube.rights[ri - cube.rules.len()].rule }
    }

    /// Dec 9: a reorder within one parent (`Dim::reorder`), by names; false if a name is not found.
    pub fn reorder(&mut self, dim: &str, parent: &str, child: &str, before: Option<&str>) -> bool {
        let key = crate::meta::normalise(dim);
        let Some(d) = self.dims.iter().position(|x| crate::meta::normalise(&x.name) == key) else { return false };
        let find = |n: &str| {
            let k = crate::meta::normalise(n);
            self.dims[d].names.iter().position(|x| crate::meta::normalise(x) == k).map(|i| i as u32)
        };
        let (Some(p), Some(c)) = (find(parent), find(child)) else { return false };
        let b = match before {
            Some(n) => match find(n) {
                Some(b) => Some(b),
                None => return false,
            },
            None => None,
        };
        self.dims[d].reorder(p, c, b)
    }

    /// Dec 10: whether any rule finds an element of global dimension `d` by a name read from a
    /// cell (a text, or a whole number's digits: Engine::lookup_eid), so that renaming one of its
    /// elements can change what the rule reads. parent() lookups go by the hierarchy, not names.
    pub fn looks_up(&self, d: usize) -> bool {
        let mut dims = vec![false; self.dims.len()];
        dims[d] = true;
        self.cubes.iter().enumerate().any(|(ci, c)| c.rules.iter().any(|r| self.rule_looks_up(ci, r, &dims)))
    }

    /// Whether rule `r` of cube `ci` finds an element by name (as `looks_up`) in a dimension
    /// `dims` marks.
    pub fn rule_looks_up(&self, ci: usize, r: &Rule, dims: &[bool]) -> bool {
        fn has(e: &Expr, cube: &[usize], dims: &[bool]) -> bool {
            match e {
                Expr::Lookup(x, p) => (matches!(**x, Expr::Ref(_)) && dims[cube[*p]]) || has(x, cube, dims),
                Expr::Bin(_, l, r) => has(l, cube, dims) || has(r, cube, dims),
                Expr::Neg(x) => has(x, cube, dims),
                Expr::Call(_, a) => a.iter().any(|x| has(x, cube, dims)),
                _ => false,
            }
        }
        has(&r.expr, &self.cubes[ci].dims, dims) || r.refs.iter().any(|rf| rf.lookups.iter().any(|(p, node)| {
            matches!(node, Expr::Ref(_)) && dims[self.cubes[rf.cube].dims[*p]]
        }))
    }

    /// Dec 9: whether any rule reads the last leaf under a total (lastleaf): the one rule whose
    /// values depend on the order of children, so a reorder there takes the rebuild.
    pub fn reads_last_leaf(&self) -> bool {
        fn has(e: &Expr) -> bool {
            match e {
                Expr::Leaves(LeafFn::Last, ..) => true,
                Expr::Bin(_, l, r) => has(l) || has(r),
                Expr::Neg(x) | Expr::Lookup(x, _) => has(x),
                Expr::Call(_, a) => a.iter().any(has),
                _ => false,
            }
        }
        self.cubes.iter().any(|c| c.rules.iter().any(|r| has(&r.expr)))
    }

    /// 8b.1: the name a cube's data files (.bin, .text) carry on disk: its name as of the model
    /// document they were written with (renames since then translated back).
    pub fn file_stem(&self, ci: usize) -> String {
        let stem = self.renames.cube(&self.cubes[ci].name, true);
        if self.renames.is_empty() {
            return stem;
        }
        // A cube made under a renamed cube's old name goes back to that name too (Dec 4): the
        // first cube with the name keeps the file (the renamed one, made earlier); a later one
        // gets its own, by its id, rather than reading or overwriting the other's.
        let first = (0..self.cubes.len()).find(|&o| crate::meta::normalise(&self.renames.cube(&self.cubes[o].name, true)) == crate::meta::normalise(&stem));
        if first == Some(ci) { stem } else { format!("{stem}~{ci}") }
    }

    pub fn dim(&self, cube: usize, pos: usize) -> &Dim {
        &self.dims[self.cubes[cube].dims[pos]]
    }

    pub fn ndims(&self, cube: usize) -> usize {
        self.cubes[cube].dims.len()
    }

    pub fn cube_index(&self, name: &str) -> Option<usize> {
        self.cubes.iter().position(|c| c.name.eq_ignore_ascii_case(name))
    }

    pub fn is_leaf_coord(&self, cube: usize, coord: &[u32]) -> bool {
        if self.cubes[cube].attribute {
            return true;
        }
        coord.iter().enumerate().all(|(p, &e)| self.dim(cube, p).is_leaf[e as usize])
    }

    pub fn cell_type(&self, cube: usize, coord: &[u32]) -> NType {
        for &p in &self.cubes[cube].type_dims {
            if let Some(t) = self.dim(cube, p).ntype[coord[p] as usize] {
                return t;
            }
        }
        self.cubes[cube].default_type
    }

    /// The scale a leaf cell's value is stored at: its own type's scale, but at least
    /// MIN_STORE_SCALE. Float cells (rule results only) keep the cube's scale.
    #[inline]
    pub fn store_scale(&self, cube: usize, coord: &[u32]) -> u32 {
        let t = self.cell_type(cube, coord);
        if t.float {
            self.cubes[cube].scale
        } else {
            t.store_scale()
        }
    }

    /// The scales of the leaf cells a total can sum, as a bit set (bit s for scale s). A cell's
    /// type comes from the first type dimension whose element is typed, so later type
    /// dimensions only count for leaves left untyped by earlier ones.
    pub fn total_scales(&self, cube: usize, g: &[u32]) -> u32 {
        let mut mask = 0;
        for &p in &self.cubes[cube].type_dims {
            let (m, untyped) = self.dim(cube, p).under_scales[g[p] as usize];
            mask |= m;
            if !untyped {
                return mask;
            }
        }
        mask | (1 << self.cubes[cube].default_type.store_scale())
    }

    /// For a total that mixes scales: one entry per group of leaves sharing a scale, with the
    /// type-dimension restriction that selects the group (`Some(s)`: leaves typed at scale s,
    /// `None`: untyped leaves).
    pub fn scale_groups(&self, cube: usize, g: &[u32]) -> Vec<(u32, Vec<(usize, Option<u32>)>)> {
        let mut groups = Vec::new();
        let mut prefix: Vec<(usize, Option<u32>)> = Vec::new();
        for &p in &self.cubes[cube].type_dims {
            let (m, untyped) = self.dim(cube, p).under_scales[g[p] as usize];
            for s in 0..32 {
                if m & (1 << s) != 0 {
                    let mut r = prefix.clone();
                    r.push((p, Some(s)));
                    groups.push((s, r));
                }
            }
            if !untyped {
                return groups;
            }
            prefix.push((p, None));
        }
        groups.push((self.cubes[cube].default_type.store_scale(), prefix));
        groups
    }

    pub fn winning(&self, cube: usize, coord: &[u32], is_leaf: bool) -> Option<usize> {
        let c = &self.cubes[cube];
        if c.rules.is_empty() {
            return None;
        }
        let found = c.rule_index.first(coord, is_leaf);
        debug_assert_eq!(found, c.rules.iter().position(|r| r.matches(coord, is_leaf)));
        found
    }

    pub fn names(&self, cube: usize, coord: &[u32]) -> String {
        coord.iter().enumerate().map(|(p, &e)| self.dim(cube, p).names[e as usize].clone()).collect::<Vec<_>>().join(" | ")
    }

    pub fn load(path: &std::path::Path) -> Result<Model, String> {
        let text = std::fs::read_to_string(path).map_err(|e| format!("{}: {}", path.display(), e))?;
        Model::from_text(&text)
    }

    /// A model from the text of an engine model.json.
    pub fn from_text(text: &str) -> Result<Model, String> {
        let x: XModel = serde_json::from_str(text).map_err(|e| format!("model.json: {}", e))?;
        Model::build(x)
    }

    /// The same model from its dimensions and model.json's cubes, without the dimensions' JSON.
    pub(crate) fn from_parts(dims: Vec<XDim>, cubes: &serde_json::Value) -> Result<Model, String> {
        let cubes = Vec::<XCube>::deserialize(cubes).map_err(|e| format!("model.json: {}", e))?;
        Model::build(XModel { dims, cubes })
    }

    fn build(x: XModel) -> Result<Model, String> {
        let dims: Vec<Dim> = x.dims.into_iter().map(build_dim).collect::<Result<_, _>>()?;
        let mut cubes = Vec::new();
        for xc in x.cubes {
            let cube_dims: Vec<&Dim> = xc.dims.iter().map(|&d| &dims[d]).collect();
            let rules = xc.rules.into_iter().map(|r| build_rule(r, &cube_dims)).collect::<Result<Vec<_>, _>>()?;
            let mut rights = Vec::new();
            for x in xc.rights {
                let slice = x.slice.into_iter().map(|(p, ids)| {
                    let mut inside = vec![false; cube_dims[p].n()];
                    for e in ids {
                        inside[e as usize] = true;
                    }
                    (p, inside)
                }).collect();
                rights.push(RightsRule { role: x.role, slice, depends: x.depends, deciders: x.deciders, rule: build_rule(x.rule, &cube_dims)? });
            }
            let mut views = Vec::new();
            for v in xc.views {
                let mut levels = Vec::new();
                for (p, l) in v.levels.iter().enumerate() {
                    levels.push(match l.kind.as_str() {
                        "leaf" => Level::Leaf,
                        _ => {
                            let hname = l.hierarchy.as_deref().unwrap_or("");
                            let h = cube_dims[p].hier(hname).ok_or(format!("view {}: unknown hierarchy {}", v.name, hname))?;
                            if !cube_dims[p].is_tree(h) {
                                return Err(format!("view {}: hierarchy {} is not a tree with integer weights", v.name, hname));
                            }
                            Level::Depth(h, l.depth.unwrap_or(0))
                        }
                    });
                }
                views.push(ViewDef { name: v.name, levels });
            }
            let default_type = match &xc.default_type {
                Some(t) => t.ntype(),
                None => DEFAULT_TYPE,
            };
            let sizes: Vec<usize> = xc.dims.iter().map(|&d| dims[d].n()).collect();
            let rule_index = RuleIndex::build(&rules, &sizes);
            let held_of = if xc.kind.as_deref() == Some("input") { xc.of } else { None };
            cubes.push(Cube { attribute: xc.kind.as_deref() == Some("attribute"), held_of, held: None, name: xc.name, dims: xc.dims, type_dims: xc.type_dims, default_type, scale: xc.scale, rules, views, rule_index, added_at: xc.added_at, removed_at: xc.removed_at, rights });
        }
        for i in 0..cubes.len() {
            if let Some(of) = cubes[i].held_of {
                cubes[of].held = Some(i);
            }
        }
        Ok(Model { dims, cubes, renames: Default::default(), reshapes: Default::default() })
    }
}

fn lcm(a: i128, b: i128) -> i128 {
    let (mut x, mut y) = (a, b);
    while y != 0 {
        let t = x % y;
        x = y;
        y = t;
    }
    (a / x).checked_mul(b).expect("weight denominator overflow")
}

/// Parent-before-child order (Kahn's algorithm) and each element's place in it; None on a cycle
/// (the exporter has already refused cycles).
fn topo_order(children: &[Vec<(u32, Q)>]) -> Option<(Vec<u32>, Vec<u32>)> {
    let n = children.len();
    let mut indeg = vec![0u32; n];
    for row in children {
        for &(c, _) in row {
            indeg[c as usize] += 1;
        }
    }
    let mut topo: Vec<u32> = (0..n as u32).filter(|&i| indeg[i as usize] == 0).collect();
    let mut i = 0;
    while i < topo.len() {
        for &(c, _) in &children[topo[i] as usize] {
            indeg[c as usize] -= 1;
            if indeg[c as usize] == 0 {
                topo.push(c);
            }
        }
        i += 1;
    }
    if topo.len() != n {
        return None;
    }
    let mut topo_pos = vec![0u32; n];
    for (i, &e) in topo.iter().enumerate() {
        topo_pos[e as usize] = i as u32;
    }
    Some((topo, topo_pos))
}

fn build_dim(x: XDim) -> Result<Dim, String> {
    let n = x.elements.len();
    let mut children: Vec<Vec<(u32, Q)>> = Vec::with_capacity(n);
    for e in &x.elements {
        let mut row = Vec::with_capacity(e.children.len());
        for (c, w) in &e.children {
            row.push((*c, w.to_q().map_err(|m| format!("dimension {}: {m}", x.name))?));
        }
        children.push(row);
    }
    let (topo, topo_pos) = topo_order(&children).ok_or_else(|| format!("dimension {} has a cycle", x.name))?;
    // Paths for the hierarchies whose outline is a tree with integer weights.
    // Hierarchies for views: the named ones, then each other root under its own name (an
    // imported cube may define consolidations only). Only tree-shaped ones get paths.
    let mut hiers: Vec<(String, u32)> = x.hierarchies.iter().map(|h| (h.name.clone(), h.root)).collect();
    let mut has_parent = vec![false; n];
    for row in &children {
        for &(c, _) in row {
            has_parent[c as usize] = true;
        }
    }
    for r in 0..n as u32 {
        let name = &x.elements[r as usize].name;
        if !children[r as usize].is_empty() && !has_parent[r as usize] && !hiers.iter().any(|(h, root)| *root == r || h == name) {
            hiers.push((name.clone(), r));
        }
    }
    let mut paths: Vec<Vec<HPath>> = (0..n).map(|_| Vec::new()).collect();
    for (h, hier) in hiers.iter().map(|(name, root)| XHier { name: name.clone(), root: *root }).enumerate() {
        let mut seen = vec![false; n];
        let mut tree = true;
        let mut stack = vec![hier.root];
        while let Some(e) = stack.pop() {
            if std::mem::replace(&mut seen[e as usize], true) {
                tree = false;
                break;
            }
            for &(c, w) in &children[e as usize] {
                if w.d != 1 || i32::try_from(w.n).is_err() {
                    tree = false;
                }
                stack.push(c);
            }
        }
        if !tree {
            continue;
        }
        let mut stack: Vec<(u32, u16, Vec<(u32, i32)>)> = vec![(hier.root, 0, Vec::new())];
        while let Some((e, depth, up)) = stack.pop() {
            for &(c, w) in &children[e as usize] {
                let w = w.n as i32;
                let mut child_up = Vec::with_capacity(up.len() + 1);
                child_up.push((e, w));
                child_up.extend(up.iter().map(|&(a, cw)| (a, cw * w)));
                stack.push((c, depth + 1, child_up));
            }
            paths[e as usize].push(HPath { h: h as u16, depth, up });
        }
    }
    let is_leaf: Vec<bool> = x.elements.iter().map(|e| e.children.is_empty()).collect();
    let ntype: Vec<Option<NType>> =
        x.elements.iter().map(|e| e.ty.as_ref().map(XType::ntype)).collect();
    // Scales of the leaves under each element through non-zero weights: children before parents.
    let mut under_scales = vec![(0u32, false); n];
    for &e in topo.iter().rev() {
        let e = e as usize;
        if is_leaf[e] {
            under_scales[e] = match ntype[e] {
                Some(t) if t.float => (0, false),
                Some(t) => (1u32 << t.store_scale(), false),
                None => (0, true),
            };
            continue;
        }
        let mut acc = (0u32, false);
        for &(c, w) in &children[e] {
            if !w.is_zero() {
                acc.0 |= under_scales[c as usize].0;
                acc.1 |= under_scales[c as usize].1;
            }
        }
        under_scales[e] = acc;
    }
    Ok(Dim {
        name: x.name,
        names: x.elements.iter().map(|e| e.name.clone()).collect(),
        ntype,
        under_scales,
        leaves: (0..n as u32).filter(|&i| is_leaf[i as usize]).collect(),
        deleted: x.elements.iter().map(|e| e.deleted).collect(),
        is_leaf,
        hier_names: hiers.iter().map(|h| h.0.clone()).collect(),
        roots: hiers.iter().map(|h| h.1).collect(),
        paths,
        children,
        topo,
        topo_pos,
        weight_cache: Mutex::new(FxHashMap::default()),
        leaf_cache: Mutex::new(FxHashMap::default()),
        cache_order: Mutex::new(std::collections::VecDeque::new()),
        levels: std::sync::OnceLock::new(),
        distinct: x.distinct,
    })
}

fn build_expr(x: XExpr) -> Result<Expr, String> {
    Ok(match x {
        XExpr::Num { v } => {
            let scale = v.split_once('.').map(|(_, f)| f.len() as u32).unwrap_or(0);
            Expr::Num(Q::scaled(parse_scaled(&v, scale)?, scale), v.clone())
        }
        XExpr::Ref { i } => Expr::Ref(i),
        XExpr::Elem { p, e } => Expr::Elem(p, e),
        XExpr::Stet {} => Expr::Stet,
        XExpr::Parent { p, of, f, n: steps } => {
            let n = of.iter().map(|x| x.0 as usize + 1).max().unwrap_or(0);
            let mut up = vec![NO_ELEMENT; n];
            for (e, q) in of {
                up[e as usize] = q;
            }
            Expr::Parent(p, up, f.map(|f| (f, steps.unwrap_or(1)))) // prev(Dim, n) / next(Dim, n) (4b.4)
        }
        XExpr::Lookup { x, p } => Expr::Lookup(Box::new(build_expr(*x)?), p),
        XExpr::TextIs { i, v, neg } => Expr::TextIs(i, v, neg),
        XExpr::Date { i, explicit } => Expr::Date(i, explicit),
        XExpr::Leaves { f, i, p } => Expr::Leaves(match f.as_str() { "avg" => LeafFn::Avg, "count" => LeafFn::Count, "last" => LeafFn::Last,
                                                                       other => return Err(format!("unknown leaves function {other}")) }, i, p),
        XExpr::Bin { op, l, r } => Expr::Bin(op.chars().next().unwrap_or('+'), Box::new(build_expr(*l)?), Box::new(build_expr(*r)?)),
        XExpr::Neg { x } => Expr::Neg(Box::new(build_expr(*x)?)),
        XExpr::Call { f, a } => {
            let func = crate::functions::by_name(&f).ok_or_else(|| format!("unknown function {}", f))?.func;
            Expr::Call(func, a.into_iter().map(build_expr).collect::<Result<_, _>>()?)
        }
    })
}

fn build_rule(x: XRule, dims: &[&Dim]) -> Result<Rule, String> {
    let mut target: Vec<Option<Vec<bool>>> = vec![None; dims.len()];
    for (pos, ids) in x.target {
        let mut bits = vec![false; dims[pos].n()];
        for id in ids {
            bits[id as usize] = true;
        }
        target[pos] = Some(bits);
    }
    let fan = dims
        .iter()
        .enumerate()
        // A deleted element is never in a rule's area: the rule would calculate, store and export
        // cells there that nothing can read (Dec 21).
        .map(|(p, d)| d.leaves.iter().copied().filter(|&l| !d.deleted[l as usize] && target[p].as_ref().map_or(true, |b| b[l as usize])).collect())
        .collect();
    let mut refs: Vec<RefDef> = Vec::new();
    for r in x.refs {
        let lookups = r.lookups.into_iter().map(|(p, e)| Ok((p, build_expr(e)?))).collect::<Result<Vec<_>, String>>()?;
        refs.push(RefDef { cube: r.cube, same_cube: r.same_cube, overrides: r.overrides, shared: r.shared, held: r.held, lookups, text: false, attr: r.attr });
    }
    let expr = build_expr(x.expr)?;
    // Text reads (4b.3a): the references lookups and text comparisons read.
    fn text_reads(e: &Expr, out: &mut Vec<usize>) {
        match e {
            Expr::Lookup(x, _) => match &**x {
                Expr::Ref(i) => out.push(*i),
                other => text_reads(other, out),
            },
            Expr::TextIs(i, ..) | Expr::Date(i, _) => out.push(*i),
            Expr::Bin(_, l, r) => {
                text_reads(l, out);
                text_reads(r, out);
            }
            Expr::Neg(x) => text_reads(x, out),
            Expr::Call(_, a) => a.iter().for_each(|x| text_reads(x, out)),
            _ => {}
        }
    }
    let mut texts = Vec::new();
    text_reads(&expr, &mut texts);
    for r in &refs {
        texts.extend(r.lookups.iter().filter_map(|l| match l.1 { Expr::Ref(i) => Some(i), _ => None }));
    }
    for i in texts {
        refs[i].text = true;
    }
    let mut exact = true;
    let (mut jumps, mut rounds) = (false, false);
    expr.each_call(&mut |f| {
        jumps |= !f.spec().continuous;
        rounds |= f.spec().rounds;
    });
    // No reference at all (constants alone): the rule covers its target (4b.0).
    let cond = build_cond(&expr, &refs, &mut exact).map_or(Cond::And(Vec::new()), |c| c.1);
    let mut atoms = Vec::new();
    cond.atoms(&mut atoms);
    let atom = (0..refs.len()).map(|i| atoms.contains(&i) || x.stet_ref == Some(i)).collect();
    let chosen = (0..refs.len()).map(|i| x.drivers.contains(&i) || x.stet_ref == Some(i)).collect();
    Ok(Rule {
        name: x.name,
        leaves: x.level != "totals_only",
        totals: x.level != "leaf_only",
        materialise: x.materialise,
        rank: x.rank,
        target,
        fan,
        refs,
        cond,
        exact,
        dec_only: jumps && rounds,
        atom,
        expr,
        stet_ref: x.stet_ref,
        chosen,
    })
}
