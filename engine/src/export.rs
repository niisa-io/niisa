// SPDX-License-Identifier: AGPL-3.0-only
//! Bulk export of a view: the cells of a slice an agent defines, to CSV.
//!
//!   niisa export DIR VIEW.json OUT.csv
//!
//! VIEW.json:
//!   {"cube": "Monthly Sales",
//!    "dimensions": {"Product": {"leaves": "All Products"}, "Month": {"children": "FY2026"},
//!                   "Customer": {"descendants": "All Customers"}, "Version": "Budget",
//!                   "Measure_Sales": {"elements": ["Qty", "Net Sales", "ASP"]}},
//!    "include": ["inputs", "rules", "totals"]}
//!
//! Per dimension: an element name (that element only), {"leaves": X} (the leaves under X; "*"
//! for every leaf), {"children": X}, {"descendants": X} (X and everything under it, every
//! level) or {"elements": [...]}. A dimension left out stands at its default element, as in
//! read_cells. `include` chooses which cells are written: stored inputs, rule results (at leaves,
//! and at totals when totals are included) and totals (cells with a consolidated element).
//! Empty cells are left out.
//!
//! Every total in the view is summed in one parallel pass over the stored leaves under it
//! (inputs and stored rule results), with exact weights, as read_slice's grid does; cells a rule
//! calculates other than by summing (ratios, rules on totals, float rule cells) are then read
//! through the rule engine. Values are exact, rounded once to each cell's type.

use crate::engine::Engine;
use crate::key::Key;
use crate::meta::{normalise, Meta};
use crate::model::{Model, MAXD};
use crate::num::{pow10, Fixed, Q};
use rayon::prelude::*;
use rustc_hash::FxHashMap;
use serde_json::{json, Value};
use std::io::Write;
use std::path::Path;
use std::time::Instant;

/// Most cells a view may name for rule evaluation (the view is refused above this).
const MAX_RULE_CELLS: usize = 50_000_000;

#[derive(Clone, Copy, PartialEq)]
enum Source {
    Input,
    Rule,
    Total,
}

/// The element a dimension stands at when a view leaves it out (as the API's default).
fn default_element(meta: &Meta, d: usize) -> Option<u32> {
    let dm = &meta.dimensions[d];
    if dm.default.is_some() {
        return dm.default;
    }
    if let Some(h) = dm.hierarchies.first() {
        return Some(h.1);
    }
    let roots = dm.roots();
    if roots.len() == 1 {
        return Some(roots[0]);
    }
    (dm.elements.len() == 1).then_some(0)
}

/// The selected elements of each dimension, in order.
fn selection(model: &Model, meta: &Meta, ci: usize, view: &Value) -> Result<Vec<Vec<u32>>, String> {
    let dims = view.get("dimensions").and_then(|d| d.as_object()).cloned().unwrap_or_default();
    let nd = model.ndims(ci);
    for k in dims.keys() {
        if !(0..nd).any(|p| normalise(&model.dim(ci, p).name) == normalise(k)) {
            return Err(format!("the cube has no dimension '{k}'"));
        }
    }
    (0..nd)
        .map(|p| {
            let d = model.cubes[ci].dims[p];
            let dim = model.dim(ci, p);
            let dm = &meta.dimensions[d];
            let find = |v: &Value| -> Result<u32, String> {
                let name = v.as_str().ok_or(format!("'{}': give element names as strings", dim.name))?;
                dm.find(name).ok_or(format!("'{name}' is not an element of '{}'", dim.name))
            };
            let spec = dims.iter().find(|(k, _)| normalise(k) == normalise(&dim.name)).map(|(_, v)| v);
            let Some(spec) = spec else {
                return default_element(meta, d)
                    .map(|e| vec![e])
                    .ok_or(format!("'{}' has no single top element: give it in the view", dim.name));
            };
            if spec.is_string() {
                return Ok(vec![find(spec)?]);
            }
            let obj = spec.as_object().ok_or(format!("'{}': give an element or an object", dim.name))?;
            let (kind, arg) = obj.iter().next().ok_or(format!("'{}': empty selection", dim.name))?;
            Ok(match kind.as_str() {
                "elements" => arg.as_array().ok_or("elements takes a list")?.iter().map(find).collect::<Result<_, _>>()?,
                "leaves" if arg.as_str() == Some("*") => dim.leaves.clone(),
                "leaves" => {
                    let g = find(arg)?;
                    dim.leaves.iter().copied().filter(|&x| dim.is_under(x, g)).collect()
                }
                // Dec 9: in the order the meta has (a sandbox's reorder is a label there).
                "children" => dm.elements[find(arg)? as usize].children.iter().map(|c| c.0).collect(),
                "descendants" => {
                    // Parent before child, in definition order, each element once.
                    let g = find(arg)?;
                    let mut out = Vec::new();
                    let mut seen = vec![false; dim.n()];
                    let mut stack = vec![g];
                    while let Some(x) = stack.pop() {
                        if std::mem::replace(&mut seen[x as usize], true) {
                            continue;
                        }
                        out.push(x);
                        stack.extend(dm.elements[x as usize].children.iter().rev().map(|c| c.0));
                    }
                    out
                }
                other => return Err(format!("'{}': unknown selection '{other}' (element, leaves, children, descendants, elements)", dim.name)),
            })
        })
        .collect()
}

pub fn export<K: Key>(engine: &Engine<K>, meta: &Meta, view: &Value, out: &Path) -> Result<Value, String> {
    let start = Instant::now();
    let model = &engine.model;
    let cube = view.get("cube").and_then(|c| c.as_str()).ok_or("the view needs a cube")?;
    let ci = model.cube_index(cube).ok_or(format!("no cube '{cube}'"))?;
    let nd = model.ndims(ci);
    let include: Vec<String> = match view.get("include") {
        None => vec!["inputs".into(), "rules".into(), "totals".into()],
        Some(v) => v.as_array().ok_or("include takes a list")?.iter().filter_map(|x| x.as_str().map(String::from)).collect(),
    };
    for i in &include {
        if !["inputs", "rules", "totals"].contains(&i.as_str()) {
            return Err(format!("unknown include '{i}' (inputs, rules, totals)"));
        }
    }
    let (want_inputs, want_rules, want_totals) =
        (include.iter().any(|i| i == "inputs"), include.iter().any(|i| i == "rules"), include.iter().any(|i| i == "totals"));
    let sel = selection(model, meta, ci, view)?;
    let size: u128 = sel.iter().map(|s| s.len() as u128).product();

    // Per dimension: for each element, the selected positions it sits under, with the weight's
    // numerator (over that selected element's denominator).
    let tables: Vec<Vec<std::sync::Arc<crate::model::WTable>>> =
        (0..nd).map(|p| sel[p].iter().map(|&e| model.dim(ci, p).weight_table(e)).collect()).collect();
    let under: Vec<Vec<Vec<(u32, i64)>>> = (0..nd)
        .map(|p| {
            let dim = model.dim(ci, p);
            let mut by = vec![Vec::new(); dim.n()];
            for (i, t) in tables[p].iter().enumerate() {
                for &x in &dim.leaves {
                    let w = t.num[x as usize];
                    if w != 0 {
                        by[x as usize].push((i as u32, w as i64));
                    }
                }
            }
            by
        })
        .collect();
    let keep: Vec<Vec<bool>> = under.iter().map(|u| u.iter().map(|v| !v.is_empty()).collect()).collect();
    let bits: Vec<u32> = sel.iter().map(|s| (usize::BITS - s.len().max(2).saturating_sub(1).leading_zeros()).max(1)).collect();
    if bits.iter().sum::<u32>() > 128 {
        return Err("the view has too many elements to index".into());
    }
    let shifts: Vec<u32> = bits.iter().scan(0, |at, &b| { let s = *at; *at += b; Some(s) }).collect();
    let grid_scale = (0..nd)
        .flat_map(|p| model.dim(ci, p).ntype.iter().flatten().filter(|t| !t.float).map(|t| t.store_scale()))
        .chain([model.cubes[ci].default_type.store_scale()])
        .max()
        .unwrap();

    // 1. Sums: every stored leaf under the view, added to every view cell above it.
    let stored = engine.cells_where(None, ci, &keep)?;
    let stored_n = stored.len();
    let sums: FxHashMap<u128, i128> = stored
        .par_iter()
        .fold(FxHashMap::default, |mut acc: FxHashMap<u128, i128>, (c, v)| {
            let t = model.cell_type(ci, c);
            if t.float || *v == 0 {
                return acc;
            }
            let base = *v as i128 * pow10(grid_scale - model.store_scale(ci, c));
            let mut stack: Vec<(usize, u128, i128)> = vec![(0, 0, base)];
            while let Some((p, idx, w)) = stack.pop() {
                if p == nd {
                    *acc.entry(idx).or_insert(0) += w;
                    continue;
                }
                for &(i, x) in &under[p][c[p] as usize] {
                    stack.push((p + 1, idx | (i as u128) << shifts[p], w * x as i128));
                }
            }
            acc
        })
        .reduce(FxHashMap::default, |mut a, b| {
            for (k, v) in b {
                *a.entry(k).or_insert(0) += v;
            }
            a
        });
    let decode = |idx: u128| -> Vec<u32> { (0..nd).map(|p| sel[p][((idx >> shifts[p]) & ((1u128 << bits[p]) - 1)) as usize]).collect() };
    let encode = |pos: &[usize]| -> u128 { pos.iter().enumerate().fold(0u128, |k, (p, &i)| k | (i as u128) << shifts[p]) };
    let sum_secs = start.elapsed().as_secs_f64();

    // 2. Cells a rule calculates other than by summing stored leaves: rules on totals, and
    //    leaf rules whose results are not stored (float). Candidates: the cells with data,
    //    with each such rule's pinned dimensions swapped to the selected elements it targets.
    let mut rule_cells: Vec<u128> = Vec::new();
    if want_rules {
        let rules = &model.cubes[ci].rules;
        let mut seen: rustc_hash::FxHashSet<u128> = Default::default();
        let mut keys: Vec<u128> = sums.keys().copied().collect();
        keys.sort_unstable();
        for (ri, r) in rules.iter().enumerate() {
            if !r.totals && r.materialise {
                continue; // stored: already in the sums
            }
            let pinned: Vec<(usize, Vec<usize>)> = (0..nd)
                .filter_map(|p| r.target[p].as_ref().map(|b| (p, (0..sel[p].len()).filter(|&i| b[sel[p][i] as usize]).collect::<Vec<_>>())))
                .collect();
            if pinned.iter().any(|(_, v)| v.is_empty()) {
                continue;
            }
            for &k in &keys {
                let mut pos: Vec<usize> = (0..nd).map(|p| ((k >> shifts[p]) & ((1u128 << bits[p]) - 1)) as usize).collect();
                let mut combo = vec![0usize; pinned.len()];
                loop {
                    for (j, (p, opts)) in pinned.iter().enumerate() {
                        pos[*p] = opts[combo[j]];
                    }
                    let key = encode(&pos);
                    let coord = decode(key);
                    let leaf = model.is_leaf_coord(ci, &coord);
                    if model.winning(ci, &coord, leaf) == Some(ri) && !(leaf && r.materialise) && seen.insert(key) {
                        rule_cells.push(key);
                        if rule_cells.len() > MAX_RULE_CELLS {
                            return Err(format!("the view names more than {MAX_RULE_CELLS} rule cells: narrow it"));
                        }
                    }
                    // next combination
                    let mut j = 0;
                    while j < combo.len() {
                        combo[j] += 1;
                        if combo[j] < pinned[j].1.len() {
                            break;
                        }
                        combo[j] = 0;
                        j += 1;
                    }
                    if j == combo.len() {
                        break;
                    }
                }
            }
        }
    }
    let rule_values: FxHashMap<u128, Option<Q>> =
        rule_cells.par_iter().map(|&k| (k, engine.read_q(None, ci, &decode(k)))).collect();
    let rule_secs = start.elapsed().as_secs_f64() - sum_secs;

    // 3. Rows: every cell with a value, in view order, filtered by `include`.
    let mut keys: Vec<u128> = sums.keys().chain(rule_values.keys()).copied().collect();
    keys.par_sort_unstable_by_key(|&k| (0..nd).map(|p| ((k >> shifts[p]) & ((1u128 << bits[p]) - 1)) as u32).collect::<Vec<_>>());
    keys.dedup();
    let rows: Vec<String> = keys
        .par_iter()
        .filter_map(|&k| {
            let coord = decode(k);
            let leaf = model.is_leaf_coord(ci, &coord);
            let rule = model.winning(ci, &coord, leaf);
            let source = if !leaf { if rule.is_some() { Source::Rule } else { Source::Total } } else if rule.is_some() { Source::Rule } else { Source::Input };
            let shown = match source {
                Source::Input => want_inputs,
                Source::Rule => want_rules && (leaf || want_totals),
                Source::Total => want_totals,
            };
            if !shown {
                return None;
            }
            let t = model.cell_type(ci, &coord);
            let q = match rule_values.get(&k) {
                Some(v) => *v,
                None => {
                    let raw = *sums.get(&k)?;
                    let den: i128 = (0..nd).map(|p| tables[p][((k >> shifts[p]) & ((1u128 << bits[p]) - 1)) as usize].den as i128).product();
                    engine.grid_value(ci, &coord, raw, grid_scale, den)
                }
            }?;
            let value = if t.float { format!("{}", q.to_f64()) } else { Fixed(q.round_scaled(t.scale), t.scale).to_string() };
            let mut fields: Vec<String> = (0..nd).map(|p| csv_field(&model.dim(ci, p).names[coord[p] as usize])).collect();
            fields.push(value);
            fields.push(match source { Source::Input => "input", Source::Rule => "rule", Source::Total => "total" }.into());
            Some(fields.join(","))
        })
        .collect();

    let tmp = out.with_extension("csv.tmp");
    {
        let mut f = std::io::BufWriter::with_capacity(1 << 22, std::fs::File::create(&tmp).map_err(|e| format!("{}: {e}", tmp.display()))?);
        let mut header: Vec<String> = (0..nd).map(|p| csv_field(&model.dim(ci, p).name)).collect();
        header.push("value".into());
        header.push("source".into());
        writeln!(f, "{}", header.join(",")).map_err(|e| e.to_string())?;
        for r in &rows {
            writeln!(f, "{r}").map_err(|e| e.to_string())?;
        }
        f.flush().map_err(|e| e.to_string())?;
    }
    std::fs::rename(&tmp, out).map_err(|e| e.to_string())?;
    let _ = MAXD;
    Ok(json!({
        "cube": model.cubes[ci].name,
        "view_cells": size.to_string(),
        "stored_leaves_read": stored_n,
        "rule_cells_evaluated": rule_cells.len(),
        "rows_written": rows.len(),
        "include": include,
        "seconds": {"sums": sum_secs, "rules": rule_secs, "total": start.elapsed().as_secs_f64()},
    }))
}

fn csv_field(text: &str) -> String {
    if text.contains([',', '"', '\n', '\r']) {
        format!("\"{}\"", text.replace('"', "\"\""))
    } else {
        text.to_string()
    }
}
