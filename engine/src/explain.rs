// SPDX-License-Identifier: AGPL-3.0-only
//! explain_cell and drill_through, as the Python reference answers them (`niisa_ref/api.py`,
//! `Evaluator.explain`): where a cell's value comes from, its commit history, the last spread
//! that wrote it, and the input cells under it.

use crate::api::*;
use crate::key::Key;
use crate::num::Q;
use crate::write::internal;
use serde_json::{json, Map, Value};
use std::cmp::Ordering;
use std::collections::HashMap;

/// explain_cell's trace follows at most this many cells (api.py TRACE_STEPS).
const TRACE_STEPS: usize = 50;

/// Leaves under a cell: per position, which elements count and each leaf's weight.
struct Under {
    keep: Vec<Vec<bool>>,
    weight: Vec<HashMap<u32, Q>>,
}

impl<K: Key> Api<K> {
    fn under(&self, c: usize, coord: &[u32]) -> Under {
        let mut keep = Vec::with_capacity(coord.len());
        let mut weight = Vec::with_capacity(coord.len());
        for (p, &e) in coord.iter().enumerate() {
            let d = self.dim(c, p);
            let leaves = d.leaves_under(e);
            let mut k = vec![false; d.elements.len()];
            for (x, _) in leaves.iter() {
                k[*x as usize] = true;
            }
            keep.push(k);
            weight.push(leaves.iter().copied().collect());
        }
        Under { keep, weight }
    }

    /// Non-empty stored leaf cells under `coord` (inputs only, or inputs and rule results),
    /// largest absolute value first, ties in coordinate order: (coord, value, weight).
    fn leaves_by_size(&self, overlay: Option<u32>, c: usize, coord: &[u32], inputs_only: bool) -> Res<Vec<(Coord, Q, Q)>> {
        let u = self.under(c, coord);
        let model = self.model();
        let cells = self.eng(overlay).cells_where(overlay, c, &u.keep).map_err(internal)?;
        let cells = if inputs_only { self.shown_inputs(overlay, c, cells) } else { cells };
        let mut rows: Vec<(Coord, Q, Q)> = cells
            .into_iter()
            .map(|(k, raw): (Coord, i64)| {
                let q = Q::scaled(raw as i128, model.store_scale(c, &k));
                let w = k.iter().enumerate().fold(Q::new(1, 1), |acc, (p, e)| acc.try_mul(u.weight[p][e]).expect("weight overflow"));
                (k, q, w)
            })
            .collect();
        if inputs_only {
            // Text inputs too, sized 0 (api.py _size).
            for (k, _) in self.text.cells(overlay, c) {
                if k.iter().enumerate().all(|(p, &e)| u.keep[p][e as usize]) {
                    let w = k.iter().enumerate().fold(Q::new(1, 1), |acc, (p, e)| acc.try_mul(u.weight[p][e]).expect("weight overflow"));
                    rows.push((k, Q::ZERO, w));
                }
            }
        }
        let abs = |q: Q| if q.cmp_q(Q::ZERO) == Ordering::Less { q.neg() } else { q };
        rows.sort_by(|a, b| abs(b.1).cmp_q(abs(a.1)).then_with(|| a.0.cmp(&b.0)));
        Ok(rows)
    }

    // ----- 12. explain_cell ------------------------------------------------------------------
    /// api.py _hidden_cell: whether a cell an answer names (a cube's name and its names, maybe
    /// only some dimensions) holds an element the caller cannot see, or is a cell it may not read.
    pub(crate) fn hidden_cell(&self, cube: &Value, names: &Value) -> bool {
        let (Some(cube), Some(names)) = (cube.as_str(), names.as_object()) else { return false };
        let Some(ci) = self.meta.cubes.iter().position(|x| x.name == cube) else { return false };
        let n = self.meta.cubes[ci].dims.len();
        let mut coord: Option<Vec<u32>> = Some(Vec::new());
        for p in 0..n {
            let d = self.dim(ci, p);
            let Some(e) = names.get(&d.name).and_then(Value::as_str).and_then(|x| d.find(x)) else {
                coord = None;
                continue;
            };
            if !crate::rights::sees(d, e) {
                return true;
            }
            if let Some(k) = coord.as_mut() {
                k.push(e);
            }
        }
        coord.is_some_and(|k| self.cube_rights_of(ci).is_some_and(|r| r.level(&k) == 0))
    }

    /// api.py _names_hidden: any {"cube", "cell"} object inside `v` naming a hidden cell.
    pub(crate) fn names_hidden(&self, v: &Value) -> bool {
        match v {
            Value::Object(m) => (m.get("cell").is_some_and(Value::is_object) && self.hidden_cell(m.get("cube").unwrap_or(&Value::Null), &m["cell"]))
                || m.values().any(|x| self.names_hidden(x)),
            Value::Array(a) => a.iter().any(|x| self.names_hidden(x)),
            _ => false,
        }
    }

    pub fn explain_cell(&self, args: &Map<String, Value>) -> Res<Value> {
        let c = self.cube(args.get("cube").unwrap_or(&Value::Null))?;
        let coord = self.coord(c, args.get("cell").unwrap_or(&Value::Null))?;
        // Security step 3: what the caller may not read is counted, never named or valued.
        let rights = self.cube_rights_of(c);
        if rights.as_ref().is_some_and(|r| r.level(&coord) == 0) {
            return Err(api_err(format!("You may not read cell {}.", self.label(c, &coord)), vec![], "Your roles do not give read on it. Ask a model admin to change the grants."));
        }
        let sandbox = args.get("sandbox").filter(|s| truthy(Some(s))).map(as_str);
        let overlay = self.overlay_of(args.get("sandbox"))?;
        let model = self.model();

        let mut result = Map::new();
        result.insert("context".into(), self.context(Some(c), sandbox.as_deref())?);
        result.insert("cell".into(), self.names(c, &coord));
        result.insert("value".into(), out(self.value(overlay, c, &coord)));
        result.insert("type".into(), json!(self.type_name(c, &coord)));
        let is_leaf = model.is_leaf_coord(c, &coord);
        let stets = |ri: usize| {
            let eng = self.eng(overlay);
            eng.stets(eng.overlay_of(overlay).as_deref(), c, ri, &coord, is_leaf)
        };
        let winning = model.winning(c, &coord, is_leaf);
        if let Some(ri) = winning.filter(|&ri| stets(ri)) {
            // stet (4b.2c): an input cell, or a total that consolidates.
            let name = &model.cubes[c].rules[ri].name;
            result.insert("stet_rule".into(), json!(name));
            result.insert("note".into(), json!(format!("Rule '{name}' stets here, so the cell is an input.")));
        }
        if let Some(ri) = winning.filter(|&ri| !stets(ri)) {
            let rule = &model.cubes[c].rules[ri];
            let (inputs, formula) = self.rule_formula(overlay, c, &coord, ri, &result["value"]);
            result.insert("source".into(), json!("rule"));
            result.insert("rule".into(), json!(rule.name));
            result.insert("rule_text".into(), json!(self.meta.cubes[c].rules[ri]));
            if let Some(Some(d)) = self.meta.cubes[c].rule_descriptions.get(ri) {
                result.insert("rule_description".into(), json!(d));
            }
            result.insert("formula".into(), json!(formula));
            result.insert("inputs".into(), Value::Array(inputs));
            let eng = self.eng(overlay);
            if eng.allocate_refs(c, ri).is_some() && is_leaf && !model.cell_type(c, &coord).float {
                // allocate (docs/allocations.md): the part rounded on its own, beside its group's rounding.
                let ov_guard = eng.overlay_of(overlay);
                let ov = ov_guard.as_deref();
                let own = eng.allocate_share(ov, c, ri, &coord).filter(|q| !q.is_zero()).and_then(|q| self.q_value(c, &coord, Some(q)))
                    .filter(|v| !matches!(v, V::Fixed(0, _)));
                result.insert("allocation".into(), json!({"own_rounding": out(own), "note": "allocate rounds the parts of one pool together by largest remainder, so they sum to the pool: a part can be one unit above or below its own rounding."}));
            }
        } else if is_leaf {
            let input = self.value(overlay, c, &coord).is_some();
            let input = if winning.is_some() { self.value(overlay, model.cubes[c].held.expect("a companion"), &coord).is_some() } else { input };
            result.insert("source".into(), json!(if input { "input" } else { "empty" }));
        } else if model.cell_type(c, &coord).text {
            result.insert("source".into(), json!("empty"));
            result.insert("note".into(), json!("Text cells do not consolidate; read the leaf cells to see their text."));
        } else if model.cell_type(c, &coord).float {
            result.insert("source".into(), json!("empty"));
            result.insert("note".into(), json!("Float cells do not consolidate; define totals with an all_levels rule."));
        } else {
            let all = self.leaves_by_size(overlay, c, &coord, false)?;
            let total = all.len();
            let rows: Vec<_> = match &rights {
            Some(r) => all.into_iter().filter(|(k, _, _)| r.level(k) != 0).collect(),
            None => all, // no grants: the rows as they are, nothing copied
        };
            let unread = total - rows.len();
            let top: Vec<Value> = rows
                .iter()
                .take(5)
                .map(|(k, _, w)| json!({"cell": self.names(c, k), "value": out(self.value(overlay, c, k)), "weight": crate::meta::weight_json(*w)}))
                .collect();
            result.insert("source".into(), json!("consolidation"));
            result.insert("contributing_leaf_cells".into(), json!(total));
            result.insert("top_contributors".into(), Value::Array(top));
            if unread > 0 {
                result.insert("contributors_you_cannot_read".into(), json!(unread));
            }
            result = crate::api::with_fixed(result, "top_contributors");
        }

        if truthy(args.get("trace")) {
            let (steps, end) = self.trace(overlay, c, &coord, result["source"].clone());
            result.insert("trace".into(), Value::Array(steps));
            result.insert("trace_end".into(), end);
        }
        if crate::rights::active() {
            // api.py _redact_explain.
            if result.get("source") == Some(&json!("rule")) {
                let ri = model.cubes[c].rules.iter().position(|r| Some(r.name.as_str()) == result["rule"].as_str()).unwrap();
                let named = self.rule_hidden(c, ri);
                let inputs = result["inputs"].as_array().cloned().unwrap_or_default();
                let shown: Vec<Value> = inputs.iter().filter(|i| !self.hidden_cell(&i["cube"], &i["cell"])).cloned().collect();
                let unread = inputs.len() - shown.len();
                if unread > 0 || named {
                    for key in ["rule_text", "rule_description", "formula"] {
                        result.shift_remove(key);
                    }
                    result.insert("inputs".into(), Value::Array(shown));
                    if unread > 0 {
                        result.insert("inputs_you_cannot_read".into(), json!(unread));
                    }
                    result.insert("rule_note".into(), json!("Calculated by a rule that reads cells, or names elements, attributes or cubes, you cannot read; its text is not shown."));
                }
            }
            if result.contains_key("trace") && (self.names_hidden(&result["trace"]) || self.names_hidden(result.get("trace_end").unwrap_or(&Value::Null))) {
                result.shift_remove("trace");
                result.shift_remove("trace_end");
                result.insert("trace_note".into(), json!("The trace passes through cells you cannot read, so it is not shown."));
            }
        }

        let key: CellKey = (c, coord.clone());
        let mut history: Vec<Value> = self
            .cell_history(&key)?
            .iter()
            .map(|e| {
                // Milestone 10: the principal the commit acted for (its record, activity.rs)
                let by = self.commit_about.get(&e.version).map_or(Value::Null, |a| a["by"]["principal"].clone());
                json!({"version": e.version, "sandbox": e.sandbox, "op_id": e.op_id, "old": out(e.old),
                       "new": e.new.as_ref().map_or(Value::Null, crate::api::In::to_json), "by": by})
            })
            .collect();
        if let Some(s) = &sandbox {
            if let Some(w) = self.sandbox(s)?.work().writes.get(&key).cloned() {
                history.push(json!({"sandbox": s, "op_id": w.op_id,
                                    "new": w.value.as_ref().map_or(Value::Null, crate::api::In::to_json),
                                    "committed": false}));
            }
        }
        // Step 4d: a cell the caller may read but not write says why, as a refused write would.
        if let Some(r) = rights.as_ref().filter(|r| r.level(&coord) == 1) {
            result.insert("access".into(), json!("read"));
            result.insert("read_only_because".into(), json!(self.read_only_reason(&coord, r)));
        }
        result.insert("history".into(), Value::Array(history));

        let patterns = match &sandbox {
            Some(s) => self.sandbox(s)?.work().patterns.clone(),
            None => self.patterns.clone(),
        };
        if let Some(p) = patterns.get(&key) {
            let mut last = Map::new();
            last.insert("method".into(), p.method.clone());
            last.insert("op_id".into(), p.op_id.clone());
            last.insert("leaf_cells".into(), json!(p.shares.len()));
            if let Some(sf) = &p.shape_from {
                last.insert("shape_from".into(), sf.clone());
            }
            match p.version {
                Some(v) => last.insert("version".into(), json!(v)),
                None => last.insert("committed".into(), json!(false)),
            };
            last.insert("note".into(), json!("write_cells with spread='last_pattern' repeats this pattern."));
            result.insert("last_spread".into(), Value::Object(last));
        }
        Ok(Value::Object(result))
    }

    /// A rule cell's inputs ({cube, cell, value}, in reference order) and its formula.
    fn rule_formula(&self, overlay: Option<u32>, c: usize, coord: &[u32], ri: usize, value: &Value) -> (Vec<Value>, String) {
        let model = self.model();
        let rule = &model.cubes[c].rules[ri];
        let eng = self.eng(overlay);
        // The cells each reference reads, with the sandbox's overlay locked only for this: reading
        // their values (Api::value) locks it again, and the lock is not reentrant.
        let cells: Vec<Option<Vec<u32>>> = {
            let g = eng.overlay_of(overlay);
            (0..rule.refs.len()).map(|fi| eng.ref_cell(g.as_deref(), c, ri, fi, coord)).collect()
        };
        let mut inputs: Vec<Value> = rule
            .refs
            .iter()
            .enumerate()
            .map(|(fi, r)| {
                // input([X]) (4b.2c): shown under the cube as written
                let cube = if r.held != 0 { self.meta.cubes[r.cube].of.clone().unwrap_or_default() } else { self.meta.cubes[r.cube].name.clone() };
                let (cell_names, value) = match cells[fi].clone() {
                    Some(cell) => (self.names(r.cube, &cell), out(self.value(overlay, r.cube, &cell))),
                    None => (self.lookup_names(overlay, c, ri, fi, coord), Value::Null), // a lookup naming no element (4b.3a)
                };
                let mut m = json!({"cube": cube, "cell": cell_names, "value": value});
                if r.held != 0 {
                    m["input"] = json!(true);
                }
                m
            })
            .collect();
        let label: Vec<String> = rule.target.iter().enumerate().filter(|(_, t)| t.is_some())
            .map(|(p, _)| self.meta.dimensions[self.meta.cubes[c].dims[p]].display_name(coord[p]).to_string()).collect();
        let values: Vec<Value> = inputs.iter().map(|i| i["value"].clone()).collect();
        if let Some(fi) = rule.stet_ref {
            inputs.remove(fi); // the rule's own held input is not one of its inputs
        }
        let formula = format!("{} = {} = {}", label.join(", "), self.render(c, &rule.expr, &rule.refs, &values).0, shown(value));
        (inputs, formula)
    }

    /// explain_cell's trace (evaluator.py `Evaluator.trace`): from a rule cell, follow the first
    /// cell its rule reads that a rule calculates, back until a division by empty, an empty
    /// lookup in another cube, or a rule reading no calculated cell.
    fn trace(&self, overlay: Option<u32>, mut c: usize, coord: &[u32], source: Value) -> (Vec<Value>, Value) {
        let model = self.model();
        let mut coord = coord.to_vec();
        let mut steps = Vec::new();
        loop {
            let mut end = Map::new();
            end.insert("cube".into(), json!(self.meta.cubes[c].name));
            end.insert("cell".into(), self.names(c, &coord));
            let is_leaf = model.is_leaf_coord(c, &coord);
            let eng = self.eng(overlay);
            let winning = {
                let g = eng.overlay_of(overlay); // released before anything below locks it again
                model.winning(c, &coord, is_leaf).filter(|&ri| !eng.stets(g.as_deref(), c, ri, &coord, is_leaf))
            };
            let Some(ri) = winning else {
                // the traced cell itself, or a followed cell whose rule stets there (4b.2c)
                let reason = if steps.is_empty() { source } else if !is_leaf { json!("consolidation") }
                             else if self.value(overlay, c, &coord).is_some() { json!("input") } else { json!("empty") };
                end.insert("reason".into(), reason);
                return (steps, Value::Object(end));
            };
            if let Some((reason, cell)) = self.eng(overlay).rule_break(overlay, c, ri, &coord) {
                end.insert("reason".into(), json!(reason));
                if let Some((rc, k)) = cell {
                    end.insert("reads".into(), json!({"cube": self.meta.cubes[rc].name, "cell": self.read_names(overlay, c, ri, &coord, rc, &k)}));
                }
                return (steps, Value::Object(end));
            }
            // Follow the first calculated cell it reads that is empty, else the first calculated cell.
            let mut following: Option<(usize, Vec<u32>, bool)> = None;
            let mut empty = Vec::new();
            let mut seen: Vec<(usize, Vec<u32>)> = Vec::new();
            for (fi, r) in model.cubes[c].rules[ri].refs.iter().enumerate() {
                if self.meta.cubes[r.cube].kind == "input" {
                    continue; // the inputs held under rule cells (4b.2c) are not followed
                }
                let Some(cell) = eng.ref_cell(eng.overlay_of(overlay).as_deref(), c, ri, fi, &coord) else {
                    // a lookup names no element (4b.3a): an empty read, nothing to follow
                    empty.push(json!({"cube": self.meta.cubes[r.cube].name, "cell": self.lookup_names(overlay, c, ri, fi, &coord)}));
                    continue;
                };
                let blank = self.value(overlay, r.cube, &cell).is_none();
                let leaf = model.is_leaf_coord(r.cube, &cell);
                // a cell where its rule stets is an input (4b.2c), not followed
                let calculated = {
                    let g = eng.overlay_of(overlay);
                    model.winning(r.cube, &cell, leaf).is_some_and(|ri| !eng.stets(g.as_deref(), r.cube, ri, &cell, leaf))
                };
                if calculated && following.as_ref().map_or(true, |f| blank && !f.2) {
                    following = Some((r.cube, cell.clone(), blank));
                }
                if !seen.iter().any(|(sc, sk)| *sc == r.cube && *sk == cell) && blank {
                    empty.push(json!({"cube": self.meta.cubes[r.cube].name, "cell": self.names(r.cube, &cell)}));
                }
                seen.push((r.cube, cell));
            }
            let Some((fc, fk, _)) = following else {
                end.insert("reason".into(), json!("reads no calculated cell"));
                if !empty.is_empty() {
                    end.insert("empty_reads".into(), Value::Array(empty));
                }
                return (steps, Value::Object(end));
            };
            if steps.len() == TRACE_STEPS {
                end.insert("reason".into(), json!("step limit"));
                end.insert("note".into(), json!(format!("Stopped after {TRACE_STEPS} steps: call explain_cell with trace on this cell to go on.")));
                return (steps, Value::Object(end));
            }
            c = fc;
            coord = fk;
            let value = out(self.value(overlay, c, &coord));
            let ri = model.winning(c, &coord, model.is_leaf_coord(c, &coord)).unwrap();
            let (_, formula) = self.rule_formula(overlay, c, &coord, ri, &value);
            steps.push(json!({"cube": self.meta.cubes[c].name, "cell": self.names(c, &coord), "value": value,
                              "rule": model.cubes[c].rules[ri].name, "formula": formula}));
        }
    }

    // ----- 13. drill_through -----------------------------------------------------------------
    pub fn drill_through(&self, args: &Map<String, Value>) -> Res<Value> {
        let c = self.cube(args.get("cube").unwrap_or(&Value::Null))?;
        let coord = self.coord(c, args.get("cell").unwrap_or(&Value::Null))?;
        let sandbox = args.get("sandbox").filter(|s| truthy(Some(s))).map(as_str);
        let overlay = self.overlay_of(args.get("sandbox"))?;
        let limit = args.get("limit").map_or(Ok(50), |l| as_int(l, "limit"))?.clamp(1, MAX_ROWS) as usize;
        // Security step 3: inputs the caller may not read are counted only.
        let rights = self.cube_rights_of(c);
        if rights.as_ref().is_some_and(|r| r.level(&coord) == 0) {
            return Err(api_err(format!("You may not read cell {}.", self.label(c, &coord)), vec![], "Your roles do not give read on it. Ask a model admin to change the grants."));
        }
        let all = self.leaves_by_size(overlay, c, &coord, true)?;
        let total = all.len();
        let rows: Vec<_> = match &rights {
            Some(r) => all.into_iter().filter(|(k, _, _)| r.level(k) != 0).collect(),
            None => all, // no grants: the rows as they are, nothing copied
        };
        let shown: Vec<Value> = rows
            .iter()
            .take(limit)
            .map(|(k, _, w)| json!({"cell": self.names(c, k), "value": out(self.value(overlay, c, k)), "weight": crate::meta::weight_json(*w)}))
            .collect();
        let mut result = Map::new();
        result.insert("context".into(), self.context(Some(c), sandbox.as_deref())?);
        result.insert("cell".into(), self.names(c, &coord));
        result.insert("input_cells".into(), json!(total));
        if total > rows.len() {
            result.insert("input_cells_you_cannot_read".into(), json!(total - rows.len()));
        }
        result.insert("rows".into(), Value::Array(shown));
        let mut result = crate::api::with_fixed(result, "rows");
        result.insert("note".into(), json!("Stage 1 has no transaction store; these are the input leaf cells under this cell, largest first."));
        if rows.len() > limit {
            result.insert("truncated".into(),
                          json!(format!("{} input cells, showing {limit}. Narrow the cell or raise limit (up to {MAX_ROWS}).", rows.len())));
        }
        Ok(Value::Object(result))
    }
}

/// evaluator.py _shown: fixed values with thousands separators, floats as JSON writes them,
/// empty as 'empty'.
pub(crate) fn shown(v: &Value) -> String {
    match v {
        Value::Null => "empty".into(),
        Value::Number(n) => crate::dec::py_float_repr(n.as_f64().unwrap_or(0.0)),
        Value::String(text) => {
            let (sign, digits) = text.strip_prefix('-').map_or(("", text.as_str()), |d| ("-", d));
            let (whole, frac) = digits.split_once('.').map_or((digits, None), |(w, f)| (w, Some(f)));
            let all_digits = |x: &str| !x.is_empty() && x.chars().all(|c| c.is_ascii_digit());
            if !all_digits(whole) || frac.is_some_and(|f| !all_digits(f)) {
                return text.clone();
            }
            let mut groups: Vec<&str> = Vec::new();
            let mut rest = whole;
            while rest.len() > 3 {
                groups.insert(0, &rest[rest.len() - 3..]);
                rest = &rest[..rest.len() - 3];
            }
            groups.insert(0, rest);
            format!("{sign}{}{}", groups.join(","), frac.map_or(String::new(), |f| format!(".{f}")))
        }
        other => other.to_string(),
    }
}

/// evaluator.py _PRECEDENCE: loosest first; not is 3, unary minus 7, a number, reference or call 9.
fn precedence(op: &str) -> u8 {
    match op {
        "or" => 1,
        "and" => 2,
        "=" | "<>" | "<" | "<=" | ">" | ">=" => 4,
        "+" | "-" => 5,
        "*" | "/" => 6,
        _ => 8, // ^
    }
}
const NOT: u8 = 3;
const NEG: u8 = 7;
const ATOM: u8 = 9;

impl<K: Key> Api<K> {
    /// A reference's items as explain writes them, by position: the elements it names (in a
    /// dimension of more than one element), and each lookup as Dim:lookup (evaluator.py label).
    fn ref_label_items(&self, c: usize, r: &crate::model::RefDef, refs: &[crate::model::RefDef]) -> Vec<String> {
        use crate::model::Expr;
        let cube = &self.meta.cubes[r.cube];
        let mut items: Vec<(usize, String)> = r.overrides.iter()
            .filter_map(|&(p, el)| {
                let dim = &self.meta.dimensions[cube.dims[p]];
                (dim.elements.len() > 1).then(|| (p, dim.display_name(el).to_string()))
            })
            .collect();
        for (p, node) in &r.lookups {
            let inner = match node {
                Expr::Parent(q, _, how) => self.parent_label(c, *q, how),
                Expr::Ref(i) => self.ref_label(c, &refs[*i], refs),
                _ => unreachable!(),
            };
            items.push((*p, format!("{}:{inner}", self.meta.dimensions[cube.dims[*p]].name)));
        }
        items.sort_by_key(|x| x.0);
        items.into_iter().map(|x| x.1).collect()
    }

    /// parent(Dim), prev(Dim), next(Dim, n) as written (rules.py Parent.label).
    fn parent_label(&self, c: usize, p: usize, how: &Option<(String, u32)>) -> String {
        let dim = &self.meta.dimensions[self.meta.cubes[c].dims[p]].name;
        match how {
            None => format!("parent({dim})"),
            Some((f, 1)) => format!("{f}({dim})"),
            Some((f, n)) => format!("{f}({dim}, {n})"),
        }
    }

    /// A reference without its value (evaluator.py label).
    fn ref_label(&self, c: usize, r: &crate::model::RefDef, refs: &[crate::model::RefDef]) -> String {
        let cube = &self.meta.cubes[r.cube];
        if r.attr {
            let adim = &self.meta.dimensions[cube.dims[1]];
            let a = r.overrides.iter().find(|o| o.0 == 1).map_or(0, |o| o.1);
            return format!("attr({}, \"{}\")", cube.of.as_deref().unwrap_or(""), adim.elements[a as usize].name);
        }
        let names = self.ref_label_items(c, r, refs);
        if r.held != 0 {
            let prefix = if r.held == 1 { String::new() } else { format!("{}: ", cube.of.as_deref().unwrap_or("")) };
            return format!("input([{prefix}{}])", names.join(", "));
        }
        let prefix = if r.same_cube { String::new() } else if names.is_empty() { cube.name.clone() } else { format!("{}: ", cube.name) }; // Cube![] reads as [Cube]
        format!("[{prefix}{}]", names.join(", "))
    }

    /// The cell a reference reads where a lookup names no element (evaluator.py _cell_names):
    /// its names, the lookup's position saying what it read.
    pub(crate) fn lookup_names(&self, overlay: Option<u32>, c: usize, ri: usize, fi: usize, coord: &[u32]) -> Value {
        let eng = self.eng(overlay);
        let r = &eng.model.cubes[c].rules[ri].refs[fi];
        let mut cell = r.cell(eng.model.ndims(r.cube), coord);
        let shown = eng.lookup_shown(overlay, c, ri, fi, coord);
        for (p, e) in &shown {
            cell[*p] = *e.as_ref().unwrap_or(&0);
        }
        let mut names = self.names(r.cube, &cell);
        for (p, e) in shown {
            if let Err(why) = e {
                let dim = &self.meta.dimensions[self.meta.cubes[r.cube].dims[p]].name;
                names[dim.as_str()] = json!(format!("({why})"));
            }
        }
        names
    }

    /// The names of a cell rule_break reports: a lookup naming no element is marked NO_ELEMENT
    /// there, and its names say what the lookup read.
    pub(crate) fn read_names(&self, overlay: Option<u32>, c: usize, ri: usize, coord: &[u32], rc: usize, k: &[u32]) -> Value {
        if !k.contains(&crate::model::NO_ELEMENT) {
            return self.names(rc, k);
        }
        let eng = self.eng(overlay);
        let rule = &eng.model.cubes[c].rules[ri];
        match (0..rule.refs.len()).find(|&fi| rule.refs[fi].cube == rc && !rule.refs[fi].lookups.is_empty() && eng.ref_cell(None.or(eng.overlay_of(overlay).as_deref()), c, ri, fi, coord).is_none()) {
            Some(fi) => self.lookup_names(overlay, c, ri, fi, coord),
            None => Value::Null,
        }
    }

    /// evaluator.py _render: the expression with each reference shown as [its elements] and value.
    fn render(&self, c: usize, e: &crate::model::Expr, refs: &[crate::model::RefDef], values: &[Value]) -> (String, u8) {
        use crate::model::Expr;
        match e {
            Expr::Num(_, text) => (text.clone(), ATOM),
            Expr::Elem(p, e) => {
                let dim = &self.meta.dimensions[self.meta.cubes[c].dims[*p]];
                (match e {
                    None => dim.name.clone(),
                    Some(id) => format!("\"{}\"", dim.elements[*id as usize].name),
                }, ATOM)
            }
            Expr::Parent(p, _, how) => (self.parent_label(c, *p, how), ATOM),
            Expr::Lookup(x, _) => self.render(c, x, refs, values),
            Expr::Date(i, explicit) => {
                let (t, _) = self.render(c, &Expr::Ref(*i), refs, values);
                (if *explicit { format!("date({t})") } else { t }, ATOM)
            }
            Expr::Leaves(f, i, pos) => {
                let (t, _) = self.render(c, &Expr::Ref(*i), refs, values);
                let name = match f { crate::model::LeafFn::Avg => "avgleaves", crate::model::LeafFn::Count => "countleaves", crate::model::LeafFn::Last => "lastleaf" };
                (match pos {
                    Some(p) => format!("{name}({t}, {})", self.meta.dimensions[self.meta.cubes[c].dims[*p]].name),
                    None => format!("{name}({t})"),
                }, ATOM)
            }
            Expr::TextIs(i, text, negate) => {
                let (t, _) = self.render(c, &Expr::Ref(*i), refs, values);
                (format!("{t} {} \"{text}\"", if *negate { "<>" } else { "=" }), 4)
            }
            Expr::Ref(i) => {
                let r = &refs[*i];
                let cube = &self.meta.cubes[r.cube];
                if r.attr {
                    let adim = &self.meta.dimensions[cube.dims[1]];
                    let a = r.overrides.iter().find(|o| o.0 == 1).map_or(0, |o| o.1);
                    return (format!("attr({}, \"{}\") {}", cube.of.as_deref().unwrap_or(""), adim.elements[a as usize].name, shown(&values[*i])), ATOM);
                }
                let names: Vec<String> = self.ref_label_items(c, r, refs);
                if r.held != 0 {
                    // input([X]) (4b.2c): the cube as written, not its companion
                    let prefix = if r.held == 1 { String::new() } else { format!("{}: ", cube.of.as_deref().unwrap_or("")) };
                    return (format!("input([{prefix}{}]) {}", names.join(", "), shown(&values[*i])), ATOM);
                }
                let prefix = if r.same_cube { String::new() } else if names.is_empty() { cube.name.clone() } else { format!("{}: ", cube.name) };
                (format!("[{prefix}{}] {}", names.join(", "), shown(&values[*i])), ATOM)
            }
            Expr::Stet => ("stet".into(), ATOM),
            Expr::Neg(x) => {
                let (t, p) = self.render(c, x, refs, values);
                (if p >= NEG { format!("-{t}") } else { format!("-({t})") }, NEG)
            }
            Expr::Call(f, a) if f.spec().operator == Some("not") => {
                let (t, p) = self.render(c, &a[0], refs, values);
                (if p >= NOT { format!("not {t}") } else { format!("not ({t})") }, NOT)
            }
            Expr::Bin(..) | Expr::Call(..) if !matches!(e, Expr::Call(f, _) if f.spec().operator.is_none()) => {
                let op_char;
                let (op, l, r): (&str, &Expr, &Expr) = match e {
                    Expr::Bin(op, l, r) => {
                        op_char = op.to_string();
                        (op_char.as_str(), l.as_ref(), r.as_ref())
                    }
                    Expr::Call(f, a) => (f.spec().operator.unwrap(), &a[0], &a[1]),
                    _ => unreachable!(),
                };
                let mine = precedence(op);
                let ((lt, lp), (rt, rp)) = (self.render(c, l, refs, values), self.render(c, r, refs, values));
                let (lt, rt) = if op == "^" {
                    // right to left
                    (if lp > mine { lt } else { format!("({lt})") }, if rp >= NEG { rt } else { format!("({rt})") })
                } else {
                    (if lp >= mine && !(mine == 4 && lp == 4) { lt } else { format!("({lt})") },
                     if rp > mine || (rp == mine && matches!(op, "+" | "*" | "and" | "or")) { rt } else { format!("({rt})") })
                };
                (format!("{lt} {op} {rt}"), mine)
            }
            Expr::Call(f, a) => {
                let name = f.spec().name;
                (format!("{name}({})", a.iter().map(|x| self.render(c, x, refs, values).0).collect::<Vec<_>>().join(", ")), ATOM)
            }
            Expr::Bin(..) => unreachable!("a binary operator is infix"),
        }
    }
}
