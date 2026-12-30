// SPDX-License-Identifier: AGPL-3.0-only
//! Sandboxes and writes: create_sandbox (including revert), write_cells (modes set, add and scale;
//! spreads proportional, equal and last_pattern; shape_from), diff_sandbox, refresh_sandbox,
//! validate_sandbox, commit_sandbox and discard_sandbox, ported from `niisa_ref/api.py` with the
//! same arguments, responses and errors.
//!
//! Spread arithmetic is Python's decimal at 50 digits (see `dec`), so allocations, including
//! largest-remainder tie-breaks, are the reference's to the last unit.

use crate::api::*;
use crate::dec::{py_float_repr, py_number_str, Dec, Parsed};
use crate::key::Key;
use crate::meta::{normalise, DimMeta};
use crate::num::Q;
use num_bigint::BigInt;
use num_traits::{Signed, ToPrimitive, Zero};
use serde_json::{json, Map, Value};
use std::collections::{BTreeMap, HashMap, HashSet};

pub const WRITE_MODES: [&str; 3] = ["set", "add", "scale"];
const WRITE_ECHO_LIMIT: usize = 10;
const COPY_MODES: [&str; 2] = ["set", "add"];
/// copy_slice writes at most this many cells in one call.
const MAX_COPY_CELLS: usize = 200_000;
/// A refused commit names at most this many conflicts.
const COMMIT_CONFLICTS_SHOWN: usize = 5;
/// A sandbox write of at least this many cells hands its freed memory back (memory::release_freed).
pub(crate) const RELEASE_AFTER_CELLS: usize = 10_000;
/// refresh_sandbox names at most this many conflicting cells; conflicts_count and
/// conflicts_by_cube count them all (a refresh over a big spread met 334,893, Dec 4).
pub const REFRESH_CONFLICTS_SHOWN: usize = 20;

/// api.py _spreads_same (8a.5c): with two or more spreads, what every spread shares (value,
/// method, mode, shape_from, and the cell's shared dimensions as "cell") goes once in
/// "spreads_same", before the list; each spread keeps the rest.
fn spreads_same(result: Map<String, Value>) -> Map<String, Value> {
    let spreads = result["spreads"].as_array().unwrap();
    if spreads.len() < 2 {
        return result;
    }
    let mut same = Map::new();
    for f in ["value", "method", "mode", "shape_from"] {
        if let Some(v) = spreads[0].get(f) {
            if spreads[1..].iter().all(|e| e.get(f) == Some(v)) {
                same.insert(f.into(), v.clone());
            }
        }
    }
    let mut tmp = Map::new();
    tmp.insert("spreads".into(), result["spreads"].clone());
    let tmp = crate::api::with_fixed(tmp, "spreads");
    let fixed = tmp.get("fixed").cloned();
    let mut list = tmp["spreads"].clone();
    for e in list.as_array_mut().unwrap() {
        let m = e.as_object_mut().unwrap();
        for f in same.keys() {
            m.shift_remove(f);
        }
    }
    if let Some(fixed) = fixed {
        same.insert("cell".into(), fixed);
    }
    let mut out = Map::new();
    for (k, v) in result {
        if k == "spreads" {
            out.insert("spreads_same".into(), Value::Object(same.clone()));
            out.insert(k, list.clone());
        } else {
            out.insert(k, v);
        }
    }
    out
}

/// api.py _met_label: a conflict or cleared input from refresh_sandbox, in a line.
fn met_label(entry: &Value) -> String {
    let m = entry.as_object().unwrap();
    if let Some(Value::Object(cell)) = m.get("cell") {
        let parts: Vec<String> = cell.iter().map(|(d, e)| format!("{d}={}", e.as_str().unwrap_or_default())).collect();
        let why = m.get("deleted").and_then(|d| d.as_str()).map(|d| format!(" ({d})")).unwrap_or_default();
        return format!("{} {}{why}", m["cube"].as_str().unwrap_or_default(), parts.join(", "));
    }
    let parts: Vec<String> = m
        .iter()
        .filter(|(k, _)| *k != "base_now" && *k != "sandbox_keeps")
        .map(|(k, v)| format!("{k} {}", v.as_str().map_or_else(|| v.to_string(), |s| s.to_string())))
        .collect();
    parts.join(", ")
}
const MAX_SPREAD_CELLS: usize = 10_000;

// ----- errors and Python text ------------------------------------------------------------------

fn data_err(problem: impl Into<String>, suggestion: impl Into<String>) -> ApiError {
    ApiError { kind: "DataError", problem: problem.into(), options: vec![], suggestion: Some(suggestion.into()) }
}

pub(crate) fn data_err_with(problem: impl Into<String>, options: Vec<String>, suggestion: impl Into<String>) -> ApiError {
    ApiError { kind: "DataError", problem: problem.into(), options, suggestion: Some(suggestion.into()) }
}

/// A cell's element names, in dimension order (to compare a pool across the base and a sandbox).
fn element_names(model: &crate::model::Model, cube: usize, coord: &[u32]) -> Vec<String> {
    coord.iter().enumerate().map(|(p, &e)| model.dim(cube, p).names[e as usize].clone()).collect()
}

/// A value at `scale` places, as Python's str(Decimal.quantize) writes it (half to even).
fn fixed_text(q: Q, scale: u32) -> String {
    let v = q.round_scaled(scale);
    let digits = v.unsigned_abs().to_string();
    let sign = if v < 0 { "-" } else { "" };
    if scale == 0 {
        return format!("{sign}{digits}");
    }
    let padded = format!("{:0>width$}", digits, width = scale as usize + 1);
    let (int, frac) = padded.split_at(padded.len() - scale as usize);
    format!("{sign}{int}.{frac}")
}

/// allocate rules' pools whose parts do not sum to them (api.py _untied_pools): per rule (cube,
/// rule), each pool as (pool cube, cell, value, sum of its parts), by coordinate. The pools looked
/// at are those the parts read, and the leaf cells of the pool's cube in the rule's area: the
/// reference's fixed elements, and the elements the target names on dimensions it shares.
fn untied_pools<K: Key>(eng: &crate::engine::Engine<K>, sandbox: Option<u32>, only: &dyn Fn(usize) -> bool) -> Vec<(usize, usize, Vec<(usize, Vec<u32>, Q, Q)>)> {
    let model = &eng.model;
    let mut out = Vec::new();
    for ci in (0..model.cubes.len()).filter(|&c| only(c)) {
        for ri in 0..model.cubes[ci].rules.len() {
            let Some((pf, _, _)) = eng.allocate_refs(ci, ri) else { continue };
            let rule = &model.cubes[ci].rules[ri];
            let rf = &rule.refs[pf];
            let pc = rf.cube;
            let n = model.ndims(ci);
            let mut parts: BTreeMap<Vec<u32>, Q> = BTreeMap::new();
            let mut scales: BTreeMap<Vec<u32>, u32> = BTreeMap::new(); // the parts' places: a pool ties out to its value rounded there
            for (k, v) in eng.leaf_cells_in(sandbox, ci).unwrap_or_default() {
                let mut c = vec![0u32; n];
                k.unpack(&eng.cubes[ci].packer, &mut c);
                if model.winning(ci, &c, true) != Some(ri) {
                    continue;
                }
                if let Some(at) = eng.ref_cell(eng.overlay_of(sandbox).as_deref(), ci, ri, pf, &c) {
                    let s = scales.entry(at.clone()).or_insert(0);
                    *s = (*s).max(model.cell_type(ci, &c).scale);
                    let q = Q::scaled(v as i128, model.store_scale(ci, &c));
                    let e = parts.entry(at).or_insert(Q::ZERO);
                    *e = e.try_add(q).unwrap_or(*e);
                }
            }
            let shared: Vec<(usize, usize)> = if rf.same_cube {
                (0..n).filter(|p| !rf.overrides.iter().any(|o| o.0 == *p)).map(|p| (p, p)).collect()
            } else {
                rf.shared.clone()
            };
            let in_area = |k: &[u32]| {
                rf.overrides.iter().all(|&(p, e)| k[p] == e)
                    && shared.iter().all(|&(theirs, mine)| rule.target[mine].as_ref().is_none_or(|t| t[k[theirs] as usize]))
            };
            let np = model.ndims(pc);
            let mut pools: BTreeMap<Vec<u32>, ()> = parts.keys().map(|k| (k.clone(), ())).collect();
            for (k, _) in eng.leaf_cells_in(sandbox, pc).unwrap_or_default() {
                let mut c = vec![0u32; np];
                k.unpack(&eng.cubes[pc].packer, &mut c);
                if model.is_leaf_coord(pc, &c) && in_area(&c) {
                    pools.insert(c, ());
                }
            }
            let mut found = Vec::new();
            for (k, _) in pools {
                let Some(value) = eng.read_q(eng.overlay_of(sandbox).as_deref(), pc, &k).filter(|v| !v.is_zero()) else { continue };
                let allocated = parts.get(&k).copied().unwrap_or(Q::ZERO);
                let target = scales.get(&k).map_or(value, |&s| Q::scaled(value.round_scaled(s), s));
                if allocated.cmp_q(target) != std::cmp::Ordering::Equal {
                    found.push((pc, k, value, allocated));
                }
            }
            if !found.is_empty() {
                out.push((ci, ri, found));
            }
        }
    }
    out
}

/// NIISA_COMMIT_RECALC=1: a commit writes the sandbox's inputs into the base and works the rules out
/// there again (the way before commit by fold, kept to compare and as a way back).
fn commit_recalc() -> bool {
    std::env::var("NIISA_COMMIT_RECALC").is_ok_and(|v| v == "1")
}

/// One line of a sandbox's contested list: n cells it replaces that `version` changed.
fn contested_cells(n: usize, version: u64, from: &str) -> String {
    let who = if from.is_empty() { String::new() } else { format!(" (sandbox {from})") };
    format!("{n} cell{} changed by version {version}{who}", if n == 1 { "" } else { "s" })
}

/// NIISA_REFRESH_REPLAY=1: refresh_sandbox replays a sandbox that is already current too (as
/// before Dec 8), for comparison with the shortcut.
fn refresh_replay() -> bool {
    std::env::var("NIISA_REFRESH_REPLAY").is_ok_and(|v| v == "1")
}

/// Examples per rule in rule_warnings (api.py RULE_WARNING_EXAMPLES).
const RULE_WARNING_EXAMPLES: usize = 3;
const RULE_CHECK: &str = "stored rule cells the sandbox leaves empty through an empty divisor or lookup (rule_warnings; they do not stop a commit)";

const TOO_LARGE_SUGGESTION: &str = "Check the values written: the rule multiplies or divides them into a result no fixed type can hold. \
Write smaller values, or store the measures in a larger unit.";

/// An exception the Python server reports as a JSON-RPC internal error.
/// An engine write error: a rule result too large to store is the caller's data, anything else
/// is internal.
pub fn engine_err(e: String) -> ApiError {
    if e == crate::engine::OVER_BUDGET {
        budget_err()
    } else if e == crate::engine::SANDBOX_TOO_LARGE {
        sandbox_size_err()
    } else if e == crate::engine::RULE_TOO_LARGE {
        data_err(
            "These values would make a rule result too large to store: more than 18 digits at its type's scale.",
            TOO_LARGE_SUGGESTION,
        )
    } else {
        internal(e)
    }
}

/// A call stopped by its work budget (engine.rs `budget`): nothing was changed.
pub fn budget_err() -> ApiError {
    let secs = crate::engine::budget::seconds();
    ApiError { kind: "BudgetError",
               problem: format!("This call was stopped after {secs} seconds of work (the call's work budget), and nothing was changed. \
A rule it set off may be recalculating far more cells than intended, or reading a total for each cell."),
               options: vec![],
               suggestion: Some("Check the rules this change sets off (explain_cell on a few of their cells shows what each reads), narrow the change, \
or split it into smaller calls. A person can raise the budget with NIISA_CALL_BUDGET_S when the server starts.".into()) }
}

/// A sandbox write stopped by the sandbox's cell limit (engine.rs `budget::max_cells`): nothing
/// was changed.
pub fn sandbox_size_err() -> ApiError {
    let (held, limit) = crate::engine::budget::too_big().unwrap_or((0, crate::engine::budget::max_cells()));
    ApiError { kind: "BudgetError",
               problem: format!("This write was stopped, and nothing was changed: it would make the sandbox hold more than {limit} changed cells \
(it held {held} when it was stopped). A sandbox keeps every cell whose value differs from the model's, the cells rules recalculate included: \
one input can change many of them, as through an allocation rule."),
               options: vec![],
               suggestion: Some("Write a smaller slice at a time, or commit this sandbox's work and go on in a new sandbox. \
A person can raise the limit with NIISA_SANDBOX_MAX_CELLS when the server starts.".into()) }
}

pub fn internal(message: impl Into<String>) -> ApiError {
    ApiError { kind: "Internal", problem: message.into(), options: vec![], suggestion: None }
}

fn conversion_syntax() -> ApiError {
    internal("[<class 'decimal.ConversionSyntax'>]")
}

fn invalid_operation() -> ApiError {
    internal("[<class 'decimal.InvalidOperation'>]")
}

/// str(value) for a JSON value as json.loads gives it; None for null.
fn py_str(v: &Value) -> Option<String> {
    match v {
        Value::Null => None,
        Value::String(s) => Some(s.clone()),
        Value::Number(n) => Some(py_number_str(n)),
        Value::Bool(b) => Some(if *b { "True" } else { "False" }.into()),
        other => Some(py_repr(other)),
    }
}

/// Python's repr of a string.
pub(crate) fn py_str_repr(s: &str) -> String {
    let quote = if s.contains('\'') && !s.contains('"') { '"' } else { '\'' };
    let mut out = String::new();
    out.push(quote);
    for ch in s.chars() {
        match ch {
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            c if c == quote => {
                out.push('\\');
                out.push(c);
            }
            c => out.push(c),
        }
    }
    out.push(quote);
    out
}

/// Python's repr of a JSON value as json.loads gives it.
pub(crate) fn py_repr(v: &Value) -> String {
    match v {
        Value::Null => "None".into(),
        Value::Bool(b) => if *b { "True" } else { "False" }.into(),
        Value::Number(n) => py_number_str(n),
        Value::String(s) => py_str_repr(s),
        Value::Array(a) => format!("[{}]", a.iter().map(py_repr).collect::<Vec<_>>().join(", ")),
        Value::Object(o) => format!("{{{}}}", o.iter().map(|(k, x)| format!("{}: {}", py_str_repr(k), py_repr(x))).collect::<Vec<_>>().join(", ")),
    }
}

/// Decimal(text): a syntax error or a non-finite value is the exception Python raises later.
fn parse_text(text: &str) -> Res<Dec> {
    match Dec::parse(text) {
        Some(Parsed::Finite(d)) => Ok(d),
        Some(Parsed::NonFinite) => Err(invalid_operation()),
        None => Err(conversion_syntax()),
    }
}

/// Decimal(str(value)) for a JSON value.
fn parse_value(v: &Value) -> Res<Dec> {
    parse_text(&py_str(v).unwrap_or_else(|| "None".into()))
}

pub(crate) fn v_dec(v: V) -> Res<Dec> {
    match v {
        V::Fixed(n, s) => Ok(Dec::scaled(n, s)),
        V::Float(f) => parse_text(&py_float_repr(f)),
        V::Text(_) => Err(internal("a text value read as a number")),
    }
}


/// Python's == between a stored value and a written one (Decimal, text or None).
pub(crate) fn same_value(a: Option<V>, b: Option<&In>) -> bool {
    match (a, b) {
        (None, None) => true,
        (Some(V::Fixed(x, s)), Some(In::Num(d))) => d.eq_scaled(x, s),
        (Some(V::Text(x)), Some(In::Text(y))) => x == *y,
        _ => false,
    }
}

/// Dec 8: a cell on an element (or of a cube) deleted in `meta`: a cell brought back there is
/// cleared with it, so it is not brought back.
pub(crate) fn on_deleted(meta: &crate::meta::Meta, k: &CellKey) -> bool {
    meta.cubes.get(k.0).is_none_or(|c| c.deleted || c.dims.iter().zip(&k.1).any(|(&d, &e)| {
        meta.dimensions[d].elements.get(e as usize).is_none_or(|x| x.deleted)
    }))
}

/// Dec 8 (load back directly): diff_sandbox's word on the number cells a revert or restore
/// brought back past a remove (counted, not listed: 69M at full size).
/// Dec 8 (api.py SUMMED_NOTE)
pub(crate) const SUMMED_NOTE: &str = "Cells a remove with keep sum made: each the total over the removed dimension's leaves, by weight, as its total \
summed them. They are in the sandbox (read_cells shows them) but not listed in changes; commit_sandbox loads them \
into the base in one go, and sets the cells they were summed from aside (a revert or restore brings those back).";
pub(crate) const BROUGHT_NOTE: &str = "Number cells a removed dimension held, brought back with it at their values then. They are in the sandbox (read_cells shows them) but not listed in changes; commit_sandbox loads them into the base in one go. Text cells brought back are listed in changes.";

fn out_in(v: Option<&In>) -> Value {
    v.map_or(Value::Null, In::to_json)
}

/// A stored value as a written one (for reverts).
pub(crate) fn v_in(v: V) -> Res<In> {
    match v {
        V::Text(id) => Ok(In::Text(id)),
        other => v_dec(other).map(In::Num),
    }
}

fn v_eq(a: Option<V>, b: Option<V>) -> bool {
    match (a, b) {
        (None, None) => true,
        (Some(V::Fixed(x, s)), Some(V::Fixed(y, t))) => Dec::scaled(x, s).eq_value(&Dec::scaled(y, t)),
        (Some(V::Text(x)), Some(V::Text(y))) => x == y,
        (Some(V::Float(x)), Some(V::Float(y))) => x == y,
        _ => false,
    }
}

/// A plain decimal string for the engine's parser.
fn plain(n: Option<&Dec>) -> String {
    n.map_or_else(|| "0".into(), Dec::plain)
}

/// A stored value as the reference holds it: at the cell type's scale.
fn at_type_scale(raw: i64, store_scale: u32, scale: u32) -> Dec {
    Dec::from_big(Dec::scaled(raw as i128, store_scale).quantize(scale), scale)
}

/// The key an op_id's answer is kept under: the caller's own, so another principal giving the
/// same op_id neither gets that answer nor has its call skipped (security review, Dec 28).
pub(crate) fn op_key(op_id: &Value) -> String {
    match crate::rights::principal() {
        Some(p) => format!("{}\u{1f}{op_id}", p.to_lowercase()),
        None => op_id.to_string(),
    }
}

/// Python's sort key for a cell key: (cube name, coordinate).
fn sort_keys<T>(api_cubes: &[String], items: &mut [(CellKey, T)]) {
    items.sort_by(|a, b| api_cubes[a.0 .0].cmp(&api_cubes[b.0 .0]).then_with(|| a.0 .1.cmp(&b.0 .1)));
}

/// A write checked and ready to apply (write_cells, copy_slice), or the answer to an op_id
/// already done.
enum Planned {
    Done(Value),
    Apply(PlannedWrite),
}

struct PlannedWrite {
    si: usize,
    sid: String,
    c: usize,
    planned: Ordered<Option<In>>,
    spreads: Vec<Map<String, Value>>,
    patterns: Vec<(CellKey, Pattern)>,
    op_id: Value,
    extra: Map<String, Value>,
}

/// A plain `create_sandbox` runs beside other calls while at least this many numbers after the
/// next are reserved in the log; the model held alone keeps RESERVE_AHEAD reserved.
const CREATE_ROOM: u64 = 64;
const RESERVE_AHEAD: u64 = 500;

impl<K: Key> Api<K> {
    /// api.py _spread_total: the number a 'set' or 'add' spread puts onto a total; None for an
    /// empty value (null or blank), which spreads zero and so clears the inputs under it.
    fn spread_total(&self, c: usize, coord: &[u32], value: &Value) -> Res<Option<Dec>> {
        let text = py_str(value).unwrap_or_else(|| "None".into());
        if value.is_null() || text.trim().is_empty() {
            return Ok(None);
        }
        match Dec::parse(&text) {
            Some(Parsed::Finite(d)) => Ok(Some(d)),
            _ => Err(data_err(format!("Cell {} is a total, and the value {} to spread onto it is not a number.", self.label(c, coord), py_repr(value)),
                              r#"Write a number such as "1250.00", or "" to clear every input under the total."#)),
        }
    }

    /// The error for a write that would make a rule result too large to store, naming the
    /// rule, the cell and the values it reads (api.py `_too_large`).
    fn too_large(&self, o: &crate::engine::Overflow) -> ApiError {
        let reads: Vec<String> = o
            .reads
            .iter()
            .map(|(c, k, q)| {
                let v = out(self.q_value(*c, k, *q));
                format!("{} {} = {}", self.meta.cubes[*c].name, self.label(*c, k), crate::explain::shown(&v))
            })
            .collect();
        data_err(
            format!(
                "These values would make rule '{}' of cube '{}' too large to store at {}: more than 18 digits at its type's scale ({}). It reads {}.",
                self.model().cubes[o.cube].rules[o.rule].name,
                self.meta.cubes[o.cube].name,
                self.label(o.cube, &o.coord),
                self.type_name(o.cube, &o.coord),
                reads.join("; ")
            ),
            TOO_LARGE_SUGGESTION,
        )
    }

    /// The rule with stet that calculates leaf cell coord (model.py held_rule, 4b.2c).
    pub(crate) fn held_rule(&self, c: usize, coord: &[u32]) -> Option<usize> {
        let m = self.model();
        if !m.is_leaf_coord(c, coord) {
            return None;
        }
        m.winning(c, coord, true).filter(|&ri| m.cubes[c].rules[ri].stet_ref.is_some())
    }

    /// The input written to a leaf cell: held under a rule that stets, or an ordinary one.
    fn stored_input(&self, overlay: Option<u32>, c: usize, coord: &[u32]) -> Option<In> {
        let at = if self.held_rule(c, coord).is_some() { self.model().cubes[c].held.expect("a companion") } else { c };
        self.value(overlay, at, coord).map(|v| match v {
            V::Text(id) => In::Text(id),
            v => In::Num(v_dec(v).expect("a number")),
        })
    }

    /// _check_stetted: a cell a rule with stet calculates takes input only where the rule
    /// stets once the whole write is applied; else every cell written gets its input back.
    fn check_stetted(&mut self, overlay: Option<u32>, c: usize, check: &[CellKey], held: &[(CellKey, Option<In>)]) -> Res<()> {
        let Some(err) = self.stet_error(overlay, c, check) else { return Ok(()) };
        self.apply(overlay, held.iter().map(|(k, v)| (k, v.as_ref())))?;
        Err(err)
    }

    /// The first cell of `check` its stet rule does not let take input, as check_stetted's error.
    fn stet_error(&self, overlay: Option<u32>, c: usize, check: &[CellKey]) -> Option<ApiError> {
        let bad = {
            let eng = self.eng(overlay);
            let g = eng.overlay_of(overlay); // released before the write below locks it again
            check.iter().find(|k| self.held_rule(c, &k.1).is_some_and(|ri| !eng.stets(g.as_deref(), c, ri, &k.1, true)))
        };
        let k = bad?;
        let ri = self.held_rule(c, &k.1).unwrap();
        Some(api_err(
            format!("Cell {} is calculated by rule '{}' here; the rule stets, and takes input, only where its condition leads to stet.",
                    self.label(c, &k.1), self.model().cubes[c].rules[ri].name),
            vec![self.meta.cubes[c].rules[ri].clone()],
            "Write a cell where the rule stets, or change what its condition reads first.",
        ))
    }

    pub(crate) fn label(&self, cube: usize, coord: &[u32]) -> String {
        coord
            .iter()
            .enumerate()
            .map(|(p, &e)| {
                let d = self.dim(cube, p);
                format!("{}={}", d.name, d.elements[e as usize].name)
            })
            .collect::<Vec<_>>()
            .join(", ")
    }

    fn type_of(&self, cube: usize, coord: &[u32]) -> (bool, u32) {
        let t = self.model().cell_type(cube, coord);
        (t.float, t.scale)
    }

    pub(crate) fn sandbox_index(&self, id: &str) -> Res<usize> {
        self.sandbox(id)?;
        Ok(self.sandboxes.iter().position(|s| s.id == id).unwrap())
    }

    // ----- input checks (Cube.check_input) -----------------------------------------------------
    /// Validate a value written to a cell: a leaf no rule calculates, with no more decimals than
    /// its type allows. `text` is str(value); None or blank means empty.
    pub fn check_input(&self, c: usize, coord: &[u32], text: Option<&str>) -> Res<Option<Dec>> {
        self.check_cell(c, coord)?;
        let where_ = || format!("Cell {} of cube '{}'", py_repr(&self.names(c, coord)), self.meta.cubes[c].name);
        let Some(text) = text.filter(|t| !t.trim().is_empty()) else { return Ok(None) };
        self.check_number(c, coord, text, &where_)
    }

    /// Validate a value for any cell, as the JSON the caller sent: text cells take strings
    /// (model.py _check_text), other cells str(value) as a number.
    pub fn check_value(&self, c: usize, coord: &[u32], value: &Value) -> Res<Option<In>> {
        if !self.model().cell_type(c, coord).text {
            return self.check_input(c, coord, py_str(value).as_deref()).map(|d| d.map(In::Num));
        }
        self.check_cell(c, coord)?;
        // The cell's description is built only when there is an error to report.
        let where_ = || format!("Cell {} of cube '{}'", py_repr(&self.names(c, coord)), self.meta.cubes[c].name);
        match value {
            Value::Null => Ok(None),
            Value::String(s) if s.is_empty() => Ok(None),
            Value::String(s) => {
                if s.len() > crate::text::MAX_TEXT_BYTES {
                    return Err(data_err(
                        format!("{} gets {} bytes of text, over the limit of {}.", where_(), s.len(), crate::text::MAX_TEXT_BYTES),
                        "Shorten the text; keep long documents outside the model and store a reference to them.",
                    ));
                }
                // a date attribute keeps its dates in ISO form (4b.3)
                let cube = &self.meta.cubes[c];
                if cube.kind == "attribute" && self.meta.dimensions[cube.dims[0]].attributes.get(coord[1] as usize).is_some_and(|a| a.1 == "date") {
                    return match crate::dates::iso(s) {
                        Some(day) => Ok(Some(In::Text(crate::text::intern(&day)))),
                        None => Err(data_err(format!("{} is a date, but {} is not a date.", where_(), py_str_repr(s)), crate::dates::SUGGESTION)),
                    };
                }
                Ok(Some(In::Text(crate::text::intern(s))))
            }
            other => Err(data_err(
                format!("{} is a text cell, but the value {} is not text.", where_(), py_repr(other)),
                format!(r#"Write text as a JSON string, for example "{}", or "" to clear the cell."#, py_str(other).unwrap_or_default()),
            )),
        }
    }

    /// check_value for a value already accepted once (spread results, sandbox writes).
    fn recheck(&self, c: usize, coord: &[u32], v: Option<&In>) -> Res<Option<In>> {
        match v {
            Some(In::Text(id)) => self.check_value(c, coord, &Value::String(crate::text::get(*id).to_string())),
            Some(In::Num(d)) => self.check_input(c, coord, Some(&d.to_py_string())).map(|d| d.map(In::Num)),
            None => {
                self.check_cell(c, coord)?;
                Ok(None)
            }
        }
    }

    /// The checks every input has, before its value: a leaf cell no rule calculates.
    fn check_cell(&self, c: usize, coord: &[u32]) -> Res<()> {
        // The cell's description is built only when there is an error to report.
        let where_ = || format!("Cell {} of cube '{}'", py_repr(&self.names(c, coord)), self.meta.cubes[c].name);
        if !self.model().is_leaf_coord(c, coord) {
            let consolidated: Vec<String> = coord
                .iter()
                .enumerate()
                .filter(|(p, &e)| !self.dim(c, *p).is_leaf(e))
                .map(|(p, &e)| format!("{}:{}", self.dim(c, p).name, self.dim(c, p).elements[e as usize].name))
                .collect();
            return Err(data_err(
                format!("{} targets consolidated elements: {}.", where_(), consolidated.join(", ")),
                "Write to leaf elements only; totals are calculated. Spreading is not supported yet.",
            ));
        }
        if let Some(ri) = self.model().winning(c, coord, true).filter(|&ri| self.model().cubes[c].rules[ri].stet_ref.is_none()) {
            return Err(data_err(
                format!("{} is calculated by rule '{}', so it cannot hold input.", where_(), self.model().cubes[c].rules[ri].name),
                "Write the rule's inputs instead, or narrow the rule's target.",
            ));
        }
        let cube = &self.meta.cubes[c];
        if cube.kind == "link" {
            let of = cube.of.clone().unwrap_or_default();
            return Err(data_err(format!("{} is in link '{}', which holds {of}'s values and cannot be written.", where_(), cube.name),
                                format!("Change the values in {of}; the link follows its commits.")));
        }
        Ok(())
    }

    fn check_number(&self, c: usize, coord: &[u32], text: &str, where_: &dyn Fn() -> String) -> Res<Option<Dec>> {
        let number = match Dec::parse(text) {
            Some(Parsed::Finite(d)) => d,
            Some(Parsed::NonFinite) => return Err(invalid_operation()),
            None => {
                let (float, scale) = self.type_of(c, coord);
                let kind = if float { "float".to_string() } else { format!("fixed({scale})") };
                return Err(data_err(format!("{} is a {kind} cell, but the value {text} is not a number.", where_()),
                                    r#"Write numbers as decimal strings, such as "1250.00"; text belongs in text cells."#));
            }
        };
        let (float, scale) = self.type_of(c, coord);
        if float {
            return Err(internal("float inputs are not supported by the Rust server yet"));
        }
        // Stored as a 64-bit integer at the store scale (at least 2 places): 18 digits there.
        let largest = Dec::from_big((BigInt::from(10u64).pow(18) - 1u32) / BigInt::from(10u64).pow(scale.max(2) - scale), scale);
        if number.abs().cmp_value(&largest) == std::cmp::Ordering::Greater {
            return Err(data_err(
                format!("{} has value {}, which is too large for its type fixed({scale}): the largest is {}.",
                        where_(), number.to_py_string(), largest.to_py_string()),
                "Store the measure in a larger unit (thousands or millions), or give it fewer decimal places.",
            ));
        }
        if !number.fits_scale(scale) {
            return Err(data_err(
                format!("{} has value {}, which has more decimals than its type fixed({scale}) allows.", where_(), number.to_py_string()),
                format!("Round the value to {scale} decimal places first."),
            ));
        }
        let q = number.quantize(scale);
        Ok(if q.is_zero() { None } else { Some(Dec::from_big(q, scale)) })
    }

    /// current x factor, rounded half-even to the cell type's decimals (mode 'scale').
    fn scaled(current: &Dec, factor: &Value, float: bool, scale: u32) -> Res<Dec> {
        let f = match py_str(factor).as_deref().map(Dec::parse) {
            Some(Some(Parsed::Finite(f))) => f,
            Some(Some(Parsed::NonFinite)) => {
                return Err(api_err(format!("Scale factor {} is not a finite number.", py_repr(factor)), vec![], r#"Give a factor such as "0.97"."#))
            }
            _ => return Err(api_err(format!("Scale factor {} is not a number.", py_repr(factor)), vec![], r#"Give a factor such as "0.97" for a 3% cut."#)),
        };
        let value = current.mul(&f);
        Ok(if float { value } else { Dec::from_big(value.quantize(scale), scale) })
    }

    /// The stored value of a leaf input in a sandbox, as a decimal.
    fn leaf_dec(&self, overlay: u32, c: usize, coord: &[u32]) -> Res<Option<Dec>> {
        self.value(Some(overlay), c, coord).map(v_dec).transpose()
    }

    // ----- sandbox engines ---------------------------------------------------------------------
    fn new_overlay(&mut self) -> u32 {
        let id = self.engine.create_overlay();
        self.text.create_overlay(id);
        id
    }

    /// Drop an overlay from whichever engine holds it, and its text.
    pub(crate) fn drop_overlay(&mut self, id: u32) {
        if !self.engine.drop_overlay(id) {
            for side in self.sides.values_mut() {
                side.engine.drop_overlay(id);
            }
        }
        self.text.drop_overlay(id);
    }

    /// Split input values into numbers, for the engine as one batch, and text.
    #[allow(clippy::type_complexity)]
    fn split_inputs<'a>(&self, items: impl Iterator<Item = (&'a CellKey, Option<&'a In>)>)
                        -> (Vec<(usize, Vec<u32>, Option<Dec>)>, Vec<(CellKey, Option<u32>)>) {
        Self::split_by(self.model(), items)
    }

    /// split_inputs against `model`, the model of the engine the cells go to (Dec 7: a sandbox
    /// whose own model changed a cube's dimensions types its cells by that model).
    fn split_by<'a>(model: &crate::model::Model, items: impl Iterator<Item = (&'a CellKey, Option<&'a In>)>)
                    -> (Vec<(usize, Vec<u32>, Option<Dec>)>, Vec<(CellKey, Option<u32>)>) {
        let mut batch = Vec::new();
        let mut texts = Vec::new();
        for (k, v) in items {
            if model.cell_type(k.0, &k.1).text {
                texts.push((k.clone(), match v {
                    Some(In::Text(id)) => Some(*id),
                    _ => None,
                }));
            } else {
                batch.push((k.0, k.1.clone(), v.and_then(In::num).cloned()));
            }
        }
        (batch, texts)
    }

    /// Apply input values to the base (None) or a sandbox: numbers to the engine as one batch,
    /// then text to the text store (which cannot fail).
    pub(crate) fn apply<'a>(&mut self, overlay: Option<u32>, items: impl Iterator<Item = (&'a CellKey, Option<&'a In>)>) -> Res<()> {
        if let Some(o) = overlay {
            return self.apply_in(o, items);
        }
        let mut cells: Vec<(usize, Option<Vec<Vec<u32>>>)> = Vec::new();
        let (batch, texts) = self.split_inputs(items.inspect(|(k, _)| crate::rights::log_cell(&mut cells, k)));
        self.note_cells_changed(cells);
        if !batch.is_empty() {
            let inputs = batch.len();
            let start = std::time::Instant::now();
            let done = self.engine.write_batch_dec(batch).inspect(|s| {
                if inputs >= 100_000 {
                    crate::log::event(crate::log::Level::Debug, "write_phases", serde_json::json!({
                        "inputs": inputs, "seconds": start.elapsed().as_secs_f64(),
                        "store_seconds": s.store_us as f64 / 1e6, "views_seconds": s.views_us as f64 / 1e6,
                        "schedule_seconds": s.schedule_us as f64 / 1e6, "eval_seconds": s.eval_us as f64 / 1e6,
                        "rule_cells_recomputed": s.rule_cells_recomputed, "batches": s.batches, "scans": s.scans}));
                }
            });
            if let Err(e) = done {
                return Err(match self.engine.overflow.take() {
                    Some(o) if e == crate::engine::RULE_TOO_LARGE => self.too_large(&o),
                    _ => engine_err(e),
                });
            }
        }
        for (k, v) in &texts {
            self.text.set_base(k.0, &k.1, *v);
        }
        // Rules read text through lookups (4b.3a): the engine keeps the cells they read.
        if !texts.is_empty() {
            let writes = texts.into_iter().map(|(k, v)| (k.0, k.1, v)).collect();
            if let Err(e) = self.engine.write_texts(None, writes) {
                return Err(match self.engine.overflow.take() {
                    Some(o) if e == crate::engine::RULE_TOO_LARGE => self.too_large(&o),
                    _ => engine_err(e),
                });
            }
        }
        Ok(())
    }

    /// `apply` for a sandbox: it changes only the sandbox's overlays (numbers and text), each
    /// under its own lock, so it needs the model only shared (concurrency Step E).
    pub(crate) fn apply_in<'a>(&self, o: u32, items: impl Iterator<Item = (&'a CellKey, Option<&'a In>)>) -> Res<()> {
        let (batch, texts) = Self::split_by(&self.eng(Some(o)).model, items);
        let refusal = |r: crate::engine::Refused| match r.overflow {
            Some(x) if r.why == crate::engine::RULE_TOO_LARGE => self.too_large(&x),
            _ => engine_err(r.why),
        };
        if !batch.is_empty() {
            self.eng(Some(o)).write_batch_dec_in(o, batch).map_err(refusal)?;
        }
        for (k, v) in &texts {
            self.text.set_in(o, k.0, &k.1, *v);
        }
        if !texts.is_empty() {
            let writes = texts.into_iter().map(|(k, v)| (k.0, k.1, v)).collect();
            self.eng(Some(o)).write_texts_in(o, writes).map_err(refusal)?;
        }
        Ok(())
    }

    /// An attribute cube's text values as `overlay` sees them, with `changes` applied.
    fn texts_with<'a>(&self, overlay: Option<u32>, ac: usize, changes: impl Iterator<Item = (&'a Vec<u32>, Option<&'a In>)>) -> Vec<(Vec<u32>, String)> {
        // Only alias values are looked at (compile::alias_problem), and a dimension may hold many others.
        let kinds = &self.meta.dimensions[self.meta.cubes[ac].dims[0]].attributes;
        let alias = |k: &[u32]| kinds[k[1] as usize].1 == "alias";
        if !kinds.iter().any(|a| a.1 == "alias") {
            return Vec::new();
        }
        let mut m: std::collections::BTreeMap<Vec<u32>, String> = self.attribute_texts(overlay, ac).into_iter().filter(|(k, _)| alias(k)).collect();
        for (k, v) in changes.filter(|(k, _)| alias(k)) {
            match v {
                Some(In::Text(id)) => m.insert(k.clone(), crate::text::get(*id).to_string()),
                _ => m.remove(k),
            };
        }
        m.into_iter().collect()
    }

    /// Durable sandboxes: a restored sandbox's overlay (sandbox_files.rs).
    pub(crate) fn build_overlay(&mut self, writes: &Ordered<Write>) -> Res<u32> {
        self.build(writes)
    }

    /// A new overlay over the current base with the writes replayed.
    fn build(&mut self, writes: &Ordered<Write>) -> Res<u32> {
        let id = self.new_overlay();
        if let Err(e) = self.apply(Some(id), writes.iter().map(|(k, w)| (k, w.value.as_ref()))) {
            self.drop_overlay(id);
            return Err(e);
        }
        Ok(id)
    }

    /// A sandbox's overlay over the current base with `writes` replayed: in the base's engine,
    /// or, given a Side (8a.3), an empty overlay in that Side's engine (which already holds the
    /// writes' numbers) with the text writes in the text store. Returns (overlay, side id).
    pub(crate) fn install_overlay(&mut self, writes: &Ordered<Write>, side: Option<Side<K>>) -> Res<(u32, Option<u32>)> {
        let Some(mut side) = side else { return Ok((self.build(writes)?, None)) };
        let id = self.engine.reserve_overlay_id();
        self.text.create_overlay(id);
        for (k, w) in writes.iter() {
            if side.engine.model.cell_type(k.0, &k.1).text {
                self.text.set_in(id, k.0, &k.1, match &w.value {
                    Some(In::Text(t)) => Some(*t),
                    _ => None,
                });
            }
        }
        if let Some(mut own) = self.text.overlay(id) {
            self.copy_reshaped_texts(&side.engine.model, &mut own); // cubes the side reshapes (Dec 6)
        }
        self.feed_texts(&mut side.engine, Some(id)).map_err(engine_err)?;
        side.engine.create_overlay_at(id);
        let sid = self.next_side;
        self.next_side += 1;
        self.sides.insert(sid, side);
        Ok((id, Some(sid)))
    }

    /// Refuse a commit that writes about `bytes` when the model's disk has no room for it (disk.rs).
    pub(crate) fn disk_room(&self, bytes: u64) -> Res<()> {
        self.persist.as_ref().map_or(Ok(()), |p| crate::disk::room(p.dir(), bytes))
    }

    fn new_id(&mut self) -> Res<String> {
        let next = self.next.get_mut();
        if let Some(p) = self.persist.as_mut() {
            p.reserve(*next as u64).map_err(|e| crate::api::ApiError {
                kind: "DiskFull",
                problem: format!("The sandbox's number could not be saved, so no sandbox was opened: {e}."),
                options: vec![],
                suggestion: Some("Nothing was changed, and reads go on as usual. Tell the person running the server to free space on the model's disk; then make this call again.".into()),
            })?;
        }
        let id = format!("sb{next}");
        *next += 1;
        Ok(id)
    }

    // ----- 5. create_sandbox -------------------------------------------------------------------
    /// Whether a plain `create_sandbox` (no from_sandbox, revert_version or restore_version) can run with the
    /// model held shared (docs/create-sandbox-alongside.md): its number is already reserved in
    /// the log, with room for the others that may open beside it (the model held alone keeps
    /// RESERVE_AHEAD reserved, `absorb_fresh`).
    pub fn can_create_shared(&self, args: &Map<String, Value>) -> bool {
        if std::env::var("NIISA_CREATE_ALONE").is_ok_and(|v| v == "1") {
            return false;
        }
        let plain = |k: &str| !args.get(k).is_some_and(|v| truthy(Some(v)) || (k != "from_sandbox" && !v.is_null()));
        plain("from_sandbox") && plain("revert_version") && plain("restore_version") && self.number_reserved(CREATE_ROOM)
    }

    /// Whether the next sandbox number and `room` after it are reserved in the log.
    fn number_reserved(&self, room: u64) -> bool {
        let next = self.next.load(std::sync::atomic::Ordering::Relaxed) as u64;
        self.persist.as_ref().is_none_or(|p| next + room < p.reserved())
    }

    /// A plain `create_sandbox` with the model held shared (docs/create-sandbox-alongside.md):
    /// a number from the reserved block, an empty overlay over the base as it is now (it waits
    /// apart, and its version is pinned, when the model is next held alone), and the sandbox
    /// added to the list. Answers as `create_sandbox` does.
    pub fn create_sandbox_shared(&self, args: &Map<String, Value>) -> Res<Value> {
        use std::sync::atomic::Ordering;
        let name = args.get("name").filter(|n| truthy(Some(n))).map(as_str);
        let reserved = self.persist.as_ref().map_or(u64::MAX, |p| p.reserved());
        let n = if std::env::var("NIISA_TEST_SAME_NUMBER").is_ok() {
            // tests: the planted bug, a number read and then stored, so two opens can share it
            let n = self.next.load(Ordering::Relaxed);
            std::thread::sleep(std::time::Duration::from_millis(5));
            self.next.store(n + 1, Ordering::Relaxed);
            n
        } else {
            let mut n = self.next.load(Ordering::Relaxed);
            loop {
                if n as u64 >= reserved {
                    return Err(api_err("Too many sandboxes are being opened at once.", vec![], "Open it again in a moment."));
                }
                match self.next.compare_exchange_weak(n, n + 1, Ordering::Relaxed, Ordering::Relaxed) {
                    Ok(_) => break n,
                    Err(now) => n = now,
                }
            }
        };
        let sid = format!("sb{n}");
        let overlay = self.engine.create_fresh_overlay();
        self.text.create_fresh_overlay(overlay);
        let sb_name = name.unwrap_or_else(|| sid.clone());
        self.sandboxes.push(Sandbox {
            id: sid.clone(),
            name: sb_name.clone(),
            parent: "base".to_string(),
            base_version: self.version,
            overlay,
            work: std::sync::Mutex::new(crate::api::Work { contested: Vec::new(), labels_back: Vec::new(), writes: Ordered::default(), ops: HashMap::new(), validated: None, patterns: self.patterns.clone(), spread_here: HashSet::new(), brought: None, summed: 0 }),
            call: Default::default(),
            subsets: self.copy_subsets(),
            structure: Vec::new(),
            side: None,
            opened: std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).map_or(0, |d| d.as_secs()),
            by: crate::sessions::caller().0,
        });
        let mut result = Map::new();
        result.insert("context".into(), self.context(None, Some(&sid))?);
        result.insert("sandbox".into(), json!(sid));
        result.insert("name".into(), json!(sb_name));
        result.insert("branched_from".into(), json!("base"));
        result.insert("writes".into(), json!(0));
        Ok(Value::Object(result))
    }

    /// Take in the sandboxes opened beside other calls (the model held alone, before anything
    /// changes): their overlays join the engine's and the text store's, each version pinned; and
    /// keep sandbox numbers reserved ahead for the next ones.
    pub fn absorb_fresh(&mut self) {
        self.engine.absorb_fresh();
        self.text.absorb_fresh();
        if !self.number_reserved(CREATE_ROOM) {
            let next = *self.next.get_mut() as u64;
            if let Some(p) = self.persist.as_mut() {
                if let Err(e) = p.reserve(next + RESERVE_AHEAD) {
                    // Nothing depends on it yet: opening a sandbox reserves its own, or says why not.
                    crate::log::event(crate::log::Level::Warn, "numbers_not_reserved", json!({"problem": e}));
                }
            }
        }
    }

    pub fn create_sandbox(&mut self, args: &Map<String, Value>) -> Res<Value> {
        let name = args.get("name").filter(|n| truthy(Some(n))).map(as_str);
        let from = args.get("from_sandbox").filter(|f| truthy(Some(f))).map(as_str);
        let revert = args.get("revert_version").filter(|r| !r.is_null());
        let restore = args.get("restore_version").filter(|r| !r.is_null());
        if restore.is_some() && (from.is_some() || revert.is_some() || args.get("rename_to").is_some_and(|r| !r.is_null())) {
            return Err(api_err("Give restore_version alone: the sandbox holds the whole model as it was at that version.",
                               vec!["restore_version".into()], "Restore into a fresh sandbox, then write further changes into it."));
        }
        // Dec 8: history older than the cutoff is gone (persist::history_days).
        let floor = self.history_floor;
        let past_cutoff = |what: String, oldest: u64| api_err(
            format!("{what}: history older than {} days is not kept, and versions up to {floor} have none.", crate::persist::history_days()),
            vec![format!("{oldest}")],
            format!("The oldest version kept is {oldest}; activity lists the commits after it."));
        if let Some(v) = revert.and_then(|r| r.as_u64()).filter(|v| *v <= floor && *v > 0) {
            return Err(past_cutoff(format!("Version {v} can no longer be undone"), floor + 1));
        }
        if let Some(v) = restore.and_then(|r| r.as_u64()).filter(|v| *v < floor) {
            return Err(past_cutoff(format!("The model can no longer be restored to version {v}"), floor));
        }
        if let Some(r) = restore {
            let version = as_int(r, "restore_version")?;
            if version < 0 || version as u64 >= self.version {
                let options: Vec<String> =
                    if self.version == 0 { vec!["(nothing committed yet)".into()] }
                    else if floor >= self.version { vec!["(no history kept: every commit is older than the cutoff)".into()] }
                    else { (floor..self.version).map(|v| v.to_string()).collect() };
                return Err(api_err(format!("There is no earlier version {version} to restore; the base is at version {}.", self.version), options,
                                   "Pick a version before the current one (activity lists them); 0 is the model as it was loaded."));
            }
        }
        if from.is_some() && revert.is_some() {
            return Err(api_err("Give from_sandbox or revert_version, not both.", vec!["from_sandbox".into(), "revert_version".into()],
                               "Revert into a fresh sandbox, then write further changes into it."));
        }
        let rename_to = args.get("rename_to").filter(|r| !r.is_null());
        if let Some(rt) = rename_to {
            if revert.is_none() {
                return Err(api_err("rename_to goes with revert_version.", vec!["revert_version".into()],
                                   "Pass rename_to with revert_version, to restore a deleted object under a new name."));
            }
            if !rt.as_object().is_some_and(|m| m.values().all(|v| v.as_str().is_some_and(|v| !v.trim().is_empty()))) {
                return Err(api_err(format!("rename_to must map names to new names, not {}.", py_repr(rt)), vec!["rename_to".into()],
                                   r#"Write rename_to like {"Orders": "Orders 2026"}: the deleted object's name, then the name it comes back under."#));
            }
        }
        let empty_map = Map::new();
        let rename_to = rename_to.and_then(|r| r.as_object()).unwrap_or(&empty_map);
        let sid = self.new_id()?;
        let mut skipped = Vec::new();
        let (sb_name, parent, writes, patterns, spread_here) = if let Some(from) = &from {
            // Dec 6 (api.py): a copy rebases the parent's changes over the current base, so the
            // clash check of a refresh applies (a stale delete again duplicated a deleted name).
            let pi = self.sandbox_index(from)?;
            self.structure_clashes(pi)?;
            let p = &self.sandboxes[pi];
            let pw = p.work();
            let mut patterns = (*self.patterns).clone();
            for k in &pw.spread_here {
                patterns.insert(k.clone(), pw.patterns[k].clone());
            }
            (name.unwrap_or_else(|| sid.clone()), p.id.clone(), pw.writes.clone(), std::sync::Arc::new(patterns), pw.spread_here.clone())
        } else if let Some(r) = revert {
            let version = as_int(r, "revert_version")?;
            let (undo, s) = self.revert_writes(version)?;
            skipped = s;
            // api.py create_sandbox (Dec 5): an undo of an undo is refused
            let about = self.commit_about.get(&(version as u64));
            let field = |k: &str| about.and_then(|a| a.get(k)).and_then(|w| w.as_str()).map(str::to_string);
            if let Some((what, again)) = field("reverts").map(|w| (format!("undid version {w}"), format!("version {w}'s changes")))
                .or_else(|| field("restores").map(|w| (format!("restored version {w}"), format!("the changes after version {w}")))) {
                let tail = if (version as u64) < self.version { format!(" (it also takes back what changed after version {version}).") } else { ".".into() };
                return Err(api_err(
                    format!("Version {version} {what}; undoing it would make {again} again, which an undo cannot do safely (what it deleted, added or changed since may clash)."),
                    vec![format!("restore_version {}", version - 1)],
                    format!("restore_version {} gives the model as it was just before version {version}{tail}", version - 1),
                ));
            }
            let label = py_str(r).unwrap_or_default();
            (name.unwrap_or_else(|| format!("revert v{label}")), format!("revert of version {label}"), undo, self.patterns.clone(), HashSet::new())
        } else if let Some(r) = restore {
            let version = as_int(r, "restore_version")?;
            (name.unwrap_or_else(|| format!("restore v{version}")), format!("restore of version {version}"), self.restore_writes(version as u64)?,
             self.patterns.clone(), HashSet::new())
        } else {
            (name.unwrap_or_else(|| sid.clone()), "base".to_string(), Ordered::default(), self.patterns.clone(), HashSet::new())
        };
        let mut structure_skipped = Vec::new();
        let mut kept = Vec::new();
        let mut ops: Vec<Value> = if let Some(from) = &from {
            self.sandboxes[self.sandbox_index(from)?].structure.clone()
        } else if let Some(r) = revert {
            self.revert_structure(as_int(r, "revert_version")?, &mut structure_skipped, &mut kept, rename_to)?
        } else {
            Vec::new()
        };
        let put_back = ops.len();
        let mut deleted = Vec::new();
        let mut undone = 0;
        if let Some(r) = restore {
            // api.py _restore_sandbox: the walk back runs in a sandbox holding the structure alone
            let version = as_int(r, "restore_version")?;
            let mut built = self.replay_ops(&[], &Ordered::default(), None, false, None, false)?;
            let (subsets, structure) = (std::mem::take(&mut built.subsets), std::mem::take(&mut built.structure));
            let (overlay, side) = self.install_overlay(&Ordered::default(), built.side.take())?;
            self.sandboxes.push(Sandbox {
                id: sid.clone(),
                name: sb_name.clone(),
                parent: parent.clone(),
                base_version: self.version,
                overlay,
                work: std::sync::Mutex::new(crate::api::Work { contested: Vec::new(), labels_back: Vec::new(),
                    writes: Ordered::default(), ops: HashMap::new(), validated: None, patterns: self.patterns.clone(), spread_here: HashSet::new(), brought: None, summed: 0 }),
                call: Default::default(),
                subsets,
                structure,
                side,
                opened: 0,
                by: crate::sessions::caller().0,
            });
            let walked = self.restore_back_to(&sid, version);
            let probe = self.sandboxes.iter().find(|x| x.id == sid).map(|x| x.structure.iter().map(crate::structure::without_was).collect());
            self.discard_sandbox(&json!(sid))?;
            (deleted, undone) = walked?;
            ops = probe.unwrap_or_default();
        }
        if let Some(r) = revert {
            let version = as_int(r, "revert_version")?;
            if self.structure_history.iter().any(|h| h["version"].as_i64() == Some(version) && crate::structure::is_add_op(h)) {
                // api.py create_sandbox (Dec 5): what the version added is deleted by the delete
                // tools, so their checks apply, in a sandbox holding the structure alone; the
                // revert's values then go onto the result.
                let mut built = self.replay_ops(&ops, &Ordered::default(), None, false, None, false)?;
                let (subsets, structure) = (std::mem::take(&mut built.subsets), std::mem::take(&mut built.structure));
                let (overlay, side) = self.install_overlay(&Ordered::default(), built.side.take())?;
                self.sandboxes.push(Sandbox {
                    id: sid.clone(),
                    name: sb_name.clone(),
                    parent: parent.clone(),
                    base_version: self.version,
                    overlay,
                    work: std::sync::Mutex::new(crate::api::Work { contested: Vec::new(), labels_back: Vec::new(),
                        writes: Ordered::default(), ops: HashMap::new(), validated: None, patterns: self.patterns.clone(), spread_here: HashSet::new(), brought: None, summed: 0 }),
                    call: Default::default(),
                    subsets,
                    structure,
                    side,
                    opened: 0,
                    by: crate::sessions::caller().0,
                });
                let undone = self.undo_additions(&sid, version, &mut kept);
                let probe = self.sandboxes.iter().find(|x| x.id == sid).map(|x| x.structure.iter().map(crate::structure::without_was).collect());
                self.discard_sandbox(&json!(sid))?;
                deleted = undone?;
                ops = probe.unwrap_or_default();
            }
        }
        // The writes are keyed under the parent's model (from_sandbox) or the base's.
        let old = match &from {
            Some(f) => Some(self.sandboxes[self.sandbox_index(f)?].overlay),
            None => None,
        };
        // A sandbox made from the base with no writes (restore_version that only takes structure
        // back, Dec 6): its cells are the base engine's, so its engine may be derived from it,
        // as a restructure's is (it was built from every input again, with its text after).
        let from_engine = old.is_none() && writes.is_empty();
        // Dec 7: what a remove dropped comes back with its dimension (api.py _bring_back), into
        // the engine as it is built (Dec 8)
        let back = if let Some(r) = revert {
            let v = as_int(r, "revert_version")? as u64;
            Some(crate::structure::BringBack { since: v - 1, only: Some(v), op_id: format!("revert-v{}", py_str(r).unwrap_or_default()) })
        } else if let Some(r) = restore {
            let v = as_int(r, "restore_version")? as u64;
            Some(crate::structure::BringBack { since: v, only: None, op_id: format!("restore-v{v}") })
        } else {
            None
        };
        let back = back.filter(|b| self.set_aside.range(b.since + 1..).next().is_some());
        // a copy of a sandbox that brought cells back brings them back too (Dec 8)
        let back = match &from {
            Some(f) => self.sandboxes[self.sandbox_index(f)?].work().brought.as_ref().map(|b| b.0.clone()),
            None => back,
        };
        // Dec 26: a revert putting deleted elements back (with no rule to work out again) brings
        // them back empty on the derive path; their values are written after (Api::write_back).
        let fast_back = from.is_none() && revert.is_some() && back.is_none() && deleted.is_empty() && self.put_back_fast(&ops, &writes);
        let none = Ordered::default();
        let built = if fast_back { self.replay_ops_with(&ops, &none, old, true, None, false, None) } else { self.replay_ops_with(&ops, &writes, old, from_engine, None, false, back.as_ref()) };
        *self.compiled.ahead.lock().unwrap() = None;
        let mut built = built?;
        let back_values = if fast_back { Some(built.mv.writes(&writes).0) } else { None };
        let (brought, brought_texts) = (built.brought, built.brought_texts);
        let mut copied = std::mem::take(&mut built.writes);
        // Dec 5 (api.py): a copy of a sandbox opened before deletes the base committed since leaves
        // out its writes to the deleted objects, as a refresh of it would.
        let mut dropped: Vec<Value> = Vec::new();
        if let Some(f) = &from {
            let since = self.sandboxes[self.sandbox_index(f)?].base_version;
            if since != self.version {
                dropped = self.drop_deleted_writes(&ops, &writes, old, &mut built, &mut copied, since, false, back.as_ref())?;
            }
        }
        let (subsets, structure) = (std::mem::take(&mut built.subsets), std::mem::take(&mut built.structure));
        let writes = copied;
        let (patterns, spread_here) = if built.mv.is_same() {
            (patterns, spread_here)
        } else {
            // api.py _move_spreads: the base's patterns, and the parent's own spreads moved by name.
            let mut out = (*self.patterns).clone();
            let mut moved = HashSet::new();
            for k in &spread_here {
                if let Some(p) = patterns.get(k) {
                    if let (Some(to), Some(p)) = (built.mv.key(k), built.mv.pattern(k.0, p)) {
                        out.insert(to.clone(), p);
                        moved.insert(to);
                    }
                }
            }
            (std::sync::Arc::new(out), moved)
        };
        let (overlay, side) = self.install_overlay(&writes, built.side.take())?;
        let only_subsets = structure[..put_back.min(structure.len())].iter().all(crate::structure::is_subset_op);
        self.sandboxes.push(Sandbox {
            id: sid.clone(),
            name: sb_name.clone(),
            parent: parent.clone(),
            base_version: self.version,
            overlay,
            work: std::sync::Mutex::new(crate::api::Work { contested: Vec::new(), labels_back: Vec::new(), writes, ops: HashMap::new(), validated: None, patterns, spread_here,
                                                            brought: back.filter(|_| brought > 0).map(|b| (b, brought)), summed: built.summed }),
            call: Default::default(),
            subsets,
            structure,
            side,
            opened: std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).map_or(0, |d| d.as_secs()),
            by: crate::sessions::caller().0,
        });
        if let Some(values) = back_values {
            let si = self.sandboxes.len() - 1;
            let op_id = json!(format!("revert-v{}", revert.map(py_str).unwrap_or_default().unwrap_or_default()));
            if let Err(e) = self.write_back(si, &values, &op_id) {
                let _ = self.discard_sandbox(&json!(sid));
                return Err(e);
            }
        }
        let n_writes = self.sandboxes.last().unwrap().work().writes.len();
        let mut result = Map::new();
        result.insert("context".into(), self.context(None, Some(&sid))?);
        result.insert("sandbox".into(), json!(sid));
        result.insert("name".into(), json!(sb_name));
        result.insert("branched_from".into(), json!(parent));
        result.insert("writes".into(), json!(n_writes));
        if brought > 0 {
            result.insert("brought_back".into(), json!(brought));
        }
        let n_structure = self.sandboxes.last().unwrap().structure.len();
        if n_structure > 0 {
            result.insert("structure_changes".into(), json!(n_structure));
        }
        if !dropped.is_empty() {
            let n = dropped.len();
            result.insert("writes_dropped".into(), Value::Array(dropped.into_iter().take(MAX_ROWS as usize).collect()));
            result.insert("note".into(), json!(format!("{n} write{} of {} went to objects deleted since it opened and are not copied (listed in writes_dropped).",
                                                       if n == 1 { "" } else { "s" }, from.as_deref().unwrap_or_default())));
        }
        if let Some(r) = restore {
            let version = as_int(r, "restore_version")?;
            let n_values = self.restore_writes(version as u64)?.len() + brought + brought_texts;
            let mut note = format!("Holds the model as it was at version {version}: {undone} definition change{} since then taken back, {n_values} cell{} changed since then at their values then.",
                                   if undone == 1 { "" } else { "s" }, if n_values == 1 { "" } else { "s" });
            if !deleted.is_empty() {
                let n = deleted.len();
                note += &format!(" Deletes the {n} addition{} made since then (structure_deleted), as delete_cube, delete_element and the others do.",
                                 if n == 1 { "" } else { "s" });
                result.insert("structure_deleted".into(), Value::Array(deleted));
            }
            note += &format!(" Review with diff_sandbox, then commit_sandbox: the model becomes as at version {version}, as a new version; history keeps everything since, so the restore can itself be restored past.");
            result.insert("note".into(), json!(note));
            return Ok(Value::Object(result));
        }
        if let Some(r) = revert {
            let label = py_str(r).unwrap_or_default();
            let mut note = format!("Holds the values from before version {label} for {} cells. Review with diff_sandbox, then commit_sandbox to roll back.", n_writes + brought);
            result.insert("note".into(), Value::Null);
            if !skipped.is_empty() {
                note += &format!(" {} cells changed again after that version and were left as they are.", skipped.len());
                result.insert("skipped".into(), Value::Array(skipped.into_iter().take(20).collect()));
            }
            if put_back > 0 {
                note += &format!(" Puts back {put_back} {} changed by that version.", if only_subsets { "subset definitions" } else { "definitions" });
            }
            if !structure_skipped.is_empty() {
                let what = if structure_skipped.iter().all(|x| x.get("subset").is_some()) { "subsets" } else { "definitions" };
                note += &format!(" {} {what} changed again later and were left as they are.", structure_skipped.len());
                result.insert("structure_skipped".into(), Value::Array(structure_skipped));
            }
            if !deleted.is_empty() {
                let n = deleted.len();
                note += &format!(" Deletes the {n} addition{} that version made (structure_deleted), as delete_cube, delete_element and the others do.",
                                 if n == 1 { "" } else { "s" });
                result.insert("structure_deleted".into(), Value::Array(deleted));
            }
            if !kept.is_empty() {
                let n = kept.len();
                note += &format!(" Keeps {n} addition{} of that version that later versions changed or wrote to (structure_kept); their cells that version wrote are emptied.",
                                 if n == 1 { "" } else { "s" });
                result.insert("structure_kept".into(), Value::Array(kept));
            }
            let later = self.later_values(self.sandboxes.len() - 1, as_int(r, "revert_version")? as u64)?;
            if !later.is_empty() {
                let n = later.len();
                note += &format!(" Rounds, moves or clears {n} value{} written after that version (later_values_changed, with the version that wrote each): commit only if that is meant.",
                                 if n == 1 { "" } else { "s" });
                result.insert("later_values_changed".into(), Value::Array(later.into_iter().take(20).collect()));
            }
            result.insert("note".into(), json!(note));
        }
        Ok(Value::Object(result))
    }

    /// Dec 5 (api.py _later_values): base values written after `version` that an undo's structure
    /// changes round, move or clear (its #retyped, #grown and #deleted writes), so the answer
    /// names them, not only the diff. Those writes keep the base's cell ids.
    fn later_values(&self, si: usize, version: u64) -> Res<Vec<Value>> {
        let special = [json!(crate::api::RETYPED), json!(crate::api::GROWN), json!(crate::api::DELETED)];
        let cube_names: Vec<String> = self.meta.cubes.iter().map(|c| c.name.clone()).collect();
        let mut found: Vec<(CellKey, Option<In>)> = self.sandboxes[si].work().writes.iter()
            .filter(|(k, w)| special.contains(&w.op_id) && k.0 < cube_names.len() && self.meta.cubes[k.0].dims.len() == k.1.len())
            .map(|(k, w)| (k.clone(), w.value.clone())).collect();
        if found.is_empty() {
            return Ok(Vec::new());
        }
        sort_keys(&cube_names, &mut found);
        let keys: Vec<CellKey> = found.iter().map(|(k, _)| k.clone()).collect();
        let mut lasts: Vec<Option<u64>> = keys.iter().map(|k| self.history.get(k).and_then(|e| e.last()).map(|e| e.version)).collect();
        for load in &self.loads {
            for (l, x) in lasts.iter_mut().zip(load.last_versions(&keys).map_err(internal)?) {
                *l = (*l).max(x);
            }
        }
        let mut out_rows = Vec::new();
        for ((k, after), last) in found.into_iter().zip(lasts) {
            let Some(last) = last.filter(|&l| l > version) else { continue };
            let now = self.value(None, k.0, &k.1);
            let same = match (now.clone().map(v_in).transpose()?, after.as_ref()) {
                (None, None) => true,
                (Some(In::Num(a)), Some(In::Num(b))) => a.cmp_value(b) == std::cmp::Ordering::Equal,
                (Some(In::Text(a)), Some(In::Text(b))) => a == *b,
                _ => false,
            };
            if same {
                continue;
            }
            out_rows.push(json!({"cube": cube_names[k.0], "cell": self.names(k.0, &k.1), "now": out(now), "after_undo": out_in(after.as_ref()), "written_in": last}));
        }
        Ok(out_rows)
    }

    /// api.py _restore_sandbox: every cell changed after `version`, at its value then (the old value
    /// of its first change after it), in model order.
    fn restore_writes(&self, version: u64) -> Res<Ordered<Write>> {
        let mut first: BTreeMap<CellKey, (u64, Option<V>)> = BTreeMap::new();
        for (key, entries) in self.history.iter() {
            if let Some(e) = entries.iter().find(|e| e.version > version) {
                first.insert(key.clone(), (e.version, e.old));
            }
        }
        for v in version + 1..=self.version {
            for load in &self.loads {
                let at = load.at_version(v);
                if at.is_empty() {
                    continue;
                }
                let olds = load.entries_of(&at).map_err(internal)?;
                let coords = load.coords_of(&at).map_err(internal)?;
                for (coord, (old, _)) in coords.into_iter().zip(olds) {
                    let Some(coord) = coord else { continue };
                    let key = (load.cube, coord);
                    if first.get(&key).map_or(true, |(fv, _)| *fv > v) {
                        first.insert(key, (v, old));
                    }
                }
            }
        }
        let mut out = Ordered::default();
        for (key, (_, old)) in first {
            let value = old.map(v_in).transpose()?;
            let now = self.value(None, key.0, &key.1).map(v_in).transpose()?;
            let same = match (&now, &value) {  // not one it already has
                (None, None) => true,
                (Some(In::Num(a)), Some(In::Num(b))) => a.cmp_value(b) == std::cmp::Ordering::Equal,
                (Some(In::Text(a)), Some(In::Text(b))) => a == b,
                _ => false,
            };
            if !same {
                out.insert(key, Write { value, op_id: json!(format!("restore-v{version}")) });
            }
        }
        Ok(out)
    }

    /// Writes that put back the values from before a commit, for cells no later commit changed.
    fn revert_writes(&self, version: i64) -> Res<(Ordered<Write>, Vec<Value>)> {
        if version < 1 || version as u64 > self.version {
            let options: Vec<String> =
                if self.version == 0 { vec!["(nothing committed yet)".into()] } else { (1..=self.version).map(|v| v.to_string()).collect() };
            return Err(api_err(
                format!("There is no committed version {version}; the base is at version {}.", self.version),
                options,
                "Pick a version from commit_sandbox results or explain_cell history.",
            ));
        }
        let v = version as u64;
        // The cells the commit changed, with their old values, by cube and cell (api.py _history_in_order).
        let mut found: Vec<(CellKey, Option<V>)> =
            self.history.iter().filter_map(|(key, entries)| entries.iter().find(|e| e.version == v).map(|e| (key.clone(), e.old))).collect();
        for load in &self.loads {
            let at = load.at_version(v);
            let olds = load.entries_of(&at).map_err(internal)?;
            let coords = load.coords_of(&at).map_err(internal)?;
            found.extend(coords.into_iter().zip(olds).filter_map(|(coord, (old, _))| coord.map(|c| ((load.cube, c), old))));
        }
        found.sort_unstable_by(|a, b| a.0.cmp(&b.0));
        // the last change of every cell, each load's history matched against them all at once
        let keys: Vec<CellKey> = found.iter().map(|(k, _)| k.clone()).collect();
        let mut lasts: Vec<Option<u64>> = keys.iter().map(|k| self.history.get(k).and_then(|e| e.last()).map(|e| e.version)).collect();
        for load in &self.loads {
            for (l, x) in lasts.iter_mut().zip(load.last_versions(&keys).map_err(internal)?) {
                *l = (*l).max(x);
            }
        }
        let mut undo = Ordered::default();
        let mut skipped = Vec::new();
        for ((key, old), last) in found.into_iter().zip(lasts) {
            let last = last.unwrap_or(v);
            if last != v {
                skipped.push(json!({"cube": self.meta.cubes[key.0].name, "cell": self.names(key.0, &key.1), "changed_again_in": last}));
                continue;
            }
            let old = old.map(v_in).transpose()?;
            undo.insert(key, Write { value: old, op_id: json!(format!("revert-v{version}")) });
        }
        Ok((undo, skipped))
    }

    /// A cell's committed changes in version order: its history and the loads that changed it.
    pub(crate) fn cell_history(&self, key: &CellKey) -> Res<Vec<HistEntry>> {
        let mut out: Vec<HistEntry> = self.history.get(key).cloned().unwrap_or_default();
        for load in &self.loads {
            for i in load.range(key.0, &key.1).map_err(internal)? {
                out.push(load.hist_entry(i).map_err(internal)?);
            }
        }
        out.sort_by_key(|e| e.version);
        Ok(out)
    }

    // ----- 6. write_cells ----------------------------------------------------------------------
    pub fn write_cells(&mut self, args: &Map<String, Value>) -> Res<Value> {
        if !truthy(args.get("cube")) {
            return Err(api_err("write_cells needs a cube.", self.seen_cube_names(), "Name the cube to write to."));
        }
        match args.get("sandbox") {
            None | Some(Value::Null) => self.write_and_commit(args),
            Some(s) => {
                let sid = as_str(s);
                self.write_in(&sid, args, false)
            }
        }
    }

    /// Write into a sandbox. With `direct` (write_cells without a sandbox) the sandbox is a
    /// fresh private one: the same checks run, but the values go straight to the base, with
    /// the history and version a commit records, instead of into the sandbox and then again at
    /// commit.
    fn write_in(&mut self, sid: &str, args: &Map<String, Value>, direct: bool) -> Res<Value> {
        match self.plan_write(sid, args, direct)? {
            Planned::Done(v) => Ok(v),
            Planned::Apply(p) => {
                let big = direct && p.planned.len() >= RELEASE_AFTER_CELLS; // a sandbox write releases in apply_planned_in
                let done = self.apply_planned(p, direct);
                if big {
                    crate::memory::release_freed();
                }
                done
            }
        }
    }

    /// write_cells or copy_slice into a sandbox with the model held only shared (concurrency
    /// Step E, step 4: Server::can_share sends only sandboxes without a Side of their own here).
    /// The sandbox's call lock is held for the whole call.
    pub fn write_shared(&self, tool: &str, args: &Map<String, Value>) -> Res<Value> {
        if !truthy(args.get("cube")) {
            return Err(if tool == "copy_slice" {
                api_err("copy_slice needs a cube.", self.seen_cube_names(), "Name the cube to copy in.")
            } else {
                api_err("write_cells needs a cube.", self.seen_cube_names(), "Name the cube to write to.")
            });
        }
        let sid = as_str(args.get("sandbox").unwrap_or(&Value::Null));
        let sb = self.sandbox(&sid)?;
        let _turn = sb.call.lock().unwrap_or_else(|e| e.into_inner());
        if tool == "copy_slice" { self.copy_slice_in(&sid, args) } else { self.write_cells_in(&sid, args) }
    }

    /// write_cells into a sandbox, with the model held only shared (concurrency Step E); the
    /// caller holds the sandbox's call lock.
    fn write_cells_in(&self, sid: &str, args: &Map<String, Value>) -> Res<Value> {
        match self.plan_write(sid, args, false)? {
            Planned::Done(v) => Ok(v),
            Planned::Apply(p) => self.apply_planned_in(p),
        }
    }

    /// write_in's checks: the cells and values to write, nothing changed yet.
    fn plan_write(&self, sid: &str, args: &Map<String, Value>, direct: bool) -> Res<Planned> {
        let si = self.sandbox_index(sid)?;
        let op_id = args.get("op_id").cloned().unwrap_or(Value::Null);
        if truthy(Some(&op_id)) {
            if let Some(done) = self.sandboxes[si].work().ops.get(&op_key(&op_id)).cloned() {
                let mut r = done.as_object().unwrap().clone();
                r.insert("replayed".into(), json!(true));
                return Ok(Planned::Done(Value::Object(r)));
            }
        }
        let mode_v = args.get("mode").cloned().unwrap_or(json!("set"));
        let mode = mode_v.as_str().filter(|m| WRITE_MODES.contains(m)).ok_or_else(|| {
            api_err(
                format!("Unknown mode {}.", py_repr(&mode_v)),
                WRITE_MODES.iter().map(|m| m.to_string()).collect(),
                "Use 'set' to make each cell or total equal the value, 'add' to add the value to what is there, \
or 'scale' to multiply what is there by the value.",
            )
        })?;
        let mut spread = args.get("spread").cloned().unwrap_or(Value::Null);
        if mode == "scale" && spread.is_null() {
            spread = json!("proportional"); // scaling a total keeps its shape
        }
        let shape_from = args.get("shape_from").filter(|s| truthy(Some(s)));
        if shape_from.is_some() && spread != json!("proportional") {
            return Err(api_err("shape_from only applies to a proportional spread.", vec!["proportional".into()],
                               "Pass spread='proportional' together with shape_from."));
        }
        let c = self.cube(args.get("cube").unwrap())?;
        let none = Vec::new();
        let cells = args.get("cells").and_then(|x| x.as_array()).unwrap_or(&none);
        if cells.is_empty() || cells.len() > if self.loading { crate::dimload::WRITE } else { 1000 } {
            return Err(api_err(format!("write_cells takes 1 to 1000 cells, not {}.", cells.len()), vec![], "Split the write into batches."));
        }
        let overlay = self.sandboxes[si].overlay;
        let mut planned: Ordered<Option<In>> = Ordered::default();
        let mut spreads: Vec<Map<String, Value>> = Vec::new();
        let mut patterns: Vec<(CellKey, Pattern)> = Vec::new();
        let rights = self.cube_rights_of(c); // security step 2: every cell written needs write
        for item in cells {
            let Some(obj) = item.as_object().filter(|o| o.contains_key("cell") && o.contains_key("value")) else {
                return Err(api_err("Each item must have 'cell' and 'value'.", vec!["cell".into(), "value".into()],
                                   r#"Give items like {"cell": {"Account": "Sales", ...}, "value": "100.00"}."#));
            };
            let coord = self.coord(c, &obj["cell"])?;
            if let Some(r) = rights.as_ref().filter(|r| r.level(&coord) < 2) {
                return Err(self.unwritable_cell(c, &coord, r));
            }
            let value = &obj["value"];
            let key: CellKey = (c, coord.clone());
            if self.model().cell_type(c, &coord).text {
                // api.py _check_text_write: text takes mode 'set' on leaf cells only.
                if !self.model().is_leaf_coord(c, &coord) {
                    return Err(api_err(format!("Cell {} is a text total; text does not consolidate, so totals cannot be written or spread.",
                                               self.label(c, &coord)), vec![], "Write the text to leaf cells, one per cell."));
                }
                if mode != "set" {
                    return Err(api_err(format!("Cell {} holds text, which cannot take mode '{mode}'.", self.label(c, &coord)), vec!["set".into()],
                                       "Use mode 'set' with the full text; read the cell first to append to what is there."));
                }
                let v = self.check_value(c, &coord, value)?;
                planned.insert(key, v);
            } else if self.model().is_leaf_coord(c, &coord) {
                let mut number =
                    if mode == "scale" { self.check_input(c, &coord, None)? } else { self.check_input(c, &coord, py_str(value).as_deref())? };
                if mode == "add" || mode == "scale" {
                    let current = match planned.get(&key) {
                        Some(p) => p.as_ref().and_then(In::num).cloned(),
                        None => self.leaf_dec(overlay, c, &coord)?,
                    }
                    .unwrap_or_else(Dec::zero);
                    let next = if mode == "add" {
                        current.add(&number.clone().unwrap_or_else(Dec::zero))
                    } else {
                        let (float, scale) = self.type_of(c, &coord);
                        Self::scaled(&current, value, float, scale)?
                    };
                    number = self.check_input(c, &coord, Some(&next.to_py_string()))?;
                }
                planned.insert(key, number.map(In::Num));
            } else {
                let sb = &self.sandboxes[si];
                let (parts, shares, filled) = self.spread(sb, c, &coord, value, &spread, mode, shape_from)?;
                let denied = rights.as_ref().map_or(0, |r| parts.iter().filter(|(k, _)| r.level(k) < 2).count());
                if denied > 0 {
                    return Err(api_err(format!("The spread onto {} would change {denied} cells you may not write.", self.label(c, &coord)), vec![],
                                       "A spread changes every cell under the total, so it needs write on all of them. Write the cells you may write instead, or ask a model admin to change the grants."));
                }
                if let Some(shares) = shares {
                    patterns.push((key, Pattern { shares, version: None, method: spread.clone(), op_id: op_id.clone(), shape_from: shape_from.cloned() }));
                }
                let mut entry = Map::new();
                entry.insert("cell".into(), self.names(c, &coord));
                entry.insert("total_was".into(), out(self.value(Some(overlay), c, &coord)));
                let shown = if mode == "scale" { Some(parse_value(value)?) } else { self.spread_total(c, &coord, value)? };
                entry.insert("value".into(), shown.map_or(Value::Null, |d| json!(d.to_py_string())));
                entry.insert("method".into(), spread.clone());
                entry.insert("mode".into(), json!(mode));
                entry.insert("leaf_cells".into(), json!(parts.len()));
                entry.insert("new_cells".into(), json!(filled));
                entry.insert("cleared".into(), json!(parts.iter().filter(|p| p.1.is_none()).count()));
                if let Some(sf) = shape_from {
                    entry.insert("shape_from".into(), sf.clone());
                }
                spreads.push(entry);
                for (k, v) in parts {
                    planned.insert((c, k), v.map(In::Num));
                }
            }
        }
        // Every value, spread results included, must be storable before anything is applied (text
        // was checked as it was read, and is never spread).
        for (k, v) in planned.iter().filter(|(_, v)| !matches!(v, Some(In::Text(_)))) {
            self.recheck(k.0, &k.1, v.as_ref())?;
        }
        if self.meta.cubes[c].of.is_some() {
            let values = self.texts_with(Some(overlay), c, planned.iter().map(|(k, v)| (&k.1, v.as_ref())));
            if let Some((problem, suggestion)) = self.alias_problem(c, &values) {
                return Err(data_err(problem, suggestion));
            }
        }
        let _ = direct;
        Ok(Planned::Apply(PlannedWrite { si, sid: sid.to_string(), c, planned, spreads, patterns, op_id, extra: Map::new() }))
    }

    /// The checks shared by both paths of a planned write: each cell's value before it, the
    /// written cells a rule with stet calculates (4b.2c: checked once the write is applied, and if
    /// the rule does not stet there every cell written gets its input back; clearing a held input
    /// is always allowed, the rule then calculates the cell), and the inputs to put back.
    #[allow(clippy::type_complexity)]
    fn before_write(&self, overlay: u32, c: usize, planned: &Ordered<Option<In>>) -> (Vec<Option<V>>, Vec<CellKey>, Vec<(CellKey, Option<In>)>) {
        let before: Vec<Option<V>> = planned.iter().map(|(k, _)| self.value(Some(overlay), c, &k.1)).collect();
        let check: Vec<CellKey> = planned.iter().filter(|(k, v)| v.is_some() && self.held_rule(c, &k.1).is_some()).map(|(k, _)| k.clone()).collect();
        let held: Vec<(CellKey, Option<In>)> = if check.is_empty() {
            Vec::new()
        } else {
            planned.iter().map(|(k, _)| (k.clone(), self.stored_input(Some(overlay), c, &k.1))).collect()
        };
        (before, check, held)
    }

    /// Apply checked writes and answer as write_cells does (api.py _apply_planned); `extra` goes
    /// after op_id. With `direct`, straight to the base as one commit; else into the sandbox
    /// (`apply_planned_in`, which needs the model only shared).
    fn apply_planned(&mut self, p: PlannedWrite, direct: bool) -> Res<Value> {
        if !direct {
            return self.apply_planned_in(p);
        }
        let PlannedWrite { si, sid, c, planned, spreads, mut patterns, op_id, extra } = p;
        let sid = sid.as_str();
        let overlay = self.sandboxes[si].overlay;
        let (before, check, held) = self.before_write(overlay, c, &planned);
        // As commit_sandbox does, but once: cells whose value does not change are skipped,
        // and history is recorded only after the base accepted the batch.
        let version = self.version + 1;
        let mut entries = Vec::new();
        for ((k, v), old) in planned.iter().zip(&before) {
            if same_value(*old, v.as_ref()) {
                continue;
            }
            entries.push((k.clone(), HistEntry { version, sandbox: sid.to_string(), op_id: op_id.clone(), old: *old, new: v.clone() }));
        }
        self.apply(None, entries.iter().map(|(k, e)| (k, e.new.as_ref())))?;
        self.check_stetted(None, c, &check, &held)?;
        self.refresh_aliases(c);
        let changed = entries.len();
        let spread: Vec<CellKey> = patterns.iter().map(|(k, _)| k.clone()).collect();
        let about = self.about_commit(version, None, &spread);
        self.index_cells(version, entries.iter().map(|(k, e)| (k.0, crate::activity::is_text(e), 1)));
        if self.persist.is_some() {
            let pats: Vec<(CellKey, Pattern)> =
                patterns.iter().map(|(k, p)| (k.clone(), Pattern { version: Some(version), ..p.clone() })).collect();
            let mut rec = self.commit_record(version, entries.iter().map(|(k, e)| (k, e)), pats.iter().map(|(k, p)| (k, p)));
            rec["about"] = about;
            self.pending = Some(rec);
        }
        for (k, entry) in entries {
            match self.history.get_mut(&k) {
                Some(list) => list.push(entry),
                None => self.history.insert(k, vec![entry]),
            }
        }
        self.version = version;
        // Release the private sandbox's share first, so the base map is not copied.
        self.sandboxes[si].work_mut().patterns = std::sync::Arc::new(HashMap::new());
        let base = std::sync::Arc::make_mut(&mut self.patterns);
        for (k, mut p) in patterns.drain(..) {
            p.version = Some(version);
            base.insert(k, p);
        }
        let committed = Some((version, changed));
        self.write_answer(c, sid, &op_id, extra, &planned, &before, spreads, None, committed)
    }

    /// A planned write into a sandbox: its overlays and its data state change, each under its own
    /// lock (concurrency Step E). Calls on one sandbox must not run it side by side: the plan
    /// read the sandbox as it was (Sandbox::call).
    fn apply_planned_in(&self, p: PlannedWrite) -> Res<Value> {
        if std::env::var("NIISA_TEST_SLOW_APPLY").is_ok() {
            std::thread::sleep(std::time::Duration::from_millis(20)); // tests: a gap between a write's plan and its apply
        }
        let PlannedWrite { si, sid, c, planned, spreads, patterns, op_id, extra } = p;
        let sid = sid.as_str();
        let overlay = self.sandboxes[si].overlay;
        let (before, check, held) = self.before_write(overlay, c, &planned);
        // Straight from the plan: a copy of every write first doubled a big spread's peak (Dec 5).
        self.apply_in(overlay, planned.iter().map(|(k, v)| (k, v.as_ref())))?;
        if let Some(e) = self.stet_error(Some(overlay), c, &check) {
            self.apply_in(overlay, held.iter().map(|(k, v)| (k, v.as_ref())))?;
            return Err(e);
        }
        {
            let mut sb = self.sandboxes[si].work();
            for (k, v) in planned.iter() {
                sb.writes.insert(k.clone(), Write { value: v.clone(), op_id: op_id.clone() });
            }
            sb.validated = None;
            for (k, p) in patterns {
                std::sync::Arc::make_mut(&mut sb.patterns).insert(k.clone(), p);
                sb.spread_here.insert(k);
            }
        }
        let result = self.write_answer(c, sid, &op_id, extra, &planned, &before, spreads, Some(overlay), None)?;
        if truthy(Some(&op_id)) {
            self.sandboxes[si].work().ops.insert(op_key(&op_id), result.clone());
        }
        let big = planned.len() >= RELEASE_AFTER_CELLS;
        drop((planned, before, held));
        if big {
            crate::memory::release_freed();
        }
        Ok(result)
    }

    /// G3 (api.py _keep_values): a total's kept values written into a sandbox under KEPT, as
    /// write_cells would apply them; no op_id result is kept for them.
    pub(crate) fn apply_kept(&self, si: usize, sid: &str, c: usize, planned: Ordered<Option<In>>) -> Res<()> {
        let op_id = json!(crate::api::KEPT);
        let p = PlannedWrite { si, sid: sid.to_string(), c, planned, spreads: Vec::new(), patterns: Vec::new(), op_id: op_id.clone(), extra: Map::new() };
        self.apply_planned_in(p)?;
        self.sandboxes[si].work().ops.remove(&op_key(&op_id));
        Ok(())
    }

    /// write_cells' answer once the write is applied, read from `read_from` (None: the base).
    #[allow(clippy::too_many_arguments)]
    fn write_answer(&self, c: usize, sid: &str, op_id: &Value, extra: Map<String, Value>, planned: &Ordered<Option<In>>, before: &[Option<V>],
                    mut spreads: Vec<Map<String, Value>>, read_from: Option<u32>, committed: Option<(u64, usize)>) -> Res<Value> {
        let direct = read_from.is_none();
        for entry in spreads.iter_mut() {
            let coord = self.coord(c, &entry["cell"])?;
            entry.insert("total_now".into(), out(self.value(read_from, c, &coord)));
        }
        let mut result = Map::new();
        result.insert("context".into(), self.context(Some(c), Some(sid))?);
        result.insert("op_id".into(), op_id.clone());
        result.extend(extra);
        result.insert("written".into(), json!(planned.len()));
        if planned.len() <= WRITE_ECHO_LIMIT {
            let echo: Vec<Value> = planned
                .iter()
                .zip(before)
                .map(|((k, v), was)| {
                    let mut m = self.cell_out(c, &k.1, None);
                    m.insert("value".into(), out_in(v.as_ref()));
                    m.insert("was".into(), out(*was));
                    Value::Object(m)
                })
                .collect();
            result.insert("cells".into(), Value::Array(echo));
            result = crate::api::with_fixed(result, "cells");
        } else {
            result.insert("cleared".into(), json!(planned.iter().filter(|(_, v)| v.is_none()).count()));
            result.insert("note".into(), json!("Cells are not listed for larger writes; diff_sandbox shows them."));
        }
        if !spreads.is_empty() {
            result.insert("spreads".into(), Value::Array(spreads.into_iter().map(Value::Object).collect()));
            result = spreads_same(result);
        }
        if !direct && self.meta.cubes[c].of.is_some() {
            let dim = &self.meta.dimensions[self.meta.cubes[c].dims[0]];
            if planned.iter().any(|(k, _)| dim.attributes[k.1[1] as usize].1 == "alias") {
                result.insert("aliases_note".into(), json!("Alias changes take effect as names when the sandbox commits."));
            }
        }
        if let Some((version, changed)) = committed {
            result.insert("committed_version".into(), json!(version));
            result.insert("cells_changed".into(), json!(changed));
        }
        Ok(Value::Object(result))
    }

    // ----- copy_slice (8a.5d) ------------------------------------------------------------------
    pub fn copy_slice(&mut self, args: &Map<String, Value>) -> Res<Value> {
        if !truthy(args.get("cube")) {
            return Err(api_err("copy_slice needs a cube.", self.seen_cube_names(), "Name the cube to copy in."));
        }
        match args.get("sandbox") {
            None | Some(Value::Null) => self.direct("copy slice", args, |api, sid| api.copy_in(sid, args, true)),
            Some(s) => {
                let sid = as_str(s);
                self.copy_in(&sid, args, false)
            }
        }
    }

    fn copy_in(&mut self, sid: &str, args: &Map<String, Value>, direct: bool) -> Res<Value> {
        match self.plan_copy(sid, args, direct)? {
            Planned::Done(v) => Ok(v),
            Planned::Apply(p) => self.apply_planned(p, direct),
        }
    }

    /// copy_slice into a sandbox, with the model held only shared (as write_cells_in).
    fn copy_slice_in(&self, sid: &str, args: &Map<String, Value>) -> Res<Value> {
        match self.plan_copy(sid, args, false)? {
            Planned::Done(v) => Ok(v),
            Planned::Apply(p) => self.apply_planned_in(p),
        }
    }

    fn plan_copy(&self, sid: &str, args: &Map<String, Value>, direct: bool) -> Res<Planned> {
        let si = self.sandbox_index(sid)?;
        let op_id = args.get("op_id").cloned().unwrap_or(Value::Null);
        if truthy(Some(&op_id)) && !direct {
            if let Some(done) = self.sandboxes[si].work().ops.get(&op_key(&op_id)).cloned() {
                let mut r = done.as_object().unwrap().clone();
                r.insert("replayed".into(), json!(true));
                return Ok(Planned::Done(Value::Object(r)));
            }
        }
        let mode_v = args.get("mode").cloned().unwrap_or(json!("set"));
        let mode = mode_v.as_str().filter(|m| COPY_MODES.contains(m)).ok_or_else(|| {
            api_err(format!("Unknown mode {}.", py_repr(&mode_v)), COPY_MODES.iter().map(|m| m.to_string()).collect(),
                    "Use 'set' to make the target slice a copy of the source, or 'add' to add the source on top of it.")
        })?;
        let c = self.cube(args.get("cube").unwrap())?;
        let (source, target) = match (args.get("source").and_then(|v| v.as_object()), args.get("target").and_then(|v| v.as_object())) {
            (Some(s), Some(t)) if !s.is_empty() => (s, t),
            _ => return Err(api_err("copy_slice needs source and target, each {dimension: element} over the same dimensions.",
                                    vec!["source".into(), "target".into()], r#"Give, for example, source {"Year": "2025"} and target {"Year": "2026"}."#)),
        };
        let resolve = |api: &Self, m: &Map<String, Value>| -> Res<BTreeMap<usize, u32>> {
            let mut out = BTreeMap::new();
            for (d, e) in m {
                let p = api.dim_index(c, d)?;
                out.insert(p, Self::resolve(api.dim(c, p), &as_str(e))?);
            }
            Ok(out)
        };
        let src = resolve(self, source)?;
        let dst = resolve(self, target)?;
        if src.keys().ne(dst.keys()) {
            let all: std::collections::BTreeSet<usize> = src.keys().chain(dst.keys()).copied().collect();
            return Err(api_err("source and target must name the same dimensions.", all.iter().map(|&p| self.dim(c, p).name.clone()).collect(),
                               r#"Name each dimension that changes in both, e.g. source {"Version": "Actual", "Year": "2025"} and target {"Version": "Budget", "Year": "2026"}."#));
        }
        let empty = Map::new();
        let filter = args.get("filter").and_then(|v| v.as_object()).unwrap_or(&empty);
        let where_ = resolve(self, filter)?;
        if let Some(&p) = where_.keys().find(|p| src.contains_key(p)) {
            let both: Vec<String> = where_.keys().filter(|p| src.contains_key(p)).map(|&p| self.dim(c, p).name.clone()).collect();
            return Err(api_err(format!("Dimension '{}' is in source and target, so it cannot also be in filter.", self.dim(c, p).name), both,
                               "Leave it out of filter."));
        }
        let factor = match args.get("factor") {
            None | Some(Value::Null) => None,
            Some(Value::String(t)) if t.is_empty() => None,
            Some(f) => match py_str(f).as_deref().map(Dec::parse) {
                Some(Some(Parsed::Finite(d))) => Some(d),
                _ => return Err(api_err(format!("Factor {} is not a number.", py_repr(f)), vec![],
                                        r#"Give a factor such as "1.05" for 5% more, or leave it out."#)),
            },
        };
        let mut maps: Vec<(usize, HashMap<u32, u32>)> = Vec::new();
        for (&p, &a) in &src {
            maps.push((p, parallel_leaves_for(self.dim(c, p), a, dst[&p], "copy_slice")?));
        }
        let n = self.meta.cubes[c].dims.len();
        let keep = |api: &Self, fixed: &BTreeMap<usize, u32>| -> Vec<Vec<bool>> {
            (0..n)
                .map(|p| {
                    let d = api.dim(c, p);
                    match where_.get(&p).or_else(|| fixed.get(&p)) {
                        Some(&e) => {
                            let mut v = vec![false; d.elements.len()];
                            for &(x, _) in d.leaves_under(e).iter() {
                                v[x as usize] = true;
                            }
                            v
                        }
                        None => vec![true; d.elements.len()],
                    }
                })
                .collect()
        };
        let overlay = self.sandboxes[si].overlay;
        let model = self.model();
        // Number inputs of fixed type (text and float cells are left as they are), as the reference holds them.
        let inputs = |api: &Self, k: &[Vec<bool>]| -> Res<Vec<(Coord, Dec)>> {
            let m = api.model();
            let stored = api.eng(Some(overlay)).cells_where(Some(overlay), c, k).map_err(internal)?;
            let mut cells: Vec<(Coord, Dec)> = api
                .shown_inputs(Some(overlay), c, stored)
                .into_iter()
                .filter(|(x, _)| { let t = m.cell_type(c, x); !t.float && !t.text })
                .map(|(x, v)| { let (s, t) = (m.store_scale(c, &x), m.cell_type(c, &x).scale); (x, at_type_scale(v, s, t)) })
                .collect();
            cells.sort_by(|a, b| a.0.cmp(&b.0));
            Ok(cells)
        };
        let _ = model;
        let sources = inputs(self, &keep(self, &src))?;
        if sources.is_empty() {
            return Err(api_err("The source slice has no number inputs to copy.", vec![],
                               "Check source and filter with read_slice; only input cells are copied, not rule results or totals."));
        }
        let mut planned: BTreeMap<Coord, Option<Dec>> = BTreeMap::new();
        let mut order: Vec<Coord> = Vec::new();
        for (k, v) in &sources {
            let mut to = k.clone();
            for (p, m) in &maps {
                to[*p] = m[&k[*p]];
            }
            let t = self.model().cell_type(c, &to);
            let mut value = match &factor {
                Some(f) => Dec::from_big(v.mul(f).quantize(t.scale), t.scale),
                None => v.clone(),
            };
            if mode == "add" {
                let current = match planned.get(&to) {
                    Some(x) => x.clone(),
                    None => self.leaf_dec(overlay, c, &to)?,
                };
                value = current.unwrap_or_else(Dec::zero).add(&value);
            }
            let checked = self.check_input(c, &to, Some(&value.to_py_string()))?;
            if !planned.contains_key(&to) {
                order.push(to.clone());
            }
            planned.insert(to, checked);
        }
        if mode == "set" {
            for (k, _) in inputs(self, &keep(self, &dst))? {
                if !planned.contains_key(&k) {
                    planned.insert(k, None);
                }
            }
        }
        if planned.len() > MAX_COPY_CELLS {
            return Err(api_err(format!("This copy writes {} cells; copy_slice writes at most {MAX_COPY_CELLS} in one call.", planned.len()), vec![],
                               "Narrow it with filter (for example one entity or version at a time), or load a file with load_data."));
        }
        let _ = order;
        if let Some(r) = self.cube_rights_of(c) {
            // Security step 2: sources need read, every cell written needs write.
            let unread = sources.iter().filter(|(k, _)| r.level(k) < 1).count();
            if unread > 0 {
                return Err(api_err(format!("You may not read {unread} of the source cells."), vec![], "Narrow the copy with filter to cells your roles may read and write, or ask a model admin to change the grants."));
            }
            let unwritten = planned.keys().filter(|k| r.level(k) < 2).count();
            if unwritten > 0 {
                return Err(api_err(format!("You may not write {unwritten} of the cells this copy would change."), vec![], "Narrow the copy with filter to cells your roles may read and write, or ask a model admin to change the grants."));
            }
        }
        let mut ordered: Ordered<Option<In>> = Ordered::default();
        for (k, v) in planned {
            ordered.insert((c, k), v.map(In::Num));
        }
        let names = |api: &Self, m: &BTreeMap<usize, u32>| -> Value {
            Value::Object(m.iter().map(|(&p, &e)| { let d = api.dim(c, p); (d.name.clone(), json!(d.elements[e as usize].name)) }).collect())
        };
        let mut extra = Map::new();
        extra.insert("source".into(), names(self, &src));
        extra.insert("target".into(), names(self, &dst));
        if !where_.is_empty() {
            extra.insert("filter".into(), names(self, &where_));
        }
        if let Some(f) = &factor {
            extra.insert("factor".into(), json!(f.to_py_string()));
        }
        extra.insert("mode".into(), json!(mode));
        extra.insert("source_cells".into(), json!(sources.len()));
        Ok(Planned::Apply(PlannedWrite { si, sid: sid.to_string(), c, planned: ordered, spreads: Vec::new(), patterns: Vec::new(), op_id, extra }))
    }

    /// write_cells without a sandbox: a private sandbox, written and committed in one step.
    /// Nothing is committed if any cell fails its checks.
    fn write_and_commit(&mut self, args: &Map<String, Value>) -> Res<Value> {
        self.direct("direct write", args, |api, sid| api.write_in(sid, args, true))
    }

    /// A call without a sandbox (api.py _direct): a private sandbox, run with `direct` and
    /// closed again; the answer carries the committed version.
    fn direct(&mut self, name: &str, args: &Map<String, Value>, run: impl FnOnce(&mut Self, &str) -> Res<Value>) -> Res<Value> {
        let op_id = args.get("op_id").cloned().unwrap_or(Value::Null);
        if truthy(Some(&op_id)) {
            if let Some(done) = self.direct_ops.get(&op_key(&op_id)) {
                let mut r = done.as_object().unwrap().clone();
                r.insert("replayed".into(), json!(true));
                return Ok(Value::Object(r));
            }
        }
        self.disk_room(0)?;
        let mut named = Map::new();
        named.insert("name".into(), json!(name));
        let sid = self.create_sandbox(&named)?["sandbox"].as_str().unwrap().to_string();
        let attempt = run(self, &sid);
        // The private sandbox closes either way once the write is applied (or refused).
        let written = match attempt {
            Ok(x) => x,
            Err(e) => {
                // Applied to the base before the error: durable all the same.
                if let Some(rec) = self.pending.take() {
                    self.log_commit(rec);
                }
                // The reference drops the private sandbox on model errors only; after an
                // exception it stays open, as there.
                if e.kind != "Internal" {
                    if let Ok(i) = self.sandbox_index(&sid) {
                        let sb = self.sandboxes.remove(i);
                        self.drop_overlay(sb.overlay);
                    }
                }
                return Err(e);
            }
        };
        if let Ok(i) = self.sandbox_index(&sid) {
            let sb = self.sandboxes.remove(i);
            self.drop_overlay(sb.overlay);
        }
        let c = self.cube(args.get("cube").unwrap())?;
        let mut result = written.as_object().unwrap().clone();
        let (version, changed) = (result.shift_remove("committed_version").unwrap(), result.shift_remove("cells_changed").unwrap());
        result.insert("context".into(), self.context(Some(c), None)?);
        result.insert("committed_version".into(), version);
        result.insert("cells_changed".into(), changed);
        result.shift_remove("note");
        let result = Value::Object(result);
        if truthy(Some(&op_id)) {
            self.direct_ops.insert(op_key(&op_id), result.clone());
        }
        if let Some(mut rec) = self.pending.take() {
            if truthy(Some(&op_id)) {
                rec["op"] = json!([op_key(&op_id), result]);
            }
            self.log_commit(rec);
        }
        Ok(result)
    }

    // ----- spreads -----------------------------------------------------------------------------
    /// The leaf values a spread writes, and the exact shares it allocated by.
    #[allow(clippy::too_many_arguments, clippy::type_complexity)]
    fn spread(&self, sb: &Sandbox, c: usize, coord: &[u32], value: &Value, method: &Value, mode: &str, shape_from: Option<&Value>)
              -> Res<(Vec<(Coord, Option<Dec>)>, Option<Vec<(Coord, Dec)>>, usize)> {
        let n = coord.len();
        let exact: Vec<std::sync::Arc<Vec<(u32, Q)>>> = (0..n).map(|p| self.dim(c, p).leaves_under(coord[p])).collect();
        let weights: Vec<Vec<(u32, i64)>> =
            exact.iter().map(|w| w.iter().map(|&(x, q)| (x, if q.d == 1 { q.n as i64 } else { i64::MAX })).collect()).collect();
        let wmap: Vec<HashMap<u32, i64>> = weights.iter().map(|w| w.iter().copied().collect()).collect();
        let count = weights.iter().fold(1usize, |a, w| a.saturating_mul(w.len()));
        let label = self.label(c, coord);
        let Some(method_s) = method.as_str().filter(|m| SPREAD_METHODS.contains(m)) else {
            let leaves: Vec<String> = (0..n)
                .filter(|&p| !self.dim(c, p).is_leaf(coord[p]))
                .map(|p| {
                    let d = self.dim(c, p);
                    let names: Vec<&str> = weights[p].iter().take(5).map(|(x, _)| d.elements[*x as usize].name.as_str()).collect();
                    format!("{}: {}{}", d.name, names.join(", "), if weights[p].len() > 5 { " ..." } else { "" })
                })
                .collect();
            return Err(api_err(
                format!("Cell {label} is a total; writing it needs a spread method (got {}). It covers {count} leaf cells ({}).",
                        py_repr(method), leaves.join("; ")),
                SPREAD_METHODS.iter().map(|m| m.to_string()).collect(),
                "Pass spread='proportional' to follow the existing inputs (or another slice's with shape_from), \
'equal' to give every leaf the same share, 'repeat' to give every leaf the value itself, \
or write the leaf cells directly.",
            ));
        };
        if method_s == "repeat" && mode == "scale" {
            return Err(api_err("spread='repeat' writes the value itself into every leaf, so it cannot take mode 'scale'.",
                               vec!["set".into(), "add".into()],
                               "Use mode 'set' or 'add' with repeat, or scale the total with spread='proportional'."));
        }
        // Spreads onto totals whose leaves weigh other than 1 or -1 (such as averages) wait for
        // their rounding contract.
        for p in 0..n {
            if let Some(&(x, q)) = exact[p].iter().find(|(_, q)| !(q.d == 1 && (q.n == 1 || q.n == -1))) {
                let d = self.dim(c, p);
                let w = match crate::meta::weight_json(q) {
                    Value::String(t) => t,
                    v => v.to_string(),
                };
                return Err(api_err(
                    format!("Cell {label} is a total whose leaves carry weights other than 1 and -1 (for example {} in {} with weight {w}), so it cannot be spread onto yet.",
                            d.elements[x as usize].name, d.name),
                    Vec::new(),
                    "Write the leaf cells directly, or spread onto a total whose leaves all weigh 1 or -1.",
                ));
            }
        }
        let (float, scale) = self.type_of(c, coord);
        let total = if mode == "scale" {
            let current = match self.value(Some(sb.overlay), c, coord) {
                Some(v) => v_dec(v)?,
                None => Dec::zero(),
            };
            Self::scaled(&current, value, float, scale)?
        } else {
            self.spread_total(c, coord, value)?.unwrap_or_else(Dec::zero)
        };
        let factor = |k: &[u32]| -> i64 { k.iter().enumerate().map(|(p, e)| wmap[p][e]).product() };
        let keep: Vec<Vec<bool>> = (0..n)
            .map(|p| {
                let mut v = vec![false; self.dim(c, p).elements.len()];
                for (x, _) in &weights[p] {
                    v[*x as usize] = true;
                }
                v
            })
            .collect();
        let cells = self.eng(Some(sb.overlay)).cells_where(Some(sb.overlay), c, &keep).map_err(internal)?;
        let model = self.model();
        let mut calculated: Vec<Coord> = cells.iter().filter(|(k, _)| model.winning(c, k, true).is_some()).map(|(k, _)| k.clone()).collect();
        // The reference also holds rule results that are not stored here (float ratios) among
        // its leaf cells, so non-empty ones under the total count as calculated too.
        for (ri, rule) in model.cubes[c].rules.iter().enumerate() {
            if rule.materialise {
                continue;
            }
            let lists: Vec<Vec<u32>> = (0..n)
                .map(|p| {
                    let mut v: Vec<u32> = weights[p].iter().map(|x| x.0).filter(|&e| rule.target[p].as_ref().map_or(true, |b| b[e as usize])).collect();
                    v.sort_unstable();
                    v
                })
                .collect();
            if lists.iter().any(|l| l.is_empty()) || lists.iter().fold(1usize, |a, l| a.saturating_mul(l.len())) > 1_000_000 {
                continue;
            }
            let mut k = vec![0u32; n];
            product(&lists, 0, &mut k, &mut |k| {
                if model.winning(c, k, true) == Some(ri) && self.value(Some(sb.overlay), c, k).is_some() {
                    calculated.push(k.to_vec());
                }
            });
        }
        calculated.sort();
        if !calculated.is_empty() {
            return Err(api_err(
                format!("Cell {label} includes cells calculated by rules, so a spread cannot set it exactly."),
                calculated.iter().take(5).map(|k| self.label(c, k)).collect(),
                "Spread an input measure instead (for example the local amount the rule reads).",
            ));
        }
        let existing: Vec<(Coord, Dec)> = cells
            .into_iter()
            .map(|(k, v)| {
                let (s, t) = (model.store_scale(c, &k), model.cell_type(c, &k).scale);
                (k, at_type_scale(v, s, t))
            })
            .collect();
        let sb_work = sb.work();
        let remembered = sb_work.patterns.get(&(c, coord.to_vec()));
        let shares: Vec<(Coord, Dec)> = match method_s {
            "last_pattern" => match remembered {
                Some(p) => p.shares.clone(),
                None => {
                    return Err(api_err(
                        format!("Cell {label} has not been spread before, so there is no pattern to repeat."),
                        vec!["proportional".into(), "equal".into()],
                        "Spread it once with 'proportional' (optionally with shape_from) or 'equal'; later spreads can repeat that pattern.",
                    ))
                }
            },
            "proportional" => {
                let basis = match shape_from {
                    Some(sf) => self.shape(sb, c, coord, sf)?,
                    None => existing.clone(),
                };
                let mut current = Dec::zero();
                for (k, v) in &basis {
                    current = current.add(&v.mul_int(factor(k)));
                }
                if (basis.is_empty() || current.is_zero()) && mode != "scale" && total.is_zero() {
                    // api.py: zero onto a total with nothing to follow clears it ('set') or
                    // changes nothing ('add'), and remembers no pattern.
                    let parts = if mode == "set" { existing.into_iter().map(|(k, _)| (k, None)).collect() } else { Vec::new() };
                    return Ok((parts, None, 0));
                }
                if basis.is_empty() || current.is_zero() {
                    let hint = if remembered.is_some() {
                        "This total was spread before: spread='last_pattern' repeats that pattern, even after a spread to zero. "
                    } else {
                        ""
                    };
                    return Err(api_err(
                        format!("Cell {label} has no existing inputs to follow (its total is empty)."),
                        SPREAD_METHODS.iter().map(|m| m.to_string()).collect(),
                        format!("{hint}Use shape_from to follow a slice that has data (for example {{\"Scenario\": \"Actual\"}}). \
spread='equal' or 'repeat' fills every combination under the total, up to {} empty cells (the model's max_new_spread_cells); \
or write leaf cells directly.", self.meta.settings.max_new_spread_cells),
                    ));
                }
                basis.into_iter().map(|(k, v)| { let s = v.div(&current); (k, s) }).collect()
            }
            _ => {
                if count > MAX_SPREAD_CELLS {
                    return Err(api_err(
                        format!("Spreading {label} with '{method_s}' would write {count} leaf cells, over the limit of {MAX_SPREAD_CELLS}."),
                        SPREAD_METHODS.iter().map(|m| m.to_string()).collect(),
                        "Spread to a lower total, or use 'proportional' to scale only existing inputs.",
                    ));
                }
                let sorted: Vec<Vec<u32>> = weights.iter().map(|w| { let mut v: Vec<u32> = w.iter().map(|x| x.0).collect(); v.sort_unstable(); v }).collect();
                let mut open_keys = Vec::new();
                let mut k = vec![0u32; n];
                product(&sorted, 0, &mut k, &mut |k| {
                    if self.check_input(c, k, None).is_ok() {
                        open_keys.push(k.to_vec());
                    }
                });
                if open_keys.is_empty() {
                    return Err(api_err(format!("No leaf cell under {label} can hold input."), SPREAD_METHODS.iter().map(|m| m.to_string()).collect(),
                                       "Choose a total over input cells."));
                }
                if method_s == "repeat" {
                    // Every leaf takes the value itself: the shares are only the cells (no pattern).
                    open_keys.into_iter().map(|k| (k, Dec::from_int(1))).collect()
                } else {
                let weight_sum: i64 = open_keys.iter().map(|k| factor(k)).sum();
                if weight_sum == 0 {
                    return Err(api_err(
                        format!("The leaf weights under {label} cancel out, so an equal spread is undefined."),
                        SPREAD_METHODS.iter().map(|m| m.to_string()).collect(),
                        "Use 'proportional', or spread to a total without negative weights.",
                    ));
                }
                let share = Dec::from_int(1).div(&Dec::from_int(weight_sum));
                open_keys.into_iter().map(|k| (k, share.clone())).collect()
                }
            }
        };
        let repeat = method_s == "repeat";
        // Shares are exact and weigh to 1, so the allocation weighs to the value.
        let new: Vec<(Coord, Dec)> =
            shares.iter().map(|(k, s)| (k.clone(), if repeat { total.clone() } else { s.mul(&total) })).collect();
        let mut types: Vec<(bool, u32)> = new.iter().map(|(k, _)| self.type_of(c, k)).collect();
        types.sort();
        types.dedup();
        if types.len() != 1 || float || types[0] != (false, scale) {
            let mut names: Vec<String> = types.iter().map(|&(f, s)| if f { "float".into() } else { format!("fixed({s})") }).collect();
            names.sort();
            return Err(api_err(format!("Cell {label} covers cells of different or float types, which cannot be spread."), names,
                               "Spread a total over a single fixed-point measure."));
        }
        if !total.fits_scale(scale) {
            return Err(api_err(format!("Value {} has more decimals than the cell type fixed({scale}) allows.", total.to_py_string()), vec![],
                               format!("Round it to {scale} decimal places.")));
        }
        let rounded = if repeat { new } else { largest_remainder(&new, &total, scale, &factor) };
        let existing_map: HashMap<&Coord, &Dec> = existing.iter().map(|(k, v)| (k, v)).collect();
        let mut result: Vec<(Coord, Dec)> = Vec::new();
        if mode == "add" {
            // The allocation lands on top of what is there; other cells are untouched.
            for (k, v) in rounded {
                let base = existing_map.get(&k).map(|d| (*d).clone()).unwrap_or_else(Dec::zero);
                result.push((k, base.add(&v)));
            }
        } else {
            // The allocation replaces the total: inputs it does not reach are cleared.
            let reached: HashSet<Coord> = rounded.iter().map(|(k, _)| k.clone()).collect();
            result = rounded;
            for (k, _) in &existing {
                if !reached.contains(k) {
                    result.push((k.clone(), Dec::zero()));
                }
            }
        }
        // Spread safety: a spread may fill only so many cells that
        // hold no input, so a spread into an empty area cannot explode the data.
        let filled = result.iter().filter(|(k, v)| !v.is_zero() && !existing_map.contains_key(k)).count();
        let limit = self.meta.settings.max_new_spread_cells;
        if filled as u64 > limit {
            return Err(api_err(
                format!("Spreading {label} with '{method_s}' would fill {filled} empty cells, over this model's limit of {limit} (its max_new_spread_cells setting)."),
                SPREAD_METHODS.iter().map(|m| m.to_string()).collect(),
                "Use shape_from to follow a slice that has data (for example {\"Scenario\": \"Actual\"}), spread onto a lower total, or write the leaf cells directly.",
            ));
        }
        let parts = result.into_iter().map(|(k, v)| if v.is_zero() { (k, None) } else { (k, Some(v)) }).collect();
        Ok((parts, if repeat { None } else { Some(shares) }, filled))
    }

    /// The pattern for a proportional spread taken from another slice: the inputs under the
    /// target with the shape_from elements swapped in, mapped back onto the target's cells.
    fn shape(&self, sb: &Sandbox, c: usize, coord: &[u32], shape_from: &Value) -> Res<Vec<(Coord, Dec)>> {
        let obj = shape_from.as_object().ok_or_else(|| internal("'str' object has no attribute 'items'"))?;
        let n = coord.len();
        let mut maps: Vec<(usize, HashMap<u32, u32>)> = Vec::new();
        for (d, e) in obj {
            let p = self.dim_index(c, d)?;
            let dim = self.dim(c, p);
            let src = Self::resolve(dim, &as_str(e))?;
            let m = parallel_leaves(dim, src, coord[p])?;
            match maps.iter_mut().find(|x| x.0 == p) {
                Some(slot) => slot.1 = m,
                None => maps.push((p, m)),
            }
        }
        let mut shape = coord.to_vec();
        for (p, _) in &maps {
            let dim = self.dim(c, *p);
            let given = obj.get(&dim.name).ok_or_else(|| internal(py_str_repr(&dim.name)))?;
            shape[*p] = Self::resolve(dim, &as_str(given))?;
        }
        if self.model().cell_type(c, &shape).text {
            return Err(api_err(format!("The shape slice {} holds text, which has no amounts to follow.", self.label(c, &shape)),
                               SPREAD_METHODS.iter().map(|m| m.to_string()).collect(),
                               "Choose a shape_from slice of numbers, or use spread='equal'."));
        }
        let keep: Vec<Vec<bool>> = (0..n)
            .map(|p| {
                let d = self.dim(c, p);
                let mut v = vec![false; d.elements.len()];
                for &(x, _) in d.leaves_under(shape[p]).iter() {
                    v[x as usize] = true;
                }
                v
            })
            .collect();
        let model = self.model();
        // The sandbox's own engine: one with structure changes holds its overlay in a side engine.
        let mut pattern: Vec<(Coord, Dec)> = self
            .eng(Some(sb.overlay))
            .cells_where(Some(sb.overlay), c, &keep)
            .map_err(internal)?
            .into_iter()
            .filter(|(k, _)| model.winning(c, k, true).is_none())
            .map(|(k, v)| {
                let (s, t) = (model.store_scale(c, &k), model.cell_type(c, &k).scale);
                let mut target = k.clone();
                for (p, m) in &maps {
                    target[*p] = m[&k[*p]];
                }
                (target, at_type_scale(v, s, t))
            })
            .collect();
        if pattern.is_empty() {
            return Err(api_err(format!("The shape slice {} has no inputs to take a pattern from.", self.label(c, &shape)),
                               SPREAD_METHODS.iter().map(|m| m.to_string()).collect(),
                               "Choose a shape_from slice with data, or use spread='equal'."));
        }
        pattern.sort_by(|a, b| a.0.cmp(&b.0));
        for (k, _) in &pattern {
            self.check_input(c, k, None)?; // every mapped cell must be able to hold input
        }
        Ok(pattern)
    }

    // ----- 7. diff_sandbox ---------------------------------------------------------------------
    /// A sandbox's written cells as the base numbers them (api.py _writes_in_base): base key ->
    /// the sandbox's key. Cells of elements and cubes the base does not have are left out.
    pub(crate) fn writes_in_base(&self, si: usize) -> HashMap<CellKey, CellKey> {
        let sb = &self.sandboxes[si];
        let mv = crate::structure::Move::new(&self.eng(Some(sb.overlay)).model, &self.engine.model);
        let w = sb.work();
        w.writes.iter().filter_map(|(k, _)| mv.key(k).map(|to| (to, k.clone()))).collect()
    }

    /// Each cell's last committed change after `version`, by cube and cell (api.py _history_in_order).
    fn base_changes_since(&self, version: u64) -> Res<Vec<(CellKey, HistEntry)>> {
        let mut out: std::collections::BTreeMap<CellKey, HistEntry> = Default::default();
        for (key, entries) in self.history.iter() {
            if let Some(e) = entries.iter().filter(|e| e.version > version).last() {
                out.insert(key.clone(), e.clone());
            }
        }
        for load in self.loads.iter().filter(|l| l.version > version) {
            let at: Vec<usize> = (0..load.len()).filter(|&i| load.version_at(i) > version).collect();
            let coords = load.coords_of(&at).map_err(internal)?;
            for ((&i, (old, new)), coord) in at.iter().zip(load.entries_of(&at).map_err(internal)?).zip(coords) {
                let Some(coord) = coord else { continue };
                let (key, v) = ((load.cube, coord), load.version_at(i));
                if out.get(&key).is_none_or(|e| e.version < v) {
                    out.insert(key, HistEntry { version: v, sandbox: load.sandbox_at(i).to_string(), op_id: load.op_id_at(i).clone(), old, new });
                }
            }
        }
        Ok(out.into_iter().collect())
    }

    pub fn diff_sandbox(&self, args: &Map<String, Value>) -> Res<Value> {
        let sid = as_str(args.get("sandbox").unwrap_or(&Value::Null));
        let sb = self.sandbox(&sid)?;
        let against = args.get("against").filter(|a| truthy(Some(a))).map(as_str);
        let other_overlay = match &against {
            Some(a) => Some(self.sandbox(a)?.overlay),
            None => None,
        };
        let limit = args.get("limit").map_or(Ok(50), |l| as_int(l, "limit"))?.clamp(1, MAX_ROWS) as usize;
        // Runs in the sandbox's view (its names); the base's meta is base_meta().
        let cube_names: Vec<String> = self.meta.cubes.iter().map(|c| c.name.clone()).collect();
        let base_cubes: Vec<String> = self.base_meta().cubes.iter().map(|c| c.name.clone()).collect();
        let mine_model = &self.eng(Some(sb.overlay)).model;
        // The other side may lack elements and cubes this sandbox added (or number its own others): cells go by name.
        let to_other = crate::structure::Move::new(mine_model, &self.eng(other_overlay).model);
        let theirs_at = |c: usize, coord: &[u32]| to_other.coord(c, coord).and_then(|(c2, k2)| self.value(other_overlay, c2, &k2));
        let mut merged: Ordered<Write> = sb.work().writes.clone();
        if let Some(a) = &against {
            let (theirs, _) = crate::structure::Move::new(&self.eng(other_overlay).model, mine_model).writes(&self.sandbox(a)?.work().writes);
            for (k, w) in theirs.iter() {
                merged.insert(k.clone(), w.clone());
            }
        }
        let mut written: Vec<(CellKey, Write)> = merged.iter().map(|(k, w)| (k.clone(), w.clone())).collect();
        sort_keys(&cube_names, &mut written);
        // Every changed input is counted; only those shown are named.
        // Security step 3: cells the caller may not read are counted, never named or valued.
        let limited_view = crate::rights::active();
        let rights_by_cube: Vec<Option<crate::rights::CubeRights>> =
            if limited_view { (0..self.meta.cubes.len()).map(|c| self.cube_rights_of(c)).collect() } else { Vec::new() };
        let hidden_in = |meta: &crate::meta::Meta, c: usize, coord: &[u32]| -> bool {
            limited_view
                && (meta.cubes[c].dims.iter().zip(coord).any(|(&d, &e)| !crate::rights::sees(&meta.dimensions[d], e))
                    || rights_by_cube.get(c).and_then(Option::as_ref).is_some_and(|r| r.level(coord) == 0))
        };
        let mut changes = Vec::new();
        let mut total = 0;
        let mut unread = 0;
        for ((c, coord), w) in &written {
            let mine = self.value(Some(sb.overlay), *c, coord);
            let theirs = theirs_at(*c, coord);
            if !v_eq(mine, theirs) && hidden_in(&self.meta, *c, coord) {
                unread += 1;
            } else if !v_eq(mine, theirs) {
                total += 1;
                if changes.len() < limit {
                    changes.push(json!({"cube": cube_names[*c], "cell": self.names(*c, coord), "sandbox": out(mine),
                                        "against": out(theirs), "op_id": w.op_id}));
                }
            }
        }
        let mut result = Map::new();
        result.insert("context".into(), self.context(None, Some(&sid))?);
        result.insert("against".into(), json!(against.clone().unwrap_or_else(|| "base".into())));
        result.insert("changed_inputs".into(), json!(total + unread));
        result.insert("changes".into(), Value::Array(changes));
        if unread > 0 {
            result.insert("changes_you_cannot_read".into(), json!(unread));
        }
        let mut result = crate::api::with_fixed(result, "changes");
        if total > limit {
            result.insert("truncated".into(), json!(format!("{total} changed inputs, showing {limit}. Raise limit (up to {MAX_ROWS}).")));
        }
        if against.is_none() {
            let moved = self.base_changes_since(sb.base_version)?;
            let in_base = self.writes_in_base(self.sandbox_index(&sid)?);
            let base_names = |c: usize, coord: &[u32]| names_in(self.base_meta(), c, coord);
            let shown_moved: Vec<_> = moved.iter().filter(|(k, _)| !hidden_in(self.base_meta(), k.0, &k.1)).collect();
            if shown_moved.len() < moved.len() {
                result.insert("base_changes_you_cannot_read".into(), json!(moved.len() - shown_moved.len()));
            }
            result.insert(
                "base_changes_since_branch".into(),
                Value::Array(
                    shown_moved
                        .iter()
                        .take(limit)
                        .map(|(k, e)| json!({"cube": base_cubes[k.0], "cell": base_names(k.0, &k.1), "now": out_in(e.new.as_ref()), "version": e.version}))
                        .collect(),
                ),
            );
            let met: Vec<&CellKey> = moved.iter().map(|(k, _)| k).filter(|k| in_base.contains_key(*k)).collect();
            let met_cells = met.len();
            result.insert(
                "conflicts".into(),
                Value::Array(met.iter().filter(|k| !hidden_in(self.base_meta(), k.0, &k.1)).take(limit)
                    .map(|k| json!({"cube": base_cubes[k.0], "cell": base_names(k.0, &k.1)})).collect()),
            );
            let mine: Vec<Vec<String>> = sb.structure.iter().filter(|op| !crate::structure::is_add_op(op)).map(crate::structure::op_key).collect();
            let base_ops = self.structure_since(sb.base_version);
            let op_hidden = |h: &Value| (limited_view && crate::rights::label_hidden(self.base_meta(), &crate::structure::op_label(h))) || crate::rights::private_hidden(h);
            let hidden_ops = base_ops.iter().filter(|h| op_hidden(h)).count();
            if hidden_ops > 0 {
                result.insert("base_structure_you_cannot_read".into(), json!(hidden_ops));
            }
            if !base_ops.is_empty() {
                result.insert("base_structure_since_branch".into(), Value::Array(base_ops.iter().filter(|h| !op_hidden(h)).take(limit)
                    .map(|h| {
                        let mut m = Map::new();
                        m.insert("version".into(), h["version"].clone());
                        m.insert("op".into(), h["op"].clone());
                        m.extend(crate::structure::op_label(h).as_object().unwrap().clone());
                        Value::Object(m)
                    }).collect()));
            }
            let mut ops_met = 0;
            if let Some(Value::Array(c)) = result.get_mut("conflicts") {
                for h in base_ops.iter().filter(|h| mine.contains(&crate::structure::op_key(h))) {
                    if !op_hidden(h) {
                        c.push(crate::structure::op_label(h));
                    }
                    ops_met += 1;
                }
            }
            result.insert("conflicts_count".into(), json!(met_cells + ops_met));
        }
        let back = sb.work().brought.as_ref().map(|b| b.0.clone());
        if let Some(b) = back {
            // counted now: those a write of the sandbox has replaced since are its writes
            let work = sb.work();
            let mut n = 0usize;
            self.each_brought(mine_model, &b, |k| work.writes.get(k).is_some() || on_deleted(&self.meta, k), |_, _, v| {
                n += !matches!(v, V::Text(_)) as usize;
                Ok(())
            })?;
            drop(work);
            if n > 0 {
                result.insert("brought_back".into(), json!({"cells": n, "note": BROUGHT_NOTE}));
            }
        }
        let summed = sb.work().summed;
        if summed > 0 {
            result.insert("summed".into(), json!({"cells": summed, "note": SUMMED_NOTE}));
        }
        if !sb.structure.is_empty() {
            let ops: Vec<&Value> = sb.structure.iter().filter(|op| !(limited_view && crate::rights::label_hidden(&self.meta, op))).collect();
            result.insert("structure".into(), Value::Array(ops.iter().take(limit).map(|op| (*op).clone()).collect()));
            if ops.len() < sb.structure.len() {
                result.insert("structure_you_cannot_read".into(), json!(sb.structure.len() - ops.len()));
            }
        }
        if let Some(cells) = args.get("cells").filter(|x| truthy(Some(x))) {
            let Some(cube) = args.get("cube").filter(|x| truthy(Some(x))) else {
                return Err(api_err("Comparing cells needs the cube they belong to.", self.seen_cube_names(), "Pass cube as well as cells."));
            };
            let c = self.cube(cube)?;
            let mut compared = Vec::new();
            for cell in cells.as_array().cloned().unwrap_or_default().iter().take(100) {
                let coord = self.coord(c, cell)?;
                if hidden_in(&self.meta, c, &coord) {
                    compared.push(json!({"cell": self.names(c, &coord), "sandbox": {"access": "none"}, "against": {"access": "none"}}));
                    continue;
                }
                let (a, b) = (self.value(Some(sb.overlay), c, &coord), theirs_at(c, &coord));
                let mut entry = Map::new();
                entry.insert("cell".into(), self.names(c, &coord));
                entry.insert("sandbox".into(), out(a));
                entry.insert("against".into(), out(b));
                let text = matches!(a, Some(V::Text(_))) || matches!(b, Some(V::Text(_)));
                if (matches!(a, Some(V::Fixed(..))) || matches!(b, Some(V::Fixed(..)))) && !text {
                    entry.insert("difference".into(), out(difference(a, b)));
                }
                compared.push(Value::Object(entry));
            }
            result.insert("cells".into(), Value::Array(compared));
        }
        Ok(Value::Object(result))
    }

    // ----- 8. refresh_sandbox ------------------------------------------------------------------
    pub fn refresh_sandbox(&mut self, sandbox: &Value) -> Res<Value> {
        let done = self.refresh_sandbox_now(sandbox);
        crate::memory::release_freed(); // the old overlay and the replayed copies are gone
        done
    }

    pub(crate) fn refresh_sandbox_now(&mut self, sandbox: &Value) -> Res<Value> {
        let _accepted = crate::engine::budget::pause(); // finishes work already accepted
        let sid = as_str(sandbox);
        let si = self.sandbox_index(&sid)?;
        self.structure_clashes(si)?;
        if self.sandboxes[si].base_version == self.version && !self.filled_since.contains(&sid) && !refresh_replay() {
            // Dec 8 (the second agent trial): nothing was committed or filled since the sandbox's
            // base, so the replay below would build the same sandbox again (6 to 9 s for about 1M writes at
            // full size). The answer is the one it gives; NIISA_REFRESH_REPLAY=1 replays anyway.
            self.sandboxes[si].work_mut().validated = None;
            return Ok(json!({"context": self.context(None, Some(&sid))?, "rebased_from_version": self.version, "rebased_to_version": self.version,
                             "base_changes_applied": 0, "conflicts": [], "conflicts_count": 0, "note": "No conflicts."}));
        }
        let cube_names: Vec<String> = self.meta.cubes.iter().map(|c| c.name.clone()).collect();
        let moved: Vec<(CellKey, Option<In>, u64, String)> =
            self.base_changes_since(self.sandboxes[si].base_version)?.into_iter().map(|(k, e)| (k, e.new, e.version, e.sandbox)).collect();
        let mut conflicts = Vec::new();
        let mut cell_conflicts = 0usize;
        let mut by_cube: std::collections::BTreeMap<String, usize> = std::collections::BTreeMap::new();
        // Who made the changes this sandbox's values win over (Dec 8, the overwrite warning).
        let mut by_version: std::collections::BTreeMap<u64, (String, usize)> = std::collections::BTreeMap::new();
        let in_base = self.writes_in_base(si);
        for (key, now, version, from) in &moved {
            let Some(k) = in_base.get(key) else { continue };
            cell_conflicts += 1;
            *by_cube.entry(cube_names[key.0].clone()).or_default() += 1;
            by_version.entry(*version).or_insert_with(|| (from.clone(), 0)).1 += 1;
            if conflicts.len() < REFRESH_CONFLICTS_SHOWN {
                let keeps = self.sandboxes[si].work().writes.get(k).map(|w| out_in(w.value.as_ref())).unwrap_or(Value::Null);
                conflicts.push(json!({"cube": cube_names[key.0], "cell": self.names(key.0, &key.1), "base_now": out_in(now.as_ref()),
                                      "sandbox_keeps": keeps}));
            }
        }
        let cells_shown = conflicts.len();
        let mine: Vec<Vec<String>> =
            self.sandboxes[si].structure.iter().filter(|op| !crate::structure::is_add_op(op)).map(crate::structure::op_key).collect();
        for h in self.structure_since(self.sandboxes[si].base_version) {
            let key = crate::structure::op_key(h);
            if mine.contains(&key) {
                let last = self.sandboxes[si].structure.iter().rev().find(|op| crate::structure::op_key(op) == key).unwrap();
                let mut m = crate::structure::op_label(h).as_object().unwrap().clone();
                m.insert("base_now".into(), crate::structure::op_definition(h));
                m.insert("sandbox_keeps".into(), crate::structure::op_definition(last));
                conflicts.push(Value::Object(m));
            }
        }
        // Over the current base, the writes replayed; base inputs that now fall in the sandbox's
        // rules are cleared in the sandbox (it wins, as on conflicting cells), and listed.
        let ops = self.sandboxes[si].structure.clone();
        let old_writes = self.sandboxes[si].work_mut().writes.clone();
        let back = self.sandboxes[si].work_mut().brought.as_ref().map(|b| b.0.clone());
        let mut cleared: Vec<CellKey> = Vec::new();
        let mut built = self.replay_ops_with(&ops, &old_writes, Some(self.sandboxes[si].overlay), false, Some(&mut cleared), false, back.as_ref()).map_err(|e| {
            crate::structure::structure_err(format!("This sandbox's structure changes no longer apply over the base at version {}: {}", self.version, e.problem),
                e.options, "Take back the change that clashes with undo_structure (it undoes the latest changes), refresh, then make it again; or discard the sandbox.")
        })?;
        let mut writes = std::mem::take(&mut built.writes);
        for k in &cleared {
            writes.insert(k.clone(), Write { value: None, op_id: Value::Null });
        }
        // Dec 5 (B2): writes to objects the base deleted since this sandbox opened are dropped and
        // listed; none reaches an object made since under the same name.
        let base_version = self.sandboxes[si].base_version;
        let old = Some(self.sandboxes[si].overlay);
        let dropped = self.drop_deleted_writes(&ops, &old_writes, old, &mut built, &mut writes, base_version, true, back.as_ref())?;
        let (overlay, side) = self.install_overlay(&writes, built.side.take())?;
        let old = self.sandboxes[si].overlay;
        self.drop_overlay(old);
        let previous = self.sandboxes[si].base_version;
        self.filled_since.remove(&sid); // over the base as it is now
        self.sandboxes[si].work_mut().labels_back.clear(); // and sees its labels
        {
            let sb = &mut self.sandboxes[si];
            sb.subsets = std::mem::take(&mut built.subsets);
            sb.structure = std::mem::take(&mut built.structure);
            sb.work_mut().writes = writes;
            if let Some(b) = sb.work_mut().brought.as_mut() {
                b.1 = built.brought; // brought back again over the base now
            }
            sb.work_mut().summed = built.summed; // Dec 8: summed again over the base now
            sb.overlay = overlay;
            sb.side = side;
        }
        self.drop_unused_sides();
        let base = self.patterns.clone();
        self.move_spreads(si, &built.mv, base);
        {
            let sb = &mut self.sandboxes[si];
            sb.base_version = self.version;
            sb.work_mut().validated = None;
        }
        let count = cell_conflicts + conflicts.len() - cells_shown;
        let mut note = if count == 0 {
            "No conflicts.".to_string()
        } else {
            "Sandbox writes win over the base on conflicting cells and subsets; write or save them again to change them.".to_string()
        };
        if cell_conflicts > cells_shown {
            note += &format!(" {cell_conflicts} cells conflict; the first {cells_shown} are listed and conflicts_by_cube counts them all \
                              (diff_sandbox with cells compares any of them).");
        }
        let mut result = json!({"context": self.context(None, Some(&sid))?, "rebased_from_version": previous, "rebased_to_version": self.version,
                                "base_changes_applied": moved.len(), "conflicts": conflicts, "conflicts_count": count, "note": ""});
        if cell_conflicts > cells_shown {
            result["conflicts_by_cube"] = json!(by_cube);
        }
        if cell_conflicts > 0 {
            result["conflicts_by_version"] = Value::Array(by_version.iter().map(|(v, (from, n))| json!({"version": v, "sandbox": from, "cells": n})).collect());
        }
        if !cleared.is_empty() {
            let listed: Vec<Value> = cleared.iter().take(MAX_ROWS as usize)
                .map(|k| json!({"cube": cube_names[k.0], "cell": self.names(k.0, &k.1), "base_now": out(self.value(None, k.0, &k.1))})).collect();
            result["inputs_cleared"] = Value::Array(listed);
            result["inputs_cleared_count"] = json!(cleared.len());
            let n = cleared.len();
            note += &format!(" {n} base input{} now fall in this sandbox's rules and are cleared in it (listed in inputs_cleared); committing clears them in the base.",
                             if n == 1 { "" } else { "s" });
        }
        if !dropped.is_empty() {
            let n = dropped.len();
            result["writes_dropped"] = Value::Array(dropped.into_iter().take(MAX_ROWS as usize).collect());
            note += &format!(" {n} write{} went to objects deleted since this sandbox opened and are dropped (listed in writes_dropped); none reaches an object made since under the same name.",
                             if n == 1 { "" } else { "s" });
        }
        // Dec 8 (the overwrite warning): what this sandbox's values now replace, kept until it
        // commits with keep_mine: true (or is discarded).
        let mut contested: Vec<String> = by_version.iter().map(|(v, (from, n))| contested_cells(*n, *v, from)).collect();
        let defs = count - cell_conflicts; // the definitions both changed
        if defs > 0 {
            contested.push(format!("{defs} definition{} (rules, subsets or labels) changed since it branched", if defs == 1 { "" } else { "s" }));
        }
        if !cleared.is_empty() {
            let n = cleared.len();
            contested.push(format!("{n} base input{} its rules now calculate", if n == 1 { "" } else { "s" }));
        }
        if !contested.is_empty() {
            note += " Committing replaces them only with keep_mine: true.";
            let kept = &mut self.sandboxes[si].work_mut().contested;
            for c in contested {
                if !kept.contains(&c) {
                    kept.push(c);
                }
            }
        }
        result["note"] = json!(note);
        Ok(result)
    }

    /// Writes (`writes`, replayed in `built` from `old_writes` under the engine `old`) that land on
    /// a cube, element or attribute a commit after version `since` deleted: taken out, and the
    /// sandbox's own engine built again without them, so a commit cannot fold their values into
    /// the deleted objects' hidden cells (api.py _writes_to_deleted). `again`: base inputs the
    /// sandbox's rules clear are cleared again after that build (refresh). Listed as dropped.
    #[allow(clippy::too_many_arguments)]
    #[allow(clippy::too_many_arguments)]
    fn drop_deleted_writes(&self, ops: &[Value], old_writes: &Ordered<Write>, old: Option<u32>, built: &mut crate::structure::Built<K>,
                           writes: &mut Ordered<Write>, since: u64, again: bool, back: Option<&crate::structure::BringBack>) -> Res<Vec<Value>> {
        let meta = built.side.as_ref().map(|s| &s.meta).unwrap_or(&self.meta);
        let mut found = Vec::new();
        for (k, w) in writes.iter() {
            if w.op_id == json!(crate::api::DELETED) || w.op_id == json!(crate::api::RETYPED) || w.op_id == json!(crate::api::GROWN) {
                continue;
            }
            let Some(c) = meta.cubes.get(k.0) else { continue };
            let mut gone: Vec<(&str, String)> = if c.deleted { vec![("cube", c.name.clone())] } else { vec![] };
            for (p, &e) in k.1.iter().enumerate() {
                let d = &meta.dimensions[c.dims[p]];
                let el = &d.elements[e as usize];
                if el.deleted {
                    let attr = d.name.starts_with("#_") && d.name.ends_with('_') && d.name.len() > 3;
                    gone.push((if attr { "attribute" } else { "element" }, el.name.clone()));
                }
            }
            if let Some(why) = gone.iter().find_map(|(kind, name)| self.deleted_since(kind, name, since)) {
                found.push((k.clone(), json!({"cube": c.name, "cell": names_in(meta, k.0, &k.1), "sandbox_had": out_in(w.value.as_ref()), "deleted": why})));
            }
        }
        let gone: HashSet<CellKey> = found.iter().map(|(k, _)| k.clone()).collect();
        if !gone.is_empty() {
            writes.retain(|k, _| !gone.contains(k));
            if built.side.is_some() {
                let mut kept: Ordered<Write> = Ordered::default();
                for (k, w) in old_writes.iter() {
                    if built.mv.key(k).map_or(true, |to| !gone.contains(&to)) {
                        kept.insert(k.clone(), w.clone());
                    }
                }
                let mut cleared: Vec<CellKey> = Vec::new();
                *built = self.replay_ops_with(ops, &kept, old, false, if again { Some(&mut cleared) } else { None }, false, back)?;
                *writes = std::mem::take(&mut built.writes);
                for k in &cleared {
                    writes.insert(k.clone(), Write { value: None, op_id: Value::Null });
                }
                writes.retain(|k, _| !gone.contains(k));
            }
        }
        Ok(found.into_iter().map(|(_, v)| v).collect())
    }

    /// api.py _deleted_since: how a deleted object, under its name now, came to be deleted by a
    /// commit after version `since` ("cube 'Copy' was deleted in version 3"), following the
    /// renames that moved it out of its name since.
    fn deleted_since(&self, kind: &str, name: &str, since: u64) -> Option<String> {
        let hist = &self.structure_history;
        for (i, h) in hist.iter().enumerate() {
            if h["version"].as_u64().unwrap_or(0) <= since || h["op"].as_str() != Some(&format!("delete_{kind}")) {
                continue;
            }
            let original = h[kind].as_str().unwrap_or("");
            let mut current = original.to_string();
            for later in &hist[i + 1..] {
                if later["op"] == "rename" && later["kind"] == kind && crate::meta::normalise(later["from"].as_str().unwrap_or("")) == crate::meta::normalise(&current) {
                    current = later["to"].as_str().unwrap_or("").to_string();
                }
            }
            if crate::meta::normalise(&current) == crate::meta::normalise(name) {
                let of = if kind == "element" || kind == "attribute" { format!(" of '{}'", h["dimension"].as_str().unwrap_or("")) } else { String::new() };
                return Some(format!("{kind} '{original}'{of} was deleted in version {}", h["version"]));
            }
        }
        None
    }

    // ----- 9. validate_sandbox -----------------------------------------------------------------
    pub fn validate_sandbox(&mut self, sandbox: &Value) -> Res<Value> {
        let sid = as_str(sandbox);
        let si = self.sandbox_index(&sid)?;
        let cube_names: Vec<String> = self.meta.cubes.iter().map(|c| c.name.clone()).collect();
        let mut violations = Vec::new();
        let sb_work = self.sandboxes[si].work();
        for (k, w) in sb_work.writes.iter() {
            if w.value.is_none() {
                continue; // clearing an input is always valid, even where a rule now calculates (8b.2: or a leaf became a total; G3: or a revert makes a leaf a total again)
            }
            match self.recheck(k.0, &k.1, w.value.as_ref()) {
                Ok(_) => {}
                Err(e) if e.kind == "Internal" => return Err(e),
                Err(e) => violations.push(json!({"cube": cube_names[k.0], "cell": self.names(k.0, &k.1), "problem": e.problem,
                                                 "suggestion": e.suggestion})),
            }
        }
        let mut checked: Vec<usize> = Vec::new();
        for (k, _) in sb_work.writes.iter() {
            if self.meta.cubes[k.0].of.is_none() || checked.contains(&k.0) {
                continue;
            }
            checked.push(k.0);
            let ac = k.0;
            let writes: Vec<(Vec<u32>, Option<In>)> =
                sb_work.writes.iter().filter(|(w, _)| w.0 == ac).map(|(w, x)| (w.1.clone(), x.value.clone())).collect();
            let values = self.texts_with(None, ac, writes.iter().map(|(k, v)| (k, v.as_ref())));
            if let Some((problem, suggestion)) = self.alias_problem(ac, &values) {
                violations.push(json!({"cube": cube_names[ac], "problem": problem, "suggestion": suggestion}));
            }
        }
        drop(sb_work);
        let sb = &self.sandboxes[si];
        if sb.base_version != self.version {
            violations.push(json!({"problem": format!("The base moved from version {} to {} since this sandbox branched.", sb.base_version, self.version),
                                   "suggestion": "Run refresh_sandbox, review any conflicts, then validate again."}));
        }
        let n = sb.work().writes.len();
        let warnings: Vec<&str> =
            if n == 0 && sb.structure.is_empty() { vec!["The sandbox has no writes; committing it changes nothing."] } else { vec![] };
        self.sandboxes[si].work_mut().validated = if violations.is_empty() { Some(n) } else { None };
        let mut found = self.rule_warnings(si);
        let mut unread = 0;
        if crate::rights::active() {
            // Security step 3: counted, never named or valued.
            let before = violations.len();
            violations.retain(|v| !self.hidden_cell(&v["cube"], &v["cell"]));
            unread = before - violations.len();
            for w in found.iter_mut() {
                let cube = w["cube"].clone();
                let Some(examples) = w["examples"].as_array().cloned() else { continue };
                let shown: Vec<Value> = examples.iter().filter(|x| !self.hidden_cell(&cube, &x["cell"]) && !self.names_hidden(x)).cloned().collect();
                if shown.len() < examples.len() {
                    w["examples_you_cannot_read"] = json!(examples.len() - shown.len());
                    w["examples"] = Value::Array(shown);
                }
            }
        }
        let mut result = Map::new();
        result.insert("context".into(), self.context(None, Some(&sid))?);
        result.insert("valid".into(), json!(violations.is_empty() && unread == 0));
        result.insert("violations".into(), json!(violations));
        if unread > 0 {
            result.insert("violations_you_cannot_read".into(), json!(unread));
        }
        result.insert("warnings".into(), json!(warnings));
        if !found.is_empty() {
            result.insert("rule_warnings".into(), Value::Array(found));
        }
        result.insert("checks".into(), json!(["every write is a valid input", "sandbox is current with the base", RULE_CHECK]));
        result.insert("note".into(), json!("The model defines no validation rules yet; only the listed checks ran."));
        Ok(Value::Object(result))
    }

    /// Dec 8: the cubes whose rule cells a sandbox can hold otherwise than the base, so the only
    /// ones rule_warnings scans (it took 2 s of every validate and commit of the sales model,
    /// for a structure change that worked out no rule): those it wrote to, those whose rules its
    /// own engine worked out again (Engine::rules_changed; all when not known), those the base
    /// has no place for, and every cube whose rules read one of them, on through the rules
    /// (a cube and its companion holding inputs under rules that stet, each way).
    /// NIISA_REBUILD=1 scans every cube, as before.
    pub(crate) fn rule_cubes_to_scan(&self, si: usize) -> Vec<bool> {
        let ov = self.sandboxes[si].overlay;
        let own = self.sandboxes[si].side.is_some();
        let eng = self.eng(Some(ov));
        let model = &eng.model;
        let n = model.cubes.len();
        // A sandbox behind the base reads the base as it branched: commits since may have filled
        // what it still shows empty (a revert with no writes of its own, seed 15), so every cube.
        if crate::structure::rebuild_only() || self.sandboxes[si].base_version != self.version {
            return vec![true; n];
        }
        let mut scan = match (own, &eng.rules_changed) {
            (false, _) => vec![false; n],
            (true, Some(ch)) if ch.len() == n => ch.clone(),
            (true, _) => return vec![true; n],
        };
        for (k, _) in self.sandboxes[si].work().writes.iter() {
            if let Some(x) = scan.get_mut(k.0) {
                *x = true;
            }
        }
        if own {
            let to_base = crate::structure::Move::new(model, &self.engine.model);
            for (ci, x) in scan.iter_mut().enumerate() {
                if to_base.cube_of(ci).is_none() {
                    *x = true;
                }
            }
        }
        // readers: for each cube, the cubes whose rules read it
        let mut readers: Vec<Vec<usize>> = vec![Vec::new(); n];
        for (ci, c) in model.cubes.iter().enumerate() {
            for r in &c.rules {
                for f in &r.refs {
                    if f.cube < n && !readers[f.cube].contains(&ci) {
                        readers[f.cube].push(ci);
                    }
                }
            }
            if let Some(h) = c.held.filter(|&h| h < n) {
                readers[h].push(ci);
                readers[ci].push(h);
            }
        }
        let mut todo: Vec<usize> = (0..n).filter(|&c| scan[c]).collect();
        while let Some(c) = todo.pop() {
            for &r in &readers[c] {
                if !scan[r] {
                    scan[r] = true;
                    todo.push(r);
                }
            }
        }
        scan
    }

    /// Rule cells the sandbox leaves empty although they exist, because the rule divides by an
    /// empty divisor or reads an empty cell of another cube; only those not already so in the
    /// base (api.py `_rule_warnings`): stored (fixed-type) cells only. Called with the sandbox's
    /// meta entered.
    pub(crate) fn rule_warnings(&self, si: usize) -> Vec<Value> {
        let found = self.rule_warnings_in(si, None);
        // Dec 11: NIISA_CHECK_RULE_SCAN=1: the cubes skipped hold nothing a scan of every cube finds.
        if std::env::var("NIISA_CHECK_RULE_SCAN").is_ok_and(|v| v == "1") {
            let every = self.rule_warnings_in(si, Some(vec![true; self.eng(Some(self.sandboxes[si].overlay)).model.cubes.len()]));
            assert_eq!(found, every, "NIISA_CHECK_RULE_SCAN: the cubes scanned miss warnings a scan of every cube finds");
        }
        found
    }

    fn rule_warnings_in(&self, si: usize, every: Option<Vec<bool>>) -> Vec<Value> {
        let ov = self.sandboxes[si].overlay;
        let own = self.sandboxes[si].side.is_some();
        let eng = self.eng(Some(ov));
        // A sandbox engine that kept every base value, with no writes over it: each cell it
        // leaves empty was empty in the base at its place there, so none is new. (Dec 6: the
        // scan of every empty rule cell took most of a structure commit at full size.)
        if every.is_none() && own && eng.kept_values && self.sandboxes[si].work().writes.is_empty() {
            return Vec::new();
        }
        let model = &eng.model;
        // A cell is compared with the base at its place there (api.py _rule_warnings, to_base):
        // a sandbox with its own model may number cubes otherwise or shape a cube otherwise
        // (restructure_cube); a cell with no place in the base was not empty there.
        let to_base = own.then(|| crate::structure::Move::new(model, &self.engine.model));
        let in_base = |ci: usize, coord: &[u32]| match &to_base {
            Some(mv) => mv.coord(ci, coord).is_some_and(|(bc, bk)| self.engine.is_empty_cell(bc, &bk)),
            None => self.engine.is_empty_cell(ci, coord),
        };
        let scan = every.unwrap_or_else(|| self.rule_cubes_to_scan(si));
        let mut found = Vec::new();
        for ci in 0..model.cubes.len() {
            if !scan[ci] {
                continue;
            }
            let mut by_rule: std::collections::BTreeMap<usize, Vec<(Vec<u32>, (&str, Option<(usize, Vec<u32>)>))>> = Default::default();
            for coord in eng.empty_cells_in(ov, ci, own) {
                if in_base(ci, &coord) || !model.is_leaf_coord(ci, &coord) {
                    continue;
                }
                let Some(ri) = model.winning(ci, &coord, true) else { continue };
                if eng.stets(eng.overlay_of(Some(ov)).as_deref(), ci, ri, &coord, true) {
                    continue; // an input cell there (4b.2c)
                }
                if let Some(b) = eng.rule_break(Some(ov), ci, ri, &coord) {
                    by_rule.entry(ri).or_default().push((coord, b));
                }
            }
            for (ri, broken) in by_rule {
                let examples: Vec<Value> = broken
                    .iter()
                    .take(RULE_WARNING_EXAMPLES)
                    .map(|(coord, (reason, read))| {
                        let mut e = Map::new();
                        e.insert("cell".into(), self.names(ci, coord));
                        e.insert("reason".into(), json!(reason));
                        if let Some((rc, k)) = read {
                            let names = self.read_names(Some(ov), ci, ri, coord, *rc, k);
                            e.insert("reads".into(), json!({"cube": self.meta.cubes[*rc].name, "cell": names}));
                            let cube = &self.meta.cubes[*rc];
                            if let (true, Some(of), false, "empty lookup") = (cube.kind == "attribute", &cube.of, k.contains(&crate::model::NO_ELEMENT), *reason) {
                                let dim = |p: usize| &self.meta.dimensions[cube.dims[p]].name;
                                e.insert("blank_attribute".into(), json!({"dimension": of, "element": names[dim(0)], "attribute": names[dim(1)]}));
                            }
                        }
                        Value::Object(e)
                    })
                    .collect();
                found.push(json!({"cube": self.meta.cubes[ci].name, "rule": model.cubes[ci].rules[ri].name,
                                  "cells_left_empty": broken.len(), "examples": examples}));
            }
        }
        // allocate (docs/allocations.md; api.py _untied_pools): pools whose parts do not sum to
        // them, but for those already so in the base.
        // Dec 8: only the cubes scanned above (the others hold the base's pools), in each model by name
        let scanned: HashSet<String> = (0..model.cubes.len()).filter(|&c| scan[c]).map(|c| normalise(&model.cubes[c].name)).collect();
        let in_base = |c: usize| scanned.contains(&normalise(&self.engine.model.cubes[c].name));
        let base: HashMap<(String, String), HashMap<(String, Vec<String>), (Q, Q)>> = untied_pools(&self.engine, None, &in_base)
            .into_iter()
            .map(|(ci, ri, pools)| {
                let m = &self.engine.model;
                ((m.cubes[ci].name.clone(), m.cubes[ci].rules[ri].name.clone()),
                 pools.into_iter().map(|(pc, k, v, a)| ((m.cubes[pc].name.clone(), element_names(m, pc, &k)), (v, a))).collect())
            })
            .collect();
        for (ci, ri, pools) in untied_pools(eng, Some(ov), &|c| scan[c]) {
            let known = base.get(&(model.cubes[ci].name.clone(), model.cubes[ci].rules[ri].name.clone()));
            let new: Vec<(usize, Vec<u32>, Q, Q)> = pools.into_iter().filter(|(pc, k, v, a)| {
                known.and_then(|m| m.get(&(model.cubes[*pc].name.clone(), element_names(model, *pc, k)))) != Some(&(*v, *a))
            }).collect();
            if new.is_empty() {
                continue;
            }
            let examples: Vec<Value> = new.iter().take(RULE_WARNING_EXAMPLES).map(|(pc, k, v, a)| {
                let scale = model.cell_type(*pc, k).scale;
                let left = v.try_sub(*a).unwrap_or(Q::ZERO);
                json!({"pool": {"cube": model.cubes[*pc].name, "cell": self.names(*pc, k)}, "value": fixed_text(*v, scale),
                       "allocated": fixed_text(*a, scale), "left": fixed_text(left, scale),
                       "reason": if a.is_zero() { "no part reads it: its driver total is empty or 0" }
                                 else { "the parts fall short: the driver total is not the sum of the parts' drivers" }})
            }).collect();
            found.push(json!({"cube": model.cubes[ci].name, "rule": model.cubes[ci].rules[ri].name, "pools_not_allocated": new.len(), "examples": examples}));
        }
        found
    }

    // ----- 10. commit_sandbox ------------------------------------------------------------------
    pub fn commit_sandbox(&mut self, sandbox: &Value) -> Res<Value> {
        self.commit_sandbox_keeping(sandbox, false)
    }

    /// commit_sandbox as the tool: keep_mine (Dec 8) lets a sandbox replace what other commits
    /// changed since it branched, once a refresh has found it.
    pub fn commit_sandbox_tool(&mut self, args: &serde_json::Map<String, Value>) -> Res<Value> {
        let keep_mine = crate::api::truthy(args.get("keep_mine"));
        self.commit_sandbox_keeping(args.get("sandbox").unwrap_or(&Value::Null), keep_mine)
    }

    fn commit_sandbox_keeping(&mut self, sandbox: &Value, keep_mine: bool) -> Res<Value> {
        let done = self.commit_sandbox_now(sandbox, keep_mine);
        crate::memory::release_freed(); // the sandbox's writes and overlay are gone, or folded in
        done
    }

    fn commit_sandbox_now(&mut self, sandbox: &Value, keep_mine: bool) -> Res<Value> {
        let _accepted = crate::engine::budget::pause(); // finishes work already accepted (a commit is never stopped partway)
        // Dec 11: the last structure commit's carry is over (the links filled after it).
        if let Some((_, to, pin, _)) = self.link_carry.take() {
            if to == self.engine.id {
                self.engine.unpin_version(pin);
            }
        }
        let sid = as_str(sandbox);
        let mut si = self.sandbox_index(&sid)?;
        self.check_peer_cycles(si)?;
        // Security step 2b: every cell written is checked again, against the grants as they are now.
        if self.sandboxes[si].structure.is_empty() {
            let mut rights: HashMap<usize, Option<crate::rights::CubeRights>> = HashMap::new();
            let n = self.sandboxes[si].work().writes.iter()
                .filter(|(k, _)| rights.entry(k.0).or_insert_with(|| self.cube_rights_of(k.0)).as_ref().is_some_and(|r| r.level(&k.1) < 2))
                .count();
            if n > 0 {
                return Err(api_err(format!("Sandbox '{sid}' wrote {n} cells you may no longer write, so it was not committed."),
                                   vec!["discard_sandbox".into()], "The grants, the rights rules or the cells they read changed since those writes. Discard the sandbox and write again, or ask a model admin."));
            }
        }
        // A cell's record is about 200 bytes and 4 a dimension (JSON, with its history entry).
        self.disk_room(self.sandboxes[si].work().writes.len() as u64 * 300)?;
        let mut refreshed = None;
        if self.sandboxes[si].base_version != self.version {
            // 8a.5c: rebase first, as refresh_sandbox does; commit only when no cell or subset both
            // changed and no base input was cleared, else stop with the sandbox refreshed for review.
            let from = self.sandboxes[si].base_version;
            refreshed = Some(from);
            let done = self.refresh_sandbox_now(sandbox)?;
            let mut met: Vec<Value> = done["conflicts"].as_array().cloned().unwrap_or_default();
            met.extend(done.get("inputs_cleared").and_then(|c| c.as_array()).cloned().unwrap_or_default());
            met.extend(done.get("writes_dropped").and_then(|c| c.as_array()).cloned().unwrap_or_default());
            let total = done["conflicts_count"].as_u64().unwrap_or(0) as usize + done.get("inputs_cleared_count").and_then(|n| n.as_u64()).unwrap_or(0) as usize
                + done.get("writes_dropped").and_then(|c| c.as_array()).map(|a| a.len()).unwrap_or(0);
            if total > 0 {
                let shown: Vec<String> = met.iter().take(COMMIT_CONFLICTS_SHOWN).map(met_label).collect();
                let more = if total > COMMIT_CONFLICTS_SHOWN { format!(" (and {} more)", total - shown.len()) } else { String::new() };
                si = self.sandbox_index(&sid)?;
                let by = self.sandboxes[si].work().contested.join("; ");
                return Err(api_err(
                    format!("Sandbox '{sid}' branched at version {from} and the base has since changed what it changes: {}{more}. \
                             It is now refreshed onto version {}, keeping its own values, but was not committed. Its values would replace: {by}.",
                            shown.join("; "), self.version),
                    vec!["commit_sandbox".into(), "keep_mine".into(), "write_cells".into(), "discard_sandbox".into()],
                    "Read those cells. To keep the other changes, write their values into this sandbox, or discard it; \
                     to replace them with this sandbox's values, commit again with keep_mine: true.",
                ));
            }
            si = self.sandbox_index(&sid)?;
        }
        // Dec 8 (the overwrite warning; the second agent trial: an agent refused over its partner's
        // cells refreshed and committed again, silently replacing the partner's plan).
        if !keep_mine && !self.sandboxes[si].work().contested.is_empty() {
            let by = self.sandboxes[si].work().contested.join("; ");
            return Err(api_err(
                format!("Sandbox '{sid}' would replace changes other commits made since it branched ({by}), so it was not committed."),
                vec!["keep_mine".into(), "diff_sandbox".into(), "write_cells".into(), "discard_sandbox".into()],
                "Commit with keep_mine: true to replace them with this sandbox's values; or write the other values into it (diff_sandbox \
                 with cells compares them), or discard it.",
            ));
        }
        let t = std::time::Instant::now();
        let mut found = None;
        if { let w = self.sandboxes[si].work_mut(); w.validated != Some(w.writes.len()) } {
            // Validate now rather than make the agent call validate_sandbox first (with the
            // sandbox's own model, if it has one).
            self.enter(&sid);
            let check = self.validate_sandbox(sandbox);
            self.leave();
            let check = check?;
            if check["valid"] != json!(true) {
                let problems: Vec<String> =
                    check["violations"].as_array().unwrap().iter().take(5).map(|v| v["problem"].as_str().unwrap_or("").to_string()).collect();
                return Err(api_err(
                    format!("Sandbox '{sid}' fails validation, so it was not committed: {}", problems.join("; ")),
                    vec!["validate_sandbox".into(), "write_cells".into(), "discard_sandbox".into()],
                    "Fix or rewrite the cells listed (validate_sandbox shows each with a suggestion), then commit again.",
                ));
            }
            // The validation just made found them (the scan of every empty rule cell is long).
            found = Some(check.get("rule_warnings").and_then(|w| w.as_array()).cloned().unwrap_or_default());
        }
        crate::structure::phase("commit validate", t);
        let t = std::time::Instant::now();
        let found = match found {
            Some(f) => f,
            None => {
                self.enter(&sid);
                let f = self.rule_warnings(si);
                self.leave();
                f
            }
        };
        crate::structure::phase("commit rule_warnings", t);
        let t = std::time::Instant::now();
        let version = self.version + 1;
        // The rebuild path (8a.3): a sandbox with its own model becomes the base, as an engine
        // built from its inputs under that model.
        let rebuilt = match self.sandboxes[si].side.filter(|s| self.sides[s].doc.is_some()) {
            // 8a.5: the sandbox's own engine holds its cells already; fold its overlay in.
            Some(side) if !crate::structure::rebuild_only() && self.sides.get_mut(&side).unwrap().engine.fold_overlay(self.sandboxes[si].overlay) => {
                Some((None, side))
            }
            Some(side) => {
                let cells = self.input_cells(Some(self.sandboxes[si].overlay))?;
                let rn = self.side_renames(&self.sides[&side].engine.model);
                let text = crate::compile::export_model(&crate::compile::parse_model_with(self.sides[&side].doc.as_ref().unwrap(), Some(&rn.ledger(&self.base_ledger())))
                    .map_err(|e| internal(e.problem))?).to_string();
                let mut model = crate::model::Model::from_text(&text).map_err(internal)?;
                model.renames = self.sides[&side].engine.model.renames.clone(); // 8b.1: the chain carries on in the base
                let mut engine = crate::engine::Engine::<K>::load_waiting(None, model, &cells).map_err(internal)?;
                self.feed_texts(&mut engine, Some(self.sandboxes[si].overlay)).map_err(internal)?;
                Some((Some(engine), side))
            }
            None => None,
        };
        crate::structure::phase("commit fold_overlay", t);
        let t = std::time::Instant::now();
        let mut sb = self.sandboxes.remove(si);
        let work = std::mem::take(sb.work_mut());
        // Commit by fold (docs/roadmap.md, Order item 0.5): the sandbox's own results become the
        // base's, with no second recalculation; NIISA_COMMIT_RECALC=1 recalculates in the base.
        // Folded only after the old values are read for the history (below); else dropped now.
        let fold = rebuilt.is_none() && !commit_recalc();
        if !fold {
            self.drop_overlay(sb.overlay);
        }
        let mut changed = 0;
        let mut logged: Vec<CellKey> = Vec::new();
        // 8b.2: a type change's same-value writes: no change to the history, but the log carries
        // each at its new type, since the stored scale of its data file may change.
        let mut retyped: Vec<Value> = Vec::new();
        // A cell's value before the commit, read in the base. A sandbox with its own model numbers
        // cubes by name, which keeps every committed cube's id except the companions of held
        // inputs (#_input_C), made again at the end after any cube the sandbox added: so a cell
        // goes over to the base's ids by name (Move), and one with no cube or element there is
        // one the sandbox added, empty in the base.
        // restructure_cube (Dec 6): cubes whose dimensions the commit changes; their history,
        // spread patterns and history files go to the cells in the new shape (api.py _reshape_history).
        let reshapes: Vec<crate::structure::Reshape> = match &rebuilt {
            Some((engine, side)) => {
                let mine = &engine.as_ref().unwrap_or(&self.sides[side].engine).model;
                crate::structure::Move::new(&self.engine.model, mine).reshapes(version)
            }
            None => Vec::new(),
        };
        if !reshapes.is_empty() {
            // a remove (not an add's undo, which builds before read): state.json says so first
            let removes = sb.structure.iter().any(|op| op["op"] == "remove_cube_dimension" && op.get("put_back").is_none());
            if let Some(p) = self.persist.as_ref().filter(|_| removes) {
                crate::persist::mark_removed(p.dir()).map_err(internal)?;
            }
            let t = std::time::Instant::now();
            self.set_aside_dropped(&reshapes, version, &sb.id)?;
            crate::structure::phase("commit set aside", t);
            self.reshape_history(&reshapes);
        }
        let to_base = match &rebuilt {
            Some((engine, side)) => {
                let mine = &engine.as_ref().unwrap_or(&self.sides[side].engine).model;
                Some(crate::structure::Move::new(mine, &self.engine.model))
            }
            None => None,
        };
        let base_key = |k: &CellKey| -> Option<CellKey> {
            let m = &self.engine.model;
            let (ci, coord) = match &to_base {
                Some(mv) => mv.coord(k.0, &k.1)?,
                None => (k.0, k.1.clone()),
            };
            (ci < m.cubes.len() && coord.len() == m.ndims(ci) && coord.iter().enumerate().all(|(p, &e)| (e as usize) < m.dim(ci, p).n()))
                .then_some((ci, coord))
        };
        for (k, w) in work.writes.iter() {
            // A cell that is a total in the base held no input there (api.py, Dec 5, G3).
            let old = base_key(k).filter(|b| self.engine.model.is_leaf_coord(b.0, &b.1)).and_then(|b| self.value(None, b.0, &b.1));
            if same_value(old, w.value.as_ref()) {
                if w.op_id == json!(crate::api::RETYPED) {
                    retyped.push(json!([k.0, k.1, crate::persist::opt_in_json(w.value.as_ref())]));
                }
                continue;
            }
            let entry = HistEntry { version, sandbox: sb.id.clone(), op_id: w.op_id.clone(), old, new: w.value.clone() };
            match self.history.get_mut(k) {
                Some(entries) => entries.push(entry),
                None => self.history.insert(k.clone(), vec![entry]),
            }
            logged.push(k.clone());
            changed += 1;
        }
        // Dec 6: the base's text cells of reshaped cubes go to the new shape too (they stayed at
        // the old one until a restart), after the loop above read each cell's old value there.
        for r in &reshapes {
            self.text.reshape_base(r.cube, |k| r.forward(k));
        }
        crate::structure::phase("commit history", t);
        let t = std::time::Instant::now();
        let no_side = rebuilt.is_none();
        // The sandbox's own engine kept every base value (Engine::kept_values), folded in as it is.
        let kept = matches!(&rebuilt, Some((None, side)) if self.sides[side].engine.kept_values);
        let mut seed: Option<u64> = None; // the base engine the sandbox's engine replaces
        match rebuilt {
            // Folded: the numbers are in the base now; text goes to the base's text store.
            None if fold && self.engine.fold_into_base(sb.overlay) => {
                crate::log::event(crate::log::Level::Debug, "commit_folded", json!({"sandbox": sid, "inputs": logged.len()}));
                self.drop_overlay(sb.overlay);
                let texts: Vec<&CellKey> = logged.iter().filter(|k| self.model().cell_type(k.0, &k.1).text).collect();
                self.apply(None, texts.into_iter().map(|k| (k, work.writes.get(k).unwrap().value.as_ref())))?
            }
            None => {
                if fold {
                    self.drop_overlay(sb.overlay); // behind the base: worked out again there
                }
                crate::log::event(crate::log::Level::Debug, "commit_recalculated", json!({"sandbox": sid, "inputs": logged.len(),
                                                                                         "why": if fold { "behind the base" } else { "NIISA_COMMIT_RECALC" }}));
                self.apply(None, logged.iter().map(|k| (k, work.writes.get(k).unwrap().value.as_ref())))?
            }
            Some((engine, side)) => {
                // Numbers are in the new engine already; text goes to the base's text store (once
                // the base knows the sandbox's cubes and elements).
                let model = &engine.as_ref().unwrap_or(&self.sides[&side].engine).model;
                let texts: Vec<CellKey> = logged.iter().filter(|k| model.cell_type(k.0, &k.1).text).cloned().collect();
                // 8b.2: text that became a number leaves the base's text store.
                let numbered: Vec<CellKey> = logged.iter().filter(|k| work.writes.get(k).is_some_and(|w| w.op_id == json!(crate::api::RETYPED))
                                                            && !model.cell_type(k.0, &k.1).text).cloned().collect();
                // Dec 11: the cubes whose cells came over exactly (no write, no rename, the sandbox's
                // own engine as the derives made it), so link caches read from the old engine stay.
                let carry = (engine.is_none() && work.writes.is_empty() && !sb.structure.iter().any(|op| op["op"] == "rename"))
                    .then(|| self.sides[&side].engine.cells_as_base.clone()).flatten()
                    .map(|same| (self.engine.id, same.iter().enumerate().map(|(c, &ok)| (ok && c < self.engine.model.cubes.len()).then(|| self.engine.latest_change(c))).collect::<Vec<_>>()));
                seed = Some(self.engine.id);
                self.swap_base(engine, side);
                self.link_carry = carry.map(|(from, cubes)| (from, self.engine.id, self.engine.pin_version(), cubes));
                if !reshapes.is_empty() {
                    std::sync::Arc::make_mut(&mut self.engine.model.reshapes).extend(reshapes.iter().cloned());
                    let all = self.engine.model.reshapes.clone();
                    for load in self.loads.iter_mut() {
                        load.reshape(&all);
                    }
                }
                for k in numbered {
                    self.text.set_base(k.0, &k.1, None);
                }
                self.apply(None, texts.iter().map(|k| (k, work.writes.get(k).unwrap().value.as_ref())))?;
            }
        }
        let mut cells: Vec<(usize, Option<Vec<Vec<u32>>>)> = Vec::new();
        logged.iter().for_each(|k| crate::rights::log_cell(&mut cells, k));
        self.note_cells_changed(cells); // folded numbers skip apply
        crate::structure::phase("commit swap", t);
        // Dec 8 (load back directly): the number cells the sandbox brought back are in the base's
        // engine now (it is the sandbox's); their history goes to load files, as load_data's does.
        let t = std::time::Instant::now();
        let brought_loads = match work.brought.as_ref().filter(|b| b.1 > 0) {
            Some((b, _)) if !no_side => self.commit_brought(b, &work.writes, version, &sb.id)?,
            _ => Vec::new(),
        };
        crate::structure::phase("commit brought back", t);
        let summed_loads = if work.summed > 0 && !no_side { self.commit_summed(&sb.structure, &work.writes, version, &sb.id)? } else { Vec::new() };
        let brought_loads: Vec<Value> = brought_loads.into_iter().chain(summed_loads).collect();
        let t = std::time::Instant::now();
        let mut cubes: Vec<usize> = work.writes.iter().map(|(k, _)| k.0).collect();
        cubes.dedup();
        for ac in cubes {
            self.refresh_aliases(ac);
        }
        if std::env::var("NIISA_TEST_PANIC_MIDWAY").is_ok_and(|t| t == "commit_sandbox") {
            panic!("NIISA_TEST_PANIC_MIDWAY: commit_sandbox"); // tests: the base changed, nothing logged yet
        }
        let structure = self.commit_structure(&sb.structure, version, &sb.id)?;
        if let Some(was) = seed {
            self.seed_base_parsed(&sb.structure, was);
        }
        if no_side {
            // Descriptions set without a rebuild (fix 2): into the base's meta; the document has
            // them from commit_structure.
            // Open sandboxes on the base's meta keep the labels they branched with (Dec 8): each
            // keeps what this commit replaced, put back while a call reads it, until it refreshes.
            for op in sb.structure.iter().filter(|op| crate::structure::is_sandbox_label(op)) {
                let back = crate::structure::apply_label_undo(&mut self.meta, op);
                if crate::structure::is_reorder_op(op) {
                    // Dec 9: the base's engine has the order too (lastleaf reads it).
                    crate::structure::apply_reorder_model(&mut self.engine.model, &self.meta, op);
                }
                if crate::structure::is_name_label(op) {
                    // Dec 10: and the name (its ledger, which every later compile reads).
                    crate::structure::rename_in_engine(&mut self.engine, op);
                    *self.compiled.ledger.lock().unwrap() = None; // the base's names changed in place
                }
                for other in self.sandboxes.iter_mut().filter(|o| o.side.is_none()) {
                    other.work_mut().labels_back.push(back.clone());
                }
            }
        }
        if logged.is_empty() && retyped.is_empty() && work.spread_here.is_empty() && (sb.structure.is_empty() || kept) {
            self.empty_versions.insert(version);
        }
        self.version = version;
        for k in &work.spread_here {
            let mut p = work.patterns[k].clone();
            p.version = Some(version);
            std::sync::Arc::make_mut(&mut self.patterns).insert(k.clone(), p);
        }
        let spread: Vec<CellKey> = work.spread_here.iter().cloned().collect();
        crate::structure::phase("commit structure", t);
        let t = std::time::Instant::now();
        let about = self.about_commit(version, Some((&sb.id, &sb.name, &sb.parent, &sb.by)), &spread);
        let counted: Vec<(usize, bool, usize)> = logged.iter().filter_map(|k| self.history.get(k).and_then(|l| l.last()).map(|e| (k.0, crate::activity::is_text(e), 1))).collect();
        self.index_cells(version, counted);
        if self.persist.is_some() {
            let entries: Vec<(&CellKey, &HistEntry)> = logged.iter().map(|k| (k, self.history.get(k).unwrap().last().unwrap())).collect();
            let mut rec = self.commit_record(version, entries.into_iter(), work.spread_here.iter().map(|k| (k, &self.patterns[k])));
            rec["about"] = about;
            if !structure.is_empty() {
                rec["structure"] = Value::Array(structure);
            }
            if !retyped.is_empty() {
                rec["retyped"] = Value::Array(retyped);
            }
            if !reshapes.is_empty() {
                rec["reshape"] = Value::Array(reshapes.iter().map(|r| r.to_json()).collect());
            }
            if !brought_loads.is_empty() {
                rec["loads"] = Value::Array(brought_loads.clone());
            }
            self.log_commit(rec);
        }
        crate::structure::phase("commit log", t);
        // A server that saves nothing still knows when each commit was made.
        self.commit_times.entry(version).or_insert_with(crate::log::now_iso);
        let note = if self.sandboxes.is_empty() {
            "The sandbox is closed."
        } else {
            "The sandbox is closed. Other open sandboxes are now behind the base; commit_sandbox refreshes them itself unless they changed the same cells."
        };
        let brought_n = brought_loads.iter().map(|d| d["cells"].as_u64().unwrap_or(0) as usize).sum::<usize>();
        let mut result = json!({"context": self.context(None, None)?, "committed": sid, "version": version, "cells_changed": changed + brought_n});
        if let Some(from) = refreshed {
            result["refreshed_from_version"] = json!(from);
        }
        if !sb.structure.is_empty() {
            result["structure_changes"] = json!(sb.structure.len());
        }
        if !found.is_empty() {
            result["rule_warnings"] = Value::Array(found);
        }
        result["note"] = json!(note);
        Ok(result)
    }

    /// Dec 7 (api.py _reshape_history): the base's inputs that `reshapes` give nowhere to go (on
    /// the elements a remove drops), with their history, set aside under the commit's version.
    /// Dec 8: streamed as records (AsideRecords) to files beside a durable model (memory for one
    /// that keeps nothing on disk), never held as a map of cells: 69M cells of the sales model
    /// took the commit past the test server's 23 GB.
    fn set_aside_dropped(&mut self, reshapes: &[crate::structure::Reshape], version: u64, _sid: &str) -> Res<()> {
        let folder = self.persist.as_ref().map(|p| p.dir().join("aside"));
        if let Some(f) = &folder {
            crate::persist::make_dir(f).map_err(internal)?;
        }
        let mut found = Vec::new();
        for (i, r) in reshapes.iter().filter(|r| r.drops()).enumerate() {
            let ci = r.cube;
            let model = &self.engine.model;
            if ci >= model.cubes.len() || model.cubes[ci].held_of.is_some() {
                continue;
            }
            let file = |ext: &str| folder.as_ref().map(|f| f.join(format!("{version}-{i}.{ext}")));
            let mut at_drop = AsideRecords::create(file("drop"))?;
            let mut before = AsideRecords::create(file("hist"))?;
            // the inputs (numbers in the cube and its companion, then text) at the drop
            let held: Vec<usize> = (0..model.cubes.len()).filter(|&x| model.cubes[x].held_of == Some(ci)).collect();
            for x in std::iter::once(ci).chain(held) {
                let mut k = vec![0u32; model.ndims(x)];
                let ruled = !model.cubes[x].rules.is_empty();
                for (key, _) in self.engine.base_cells_sorted(x) {
                    self.engine.unpack_key(x, key, &mut k);
                    if r.forward(&k).is_some() || (ruled && model.winning(x, &k, true).is_some()) {
                        continue;
                    }
                    if let Some(v) = self.value(None, x, &k) {
                        at_drop.put(&k, None, Some(v))?;
                    }
                }
            }
            for (c, id) in self.text.cells(None, ci) {
                if r.forward(&c).is_none() {
                    at_drop.put(&c, None, Some(V::Text(id)))?;
                }
            }
            // their history: the commits' (in memory) and the history files'
            for (k, list) in self.history.iter().filter(|(k, _)| k.0 == ci && r.forward(&k.1).is_none()) {
                for e in list {
                    before.put(&k.1, Some(e.version), e.old)?;
                }
            }
            for load in self.loads.iter().filter(|l| l.cube == ci && l.len() > 0) {
                load.each_old(|c, v, old| match c {
                    Some(c) if r.forward(&c).is_none() => before.put(&c, Some(v), old).map_err(|e| e.problem),
                    _ => Ok(()),
                }).map_err(internal)?;
            }
            let cells = at_drop.n;
            let (at_drop, before) = (at_drop.finish()?, before.finish()?);
            if cells == 0 && matches!(&before, AsideData::Mem(b) if b.is_empty()) {
                continue;
            }
            let nd = model.ndims(ci);
            found.push(Aside { cube: model.cubes[ci].name.clone(), dims: (0..nd).map(|p| model.dim(ci, p).name.clone()).collect(),
                               tables: (0..nd).map(|p| model.dim(ci, p).names.clone()).collect(), at_drop, before, cells });
        }
        if found.is_empty() {
            return Ok(());
        }
        if let Some(f) = &folder {
            write_aside(f, version, &found).map_err(internal)?;
        }
        self.set_aside.insert(version, found);
        Ok(())
    }

    /// Dec 8 (load back directly): at the commit of a sandbox that brought cells back, their
    /// history (no value before, the value brought back) as one load file per cube, in coordinate
    /// order: the cells read from the set-aside again, keyed into the base's model (the
    /// sandbox's now), sorted by a key that orders as the coordinates do. Returns the log's
    /// descriptions; the histories join `loads`.
    fn commit_brought(&mut self, b: &crate::structure::BringBack, taken: &Ordered<Write>, version: u64, sid: &str) -> Res<Vec<Value>> {
        let model = &self.engine.model;
        // per cube: (order key, units, scale) (Float as its bits, scale u32::MAX)
        let mut by_cube: HashMap<usize, Vec<(u128, i64, u32)>> = HashMap::new();
        let widths: Vec<Vec<u32>> = (0..model.cubes.len()).map(|c| (0..model.ndims(c))
            .map(|q| u32::BITS - (model.dim(c, q).n().max(2) as u32 - 1).leading_zeros()).collect()).collect();
        if widths.iter().any(|w| w.iter().sum::<u32>() > 128) {
            return Err(internal("a cube's coordinates do not fit the commit's order key"));
        }
        let meta = &self.meta;
        self.each_brought(model, b, |k| taken.get(k).is_some() || on_deleted(meta, k), |c, coord, v| {
            let (n, s) = match v {
                V::Fixed(n, s) => (i64::try_from(n).map_err(|_| internal("a value brought back is too large"))?, s),
                V::Float(f) => (f.to_bits() as i64, u32::MAX),
                V::Text(_) => return Ok(()), // a write of the sandbox
            };
            let key = coord.iter().zip(&widths[c]).fold(0u128, |k, (&e, &w)| (k << w) | e as u128);
            by_cube.entry(c).or_default().push((key, n, s));
            Ok(())
        })?;
        self.write_loads(by_cube, &widths, &json!(b.op_id), version, sid)
    }

    /// Dec 8: per cube, cells keyed by their order key (`widths`, as commit_brought makes them),
    /// with their units and scale (a Float as its bits, scale u32::MAX), into load files whose
    /// history is the commit's (set at `version` from nothing), as load_data's are.
    fn write_loads(&mut self, mut by_cube: HashMap<usize, Vec<(u128, i64, u32)>>, widths: &[Vec<u32>], op_id: &Value, version: u64, sid: &str) -> Res<Vec<Value>> {
        let dir = self.persist.as_ref().map(|p| p.dir().to_path_buf());
        let mut descs = Vec::new();
        let mut cubes: Vec<usize> = by_cube.keys().copied().collect();
        cubes.sort();
        for c in cubes {
            let mut cells = by_cube.remove(&c).unwrap();
            rayon::slice::ParallelSliceMut::par_sort_unstable_by_key(&mut cells[..], |x| x.0);
            let w = &widths[c];
            let mut coord = vec![0u32; w.len()];
            let mut out = crate::loadhist::LoadHist::writer(dir.as_deref(), version, sid, op_id, c, w.len()).map_err(internal)?;
            for (key, n, s) in cells {
                let mut k = key;
                for q in (0..w.len()).rev() {
                    coord[q] = (k & ((1u128 << w[q]) - 1)) as u32;
                    k >>= w[q];
                }
                let v = if s == u32::MAX { V::Float(f64::from_bits(n as u64)) } else { V::Fixed(n as i128, s) };
                out.put(&coord, None, Some(v_in(v)?)).map_err(internal)?;
            }
            let n = out.n;
            let (hist, desc) = out.finish().map_err(internal)?;
            self.loads.push(hist);
            if let Some(p) = self.persist.as_mut() {
                p.count(desc["bytes"].as_u64().unwrap_or(0));
            }
            self.index_cells(version, vec![(c, false, n)]);
            descs.push(desc);
        }
        Ok(descs)
    }

    /// Dec 8 (restructure_cube remove keep sum): the cells the sandbox's removes with keep sum
    /// made are in the base's engine now (it is the sandbox's); their history goes to load files,
    /// as brought-back cells' does: every input of those cubes (and their companions) the
    /// sandbox did not write (`taken`).
    fn commit_summed(&mut self, structure: &[Value], taken: &Ordered<Write>, version: u64, sid: &str) -> Res<Vec<Value>> {
        let model = &self.engine.model;
        let widths: Vec<Vec<u32>> = (0..model.cubes.len()).map(|c| (0..model.ndims(c))
            .map(|q| u32::BITS - (model.dim(c, q).n().max(2) as u32 - 1).leading_zeros()).collect()).collect();
        if widths.iter().any(|w| w.iter().sum::<u32>() > 128) {
            return Err(internal("a cube's coordinates do not fit the commit's order key"));
        }
        let mut by_cube: HashMap<usize, Vec<(u128, i64, u32)>> = HashMap::new();
        let summed: Vec<String> = structure.iter().filter(|op| op["op"] == "remove_cube_dimension" && op["sum"] == json!(true))
            .map(|op| normalise(op["cube"].as_str().unwrap_or_default())).collect();
        for rc in (0..model.cubes.len()).filter(|&c| model.cubes[c].held_of.is_none() && summed.contains(&normalise(&model.cubes[c].name))) {
            for x in std::iter::once(rc).chain((0..model.cubes.len()).filter(|&x| model.cubes[x].held_of == Some(rc))) {
                let ruled = !model.cubes[x].rules.is_empty();
                let mut k = vec![0u32; model.ndims(x)];
                for (key, raw) in self.engine.base_cells_sorted(x) {
                    self.engine.unpack_key(x, key, &mut k);
                    if (ruled && model.winning(x, &k, true).is_some()) || taken.get(&(x, k.clone())).is_some() {
                        continue;
                    }
                    let order = k.iter().zip(&widths[x]).fold(0u128, |o, (&e, &w)| (o << w) | e as u128);
                    by_cube.entry(x).or_default().push((order, raw, model.store_scale(x, &k)));
                }
            }
        }
        self.write_loads(by_cube, &widths, &json!(crate::api::SUMMED), version, sid)
    }

    /// Dec 7 (api.py _bring_back): for a revert of version `only` or a restore of version
    /// `since` (only None), each input set aside by removes after `since`, at its value then (the
    /// old value of the first change after it: for a revert, the value at the drop), keyed in
    /// `model` (the sandbox's), where its cube has its elements again and `taken` (the sandbox's
    /// own writes) does not hold it. Dec 8: handed to `f` one at a time (69M at full size).
    pub(crate) fn each_brought(&self, model: &crate::model::Model, b: &crate::structure::BringBack, taken: impl Fn(&CellKey) -> bool,
                               mut f: impl FnMut(usize, &[u32], V) -> Res<()>) -> Res<()> {
        let asides: Vec<(u64, &Aside)> = self.set_aside.range(b.since + 1..).filter(|(v, _)| b.only.is_none_or(|o| o == **v))
            .flat_map(|(v, list)| list.iter().map(move |a| (*v, a))).collect();
        // the same cell set aside twice (two removes since): the first wins (a set only then)
        let mut seen: Option<HashSet<CellKey>> = (asides.len() > 1).then(HashSet::new);
        for (_, a) in asides {
            let Some(c) = model.cubes.iter().position(|x| normalise(&x.name) == normalise(&a.cube) && x.held_of.is_none() && !x.attribute) else { continue };
            let nd = model.ndims(c);
            let mut mine: Vec<String> = (0..nd).map(|q| normalise(&model.dim(c, q).name)).collect();
            let mut theirs: Vec<String> = a.dims.iter().map(|d| normalise(d)).collect();
            mine.sort();
            theirs.sort();
            if mine != theirs {
                continue;
            }
            let at: Vec<usize> = (0..nd).map(|q| a.dims.iter().position(|d| normalise(d) == normalise(&model.dim(c, q).name)).unwrap()).collect();
            // each dimension's elements then, as the sandbox numbers them now (a map made once)
            let to_now: Vec<Vec<Option<u32>>> = (0..nd).map(|q| {
                let now: HashMap<String, u32> = model.dim(c, q).names.iter().enumerate().map(|(i, n)| (normalise(n), i as u32)).collect();
                a.tables[at[q]].iter().map(|n| now.get(&normalise(n)).copied()).collect()
            }).collect();
            // a restore: each cell's first change after `since` (a revert's is its drop)
            let mut first: HashMap<Vec<u32>, (u64, Option<V>)> = HashMap::new();
            if b.only.is_none() {
                each_aside_record(&a.before, a.dims.len(), true, |coord, ver, old| {
                    let ver = ver.unwrap_or(0);
                    if ver > b.since {
                        let e = first.entry(coord.to_vec()).or_insert((ver, old));
                        if ver < e.0 {
                            *e = (ver, old);
                        }
                    }
                    Ok(())
                })?;
            }
            let mut to = vec![0u32; nd];
            let mut push = |coord: &[u32], old: Option<V>| -> Res<()> {
                let Some(old) = old else { return Ok(()) };
                for q in 0..nd {
                    match to_now[q].get(coord[at[q]] as usize).copied().flatten() {
                        Some(e) => to[q] = e,
                        None => return Ok(()),
                    }
                }
                if taken(&(c, to.clone())) || seen.as_mut().is_some_and(|s| !s.insert((c, to.clone()))) {
                    return Ok(());
                }
                f(c, &to, old)
            };
            each_aside_record(&a.at_drop, a.dims.len(), false, |coord, _, val| {
                let old = match first.remove(coord) {
                    Some((_, o)) => o,
                    None => val,
                };
                push(coord, old)
            })?;
            let mut rest: Vec<(Vec<u32>, (u64, Option<V>))> = first.into_iter().collect();
            rest.sort_by(|x, y| x.0.cmp(&y.0));
            for (coord, (_, old)) in rest {
                push(&coord, old)?;
            }
        }
        Ok(())
    }

    /// The history and spread patterns of the cubes `reshapes` change, moved to their cells in
    /// the new shape (moved after the others, as api.py _reshape_history); those with nowhere to
    /// go are dropped.
    fn reshape_history(&mut self, reshapes: &[crate::structure::Reshape]) {
        for r in reshapes {
            let mut moved = Vec::new();
            for (k, list) in self.history.iter().filter(|(k, _)| k.0 == r.cube) {
                if let Some(to) = r.forward(&k.1) {
                    moved.push(((k.0, to), list.clone()));
                }
            }
            self.history.retain(|k, _| k.0 != r.cube);
            for (k, list) in moved {
                self.history.insert(k, list);
            }
            let patterns = std::sync::Arc::make_mut(&mut self.patterns);
            let keys: Vec<CellKey> = patterns.keys().filter(|k| k.0 == r.cube).cloned().collect();
            for k in keys {
                let mut p = patterns.remove(&k).unwrap();
                let Some(to) = r.forward(&k.1) else { continue };
                let shares: Option<Vec<_>> = p.shares.iter().map(|(c, d)| r.forward(c).map(|c| (c, d.clone()))).collect();
                let Some(shares) = shares else { continue };
                p.shares = shares;
                patterns.insert((k.0, to), p);
            }
        }
    }

    // ----- 11. discard_sandbox -----------------------------------------------------------------
    pub fn discard_sandbox(&mut self, sandbox: &Value) -> Res<Value> {
        let sid = as_str(sandbox);
        let si = self.sandbox_index(&sid)?;
        let sb = self.sandboxes.remove(si);
        self.drop_overlay(sb.overlay);
        self.drop_unused_sides();
        let dropped = sb.work().writes.len();
        drop(sb);
        crate::memory::release_freed();
        Ok(json!({"context": self.context(None, None)?, "discarded": sid, "writes_dropped": dropped}))
    }

}

/// A cell's names as `meta` numbers them.
pub(crate) fn names_in(meta: &crate::meta::Meta, cube: usize, coord: &[u32]) -> Value {
    let mut m = Map::new();
    for (p, &e) in coord.iter().enumerate() {
        let dim = &meta.dimensions[meta.cubes[cube].dims[p]];
        m.insert(dim.name.clone(), Value::String(dim.elements[e as usize].name.clone()));
    }
    Value::Object(m)
}

/// Every combination of the per-dimension element lists, in itertools.product order.
fn product(lists: &[Vec<u32>], p: usize, k: &mut Vec<u32>, f: &mut dyn FnMut(&[u32])) {
    if p == lists.len() {
        f(k);
        return;
    }
    for &x in &lists[p] {
        k[p] = x;
        product(lists, p + 1, k, f);
    }
}

/// Map the leaves under source onto the leaves under target, which must have the same outline.
fn parallel_leaves(dim: &DimMeta, source: u32, target: u32) -> Res<HashMap<u32, u32>> {
    parallel_leaves_for(dim, source, target, "shape_from")
}

fn parallel_leaves_for(dim: &DimMeta, source: u32, target: u32, what: &str) -> Res<HashMap<u32, u32>> {
    let (a, b) = (&dim.elements[source as usize], &dim.elements[target as usize]);
    if a.children.is_empty() && b.children.is_empty() {
        return Ok(HashMap::from([(source, target)]));
    }
    if a.children.is_empty() != b.children.is_empty()
        || a.children.len() != b.children.len()
        || a.children.iter().map(|c| c.1).ne(b.children.iter().map(|c| c.1))
    {
        return Err(api_err(
            format!("{what} cannot map '{}' onto '{}' in '{}': their outlines differ.", a.name, b.name, dim.name),
            vec![],
            "Swap elements with the same shape (a leaf for a leaf, or a year for a year), or split the write so each part matches.",
        ));
    }
    let mut result = HashMap::new();
    for (x, y) in a.children.iter().zip(&b.children) {
        result.extend(parallel_leaves_for(dim, x.0, y.0, what)?);
    }
    Ok(result)
}

/// Round an allocation to the cell type so it weighs exactly to the total, keeping its shape:
/// each cell is rounded down (in units of the quantum, after its weight), and the units left
/// over go one each to the cells with the largest fractional parts, ties by key. The arithmetic
/// follows the reference step for step, so results carry the same decimal exponents.
fn largest_remainder(new: &[(Coord, Dec)], total: &Dec, scale: u32, factor: &dyn Fn(&[u32]) -> i64) -> Vec<(Coord, Dec)> {
    let quantum = Dec::scaled(1, scale);
    let units: Vec<Dec> = new.iter().map(|(k, v)| Dec::from_int(factor(k)).mul(v).div(&quantum)).collect();
    let mut floors: Vec<Dec> = units.iter().map(|u| u.floor_dec()).collect();
    let target = total.quantize(scale);
    let mut sum = BigInt::zero();
    for f in &floors {
        sum += f.floor();
    }
    let left = target - sum;
    let fracs: Vec<Dec> = units.iter().zip(&floors).map(|(u, f)| u.sub(f)).collect();
    let mut order: Vec<usize> = (0..new.len()).collect();
    order.sort_by(|&i, &j| fracs[j].cmp_value(&fracs[i]).then_with(|| new[i].0.cmp(&new[j].0)));
    let take = if left.is_negative() { 0 } else { left.to_usize().unwrap_or(usize::MAX).min(order.len()) };
    for &i in order.iter().take(take) {
        floors[i] = floors[i].add(&Dec::from_int(1));
    }
    let mut out: Vec<(Coord, Dec)> =
        new.iter().zip(floors).map(|((k, _), f)| (k.clone(), Dec::from_int(factor(k)).mul(&f).mul(&quantum))).collect();
    let mut weighed = Dec::zero();
    for (k, v) in &out {
        weighed = weighed.add(&Dec::from_int(factor(k)).mul(v));
    }
    let residual = total.sub(&weighed);
    if !residual.is_zero() && !out.is_empty() {
        // Only from precision limits far beyond any cell type.
        let i = (0..out.len())
            .max_by(|&i, &j| out[i].1.abs().cmp_value(&out[j].1.abs()).then_with(|| out[i].0.cmp(&out[j].0)))
            .unwrap();
        let f = factor(&out[i].0);
        out[i].1 = out[i].1.add(&residual.mul_int(f));
    }
    out
}


/// Dec 8: a set-aside's records (api::Aside), written as they come, to a file or to memory. A
/// record: its length (u32), then the coordinate (u32 each), the version (u64, history only) and
/// the value (loadhist's encoding of an old value).
pub(crate) struct AsideRecords {
    out: Option<(std::io::BufWriter<std::fs::File>, std::path::PathBuf)>,
    mem: Vec<u8>,
    buf: Vec<u8>,
    pub n: u64,
}

impl AsideRecords {
    pub(crate) fn create(path: Option<std::path::PathBuf>) -> Res<AsideRecords> {
        let out = match path {
            Some(p) => Some((std::io::BufWriter::with_capacity(1 << 20, std::fs::File::create(&p).map_err(|e| internal(format!("{}: {e}", p.display())))?), p)),
            None => None,
        };
        Ok(AsideRecords { out, mem: Vec::new(), buf: Vec::new(), n: 0 })
    }

    pub(crate) fn put(&mut self, coord: &[u32], version: Option<u64>, v: Option<V>) -> Res<()> {
        use std::io::Write as _;
        self.buf.clear();
        for c in coord {
            self.buf.extend_from_slice(&c.to_le_bytes());
        }
        if let Some(x) = version {
            self.buf.extend_from_slice(&x.to_le_bytes());
        }
        crate::loadhist::put_value(&mut self.buf, v);
        let len = (self.buf.len() as u32).to_le_bytes();
        match &mut self.out {
            Some((w, p)) => w.write_all(&len).and_then(|_| w.write_all(&self.buf)).map_err(|e| internal(format!("{}: {e}", p.display())))?,
            None => {
                self.mem.extend_from_slice(&len);
                self.mem.extend_from_slice(&self.buf);
            }
        }
        self.n += 1;
        Ok(())
    }

    pub(crate) fn finish(self) -> Res<AsideData> {
        match self.out {
            Some((w, p)) => {
                let f = w.into_inner().map_err(|e| internal(format!("{}: {e}", p.display())))?;
                f.sync_all().map_err(|e| internal(format!("{}: {e}", p.display())))?;
                Ok(AsideData::File(p))
            }
            None => Ok(AsideData::Mem(std::sync::Arc::new(self.mem))),
        }
    }
}

/// Every record of a set-aside's data, read a block at a time: coordinate (`nd` long), version
/// (with `versioned`) and value.
pub(crate) fn each_aside_record(data: &AsideData, nd: usize, versioned: bool, mut f: impl FnMut(&[u32], Option<u64>, Option<V>) -> Res<()>) -> Res<()> {
    use std::io::Read as _;
    let mut reader: Box<dyn std::io::Read + '_> = match data {
        AsideData::Mem(b) => Box::new(&b[..]),
        AsideData::File(p) => Box::new(std::io::BufReader::with_capacity(1 << 20, std::fs::File::open(p).map_err(|e| internal(format!("{}: {e}", p.display())))?)),
    };
    let (mut len, mut rec, mut coord) = ([0u8; 4], Vec::new(), vec![0u32; nd]);
    loop {
        match reader.read_exact(&mut len) {
            Ok(()) => {}
            Err(e) if e.kind() == std::io::ErrorKind::UnexpectedEof => return Ok(()),
            Err(e) => return Err(internal(e.to_string())),
        }
        rec.resize(u32::from_le_bytes(len) as usize, 0);
        reader.read_exact(&mut rec).map_err(|e| internal(format!("a set-aside record is cut short: {e}")))?;
        if rec.len() < nd * 4 + if versioned { 8 } else { 0 } {
            return Err(internal("a set-aside record is shorter than its coordinate"));
        }
        for (q, c) in coord.iter_mut().enumerate() {
            *c = u32::from_le_bytes(rec[q * 4..q * 4 + 4].try_into().unwrap());
        }
        let mut rest = &rec[nd * 4..];
        let version = if versioned {
            let v = u64::from_le_bytes(rest[..8].try_into().unwrap());
            rest = &rest[8..];
            Some(v)
        } else {
            None
        };
        let v = crate::loadhist::take_value(&mut rest).map_err(internal)?;
        f(&coord, version, v)?;
    }
}

/// Dec 7: a commit's set-aside (api::Aside) described in aside/<version>.json beside the model,
/// its records in the files it names (written and synced first).
pub(crate) fn write_aside(folder: &std::path::Path, version: u64, asides: &[Aside]) -> Result<(), String> {
    let name = |d: &AsideData| match d {
        AsideData::File(p) => json!(p.file_name().map(|n| n.to_string_lossy().to_string())),
        AsideData::Mem(_) => Value::Null,
    };
    // each file's checksum (integrity.rs), checked when the model opens
    let crc = |d: &AsideData| -> Result<Value, String> {
        match d {
            AsideData::File(p) => Ok(json!(format!("{:08x}", crate::integrity::crc_file(p)?))),
            AsideData::Mem(_) => Ok(Value::Null),
        }
    };
    let asides = asides.iter().map(|a| Ok(json!({
        "cube": a.cube, "dimensions": a.dims, "tables": a.tables, "cells": a.cells,
        "at_drop": name(&a.at_drop), "before": name(&a.before),
        "at_drop_crc32": crc(&a.at_drop)?, "before_crc32": crc(&a.before)?}))).collect::<Result<Vec<_>, String>>()?;
    let doc = json!({"version": version, "asides": asides});
    crate::integrity::write_json(&folder.join(format!("{version}.json")), serde_json::to_vec(&doc).map_err(|e| e.to_string())?)
}

/// Every commit's set-aside written beside the model (write_aside), by version.
pub(crate) fn read_aside(dir: &std::path::Path) -> Result<std::collections::BTreeMap<u64, Vec<Aside>>, String> {
    let mut out = std::collections::BTreeMap::new();
    let folder = dir.join("aside");
    let Ok(entries) = std::fs::read_dir(&folder) else { return Ok(out) };
    for entry in entries.flatten() {
        let path = entry.path();
        if path.extension().and_then(|x| x.to_str()) != Some("json") {
            continue;
        }
        let bad = |what: &str| format!("{}: {what}", path.display());
        let doc = crate::integrity::read_json(&path)?;
        let version = doc["version"].as_u64().ok_or_else(|| bad("no version"))?;
        let strings = |v: &Value| -> Vec<String> { v.as_array().into_iter().flatten().map(|x| x.as_str().unwrap_or_default().to_string()).collect() };
        let mut asides = Vec::new();
        for a in doc["asides"].as_array().into_iter().flatten() {
            let file = |k: &str| -> Result<AsideData, String> {
                let p = folder.join(a[k].as_str().ok_or_else(|| bad(&format!("no {k} file")))?);
                crate::integrity::check_aside(&p, &a[format!("{k}_crc32")])?;
                Ok(AsideData::File(p))
            };
            asides.push(Aside { cube: a["cube"].as_str().unwrap_or_default().to_string(), dims: strings(&a["dimensions"]),
                                tables: a["tables"].as_array().into_iter().flatten().map(strings).collect(),
                                at_drop: file("at_drop")?, before: file("before")?, cells: a["cells"].as_u64().unwrap_or(0) });
        }
        out.insert(version, asides);
    }
    Ok(out)
}
