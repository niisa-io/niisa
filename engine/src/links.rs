// SPDX-License-Identifier: AGPL-3.0-only
//! Links between models (stage plan 4b.5), the twin of niisa_ref/links.py: a link cube of one
//! model holds a slice of another model's cube. The source's side resolves the link against its
//! cube (check_link) and reads the cells (link_rows); the reading model's side turns the rows
//! into its link cube's cells and writes those that differ (fill_link). The hub (hub.rs) runs
//! both, in dependency order, at load and after every call.

use crate::api::{model_err, out, Api, ApiError, CellKey, In, Res, V};
use crate::dec::Dec;
use crate::key::Key;
use crate::meta::{attribute_cube_name, closest, normalise, DimMeta, LinkMeta};
use rayon::prelude::*;
use serde_json::{json, Map, Value};
use rustc_hash::{FxHashMap, FxHashSet};
use std::collections::{BTreeMap, BTreeSet};

/// A source cell's mapped elements, as names in the reading model (None: no name, as an
/// attribute without a value), its value, and the source cell by name (for explain_cell).
pub type Row = (Vec<Option<String>>, V, Map<String, Value>);

/// How a link reads its source cube (link_rows_with's first half): the cube, its dimensions,
/// the positions pinned (or summed at their top) and the positions mapped, which elements of
/// each position count, and the mapped positions in order.
#[derive(Clone)]
pub struct LinkPlan {
    pub c: usize,
    dims: Vec<usize>,
    fixed: BTreeMap<usize, u32>,
    mapped: Vec<(usize, Option<String>)>,
    keep: Vec<Vec<bool>>,
    at: Vec<usize>,
}

impl LinkPlan {
    /// The source cell of a combination of the mapped elements.
    fn coord(&self, combo: &[u32]) -> Vec<u32> {
        let mut cell = vec![0u32; self.dims.len()];
        for (&p, &e) in &self.fixed {
            cell[p] = e;
        }
        for (m, &e) in self.mapped.iter().zip(combo) {
            cell[m.0] = e;
        }
        cell
    }
}

/// One combination of the mapped elements in a link cache: the reader's key it adds into (None:
/// a mapped attribute has no value), whether a sum gives it, and its value as a full read gives it.
#[derive(Clone)]
struct Combo {
    key: u32,
    summable: bool,
    value: Option<V>,
}

/// What a link keeps between fills (docs/links-incremental.md): its scan of the source cube at a
/// pinned version, every combination's value, and per reader key the exact sum of its rows, so
/// the next fill applies only what changed since. Valid for one source engine and definition.
pub struct LinkCache {
    pub engine: u64,
    pub def: String,
    /// The source's history pinned at the version this cache reflects (taken once the fill is written).
    pub pin: Option<u64>,
    /// The source's version when this cache was read: the pin must be taken at it.
    pub read_at: u64,
    /// The text store's last change among the attribute cubes the link maps (it reads their texts).
    texts_at: u64,
    plan: LinkPlan,
    scan: crate::engine::LinkScan,
    combos: FxHashMap<u128, Combo>,
    /// Combinations a sum does not give (rules, floats, text): worked out again at every fill.
    nonsum: FxHashSet<u128>,
    /// The reader's keys (mapped names), their index, and the exact sum of each key's rows.
    pub keys: Vec<Vec<Option<String>>>,
    key_ix: FxHashMap<Vec<Option<String>>, u32>,
    pub key_sum: Vec<Dec>,
    /// The reader's cell per key (the hub resolves them from the reader); None: no cell.
    pub key_cell: Vec<Option<Vec<u32>>>,
    /// The reader cells taken: two keys on one cell cannot be written key by key.
    pub cells_taken: FxHashSet<Vec<u32>>,
}

impl LinkCache {
    fn key(&mut self, names: Vec<Option<String>>) -> u32 {
        if let Some(&k) = self.key_ix.get(&names) {
            return k;
        }
        let k = self.keys.len() as u32;
        self.key_ix.insert(names.clone(), k);
        self.keys.push(names);
        self.key_sum.push(Dec::zero());
        k
    }

    /// The reader's cells for keys not resolved yet; false when two keys take one cell.
    pub fn resolve(&mut self, cells: Vec<Option<Vec<u32>>>) -> bool {
        let mut ok = true;
        for c in cells {
            if let Some(cell) = &c {
                ok &= self.cells_taken.insert(cell.clone());
            }
            self.key_cell.push(c);
        }
        ok
    }
}

/// A link read: every row (a full read), or the keys whose sum changed (an update).
pub enum LinkRead {
    Full(Vec<Row>),
    Keys(Vec<u32>),
}

/// A value as fill_link adds it: exact, floats by their shortest repr, text not at all.
fn dec_of(v: &V) -> Option<Dec> {
    match v {
        V::Fixed(n, s) => Some(Dec::scaled(*n, *s)),
        V::Float(f) => match Dec::parse(&crate::dec::py_float_repr(*f)) {
            Some(crate::dec::Parsed::Finite(d)) => Some(d),
            _ => None,
        },
        V::Text(_) => None,
    }
}

/// links.py SOURCES_SHOWN: the source cells explain_cell lists per link cell.
const SOURCES_SHOWN: usize = 20;

fn find(names: &[String], wanted: &str, what: &str, link: &LinkMeta) -> Res<usize> {
    names.iter().position(|n| normalise(n) == normalise(wanted)).ok_or_else(|| {
        let mut options = closest(wanted, names, 5);
        if options.is_empty() {
            options = names.to_vec();
        }
        ApiError { kind: "ModelError", problem: format!("Link '{}' names {what} '{wanted}', which {}::{} does not have.", link.name, link.model, link.cube),
                   options, suggestion: None }
    })
}

/// links.py _top: the element a summed dimension is read at, the one a read uses (api.rs
/// default_element): its default, else the top of its first hierarchy, else its one top element.
fn top(dim: &DimMeta) -> Res<u32> {
    if let Some(d) = dim.default {
        return Ok(d);
    }
    if let Some(h) = dim.hierarchies.first() {
        return Ok(h.1);
    }
    let roots = dim.roots();
    if roots.len() == 1 {
        return Ok(roots[0]);
    }
    if dim.elements.len() == 1 {
        return Ok(0);
    }
    Err(model_err(format!("Dimension '{}' has no single top element to sum over.", dim.name),
                  roots.iter().map(|&r| dim.elements[r as usize].name.clone()).collect(), "Pin it in the link, or give the dimension a default."))
}

fn source_of(v: &Value) -> (String, Option<String>) {
    (v["dimension"].as_str().unwrap_or_default().to_string(), v["attribute"].as_str().map(String::from))
}

impl<K: Key> Api<K> {
    /// The link cube cell a row's names name, if they all name elements.
    fn link_key(&self, dims: &[usize], names: &[Option<String>]) -> Option<Vec<u32>> {
        names.iter().enumerate().map(|(k, n)| n.as_deref().and_then(|n| self.meta.dimensions[dims[k]].find(n))).collect()
    }

    /// links.py link_sources: the source cells (by name, with values) that add up to the link
    /// cube cell `cell` names, from its source's rows.
    pub fn link_sources(&self, link: &LinkMeta, cell: &Value, rows: &[Row]) -> Option<Value> {
        let c = self.cube(&json!(link.name)).ok()?;
        let dims: Vec<usize> = self.meta.cubes[c].dims.clone();
        let coord: Vec<u32> = dims.iter().map(|&d| cell.get(&self.meta.dimensions[d].name).and_then(|v| v.as_str())
            .and_then(|n| self.meta.dimensions[d].find(n))).collect::<Option<_>>()?;
        let hits: Vec<&Row> = rows.iter().filter(|r| self.link_key(&dims, &r.0).as_ref() == Some(&coord)).collect();
        let mut out = json!({"model": link.model, "cube": link.cube,
                             "cells": hits.iter().take(SOURCES_SHOWN).map(|r| json!({"cell": r.2, "value": out(Some(r.1))})).collect::<Vec<_>>()});
        if hits.len() > SOURCES_SHOWN {
            out["more"] = json!(hits.len() - SOURCES_SHOWN);
        }
        Some(out)
    }

    /// links.py check_link and link_cells' reading half: per combination of the mapped source
    /// elements among the cube's cells under the pins and tops, the value at (mapped, pins, tops)
    /// with the mapped elements' names (or attribute values). The committed base is read.
    pub fn link_rows(&self, link: &LinkMeta) -> Res<Vec<Row>> {
        self.link_rows_with(link, true)
    }

    /// link_rows, with each row's source cell named only when `named` (explain_cell shows them;
    /// filling a link does not need them: Nov 28, 4.2M rows of names cost seconds).
    pub fn link_rows_with(&self, link: &LinkMeta, named: bool) -> Res<Vec<Row>> {
        let t0 = std::time::Instant::now();
        let mut phases: Vec<(&str, f64)> = Vec::new();
        let mut lap = |name: &'static str, t: &mut std::time::Instant| { phases.push((name, t.elapsed().as_secs_f64())); *t = std::time::Instant::now(); };
        let mut t = t0;
        let c = self.cube(&json!(link.cube))?;
        let dims: Vec<usize> = self.meta.cubes[c].dims.clone();
        let names: Vec<String> = dims.iter().map(|&d| self.meta.dimensions[d].name.clone()).collect();
        let mut fixed: BTreeMap<usize, u32> = BTreeMap::new();
        for (dname, element) in &link.pins {
            let p = find(&names, dname, "dimension", link)?;
            fixed.insert(p, Self::resolve(&self.meta.dimensions[dims[p]], element.as_str().unwrap_or_default())?);
        }
        let mut mapped: Vec<(usize, Option<String>)> = Vec::new();
        for source in link.map.values() {
            let (sdim, attribute) = source_of(source);
            let p = find(&names, &sdim, "dimension", link)?;
            if fixed.contains_key(&p) {
                return Err(model_err(format!("Link '{}' both pins and maps '{}'.", link.name, names[p]), vec![], "Pin a dimension or map it, not both."));
            }
            if let Some(a) = &attribute {
                let sd = &self.meta.dimensions[dims[p]];
                let attrs: Vec<String> = sd.attributes.iter().filter(|a| !sd.attr_gone(&a.0)).map(|a| a.0.clone()).collect();
                find(&attrs, a, &format!("an attribute of {}:", names[p]), link)?;
            }
            mapped.push((p, attribute));
        }
        for p in 0..dims.len() {
            if !fixed.contains_key(&p) && !mapped.iter().any(|m| m.0 == p) {
                fixed.insert(p, top(&self.meta.dimensions[dims[p]])?);
            }
        }
        let mut keep: Vec<Vec<bool>> = dims.iter().map(|&d| vec![true; self.meta.dimensions[d].elements.len()]).collect();
        for (&p, &e) in &fixed {
            keep[p] = vec![false; keep[p].len()];
            for l in self.meta.dimensions[dims[p]].leaf_set_under(e) {
                keep[p][l as usize] = true;
            }
        }
        let at: Vec<usize> = mapped.iter().map(|m| m.0).collect();
        lap("setup", &mut t);
        let combos: BTreeSet<Vec<u32>> = self.engine.distinct_where(c, &keep, &at);
        lap("distinct", &mut t);
        let coords: Vec<Vec<u32>> = combos.iter().map(|combo| {
            let mut cell = vec![0u32; dims.len()];
            for (&p, &e) in &fixed {
                cell[p] = e;
            }
            for (m, &e) in mapped.iter().zip(combo) {
                cell[m.0] = e;
            }
            cell
        }).collect();
        // The totals among them are summed together, in one scan of the cube's cells, not one each.
        lap("coords", &mut t);
        let scans: Vec<bool> = coords.par_iter().map(|k| !self.model().cell_type(c, k).text && self.engine.scans(c, k)).collect();
        lap("scans", &mut t);
        let by: Vec<usize> = mapped.iter().map(|m| m.0).collect::<BTreeSet<_>>().into_iter().collect();
        let grouped = if scans.iter().filter(|&&s| s).count() >= self.grid_min.max(2) { Some(self.engine.group_sums(c, &coords[0], &by)) } else { None };
        lap("group_sums", &mut t);
        let values: Vec<Option<V>> = coords.par_iter().zip(&scans).map(|(k, &scan)| match &grouped {
            Some((sums, scale, den)) if scan => {
                let sum = sums.get(&by.iter().map(|&p| k[p]).collect::<Vec<u32>>()).copied().unwrap_or(0);
                let t = self.model().cell_type(c, k);
                self.engine.grid_value(c, k, sum, *scale, *den).map(|q| V::Fixed(q.round_scaled(t.scale), t.scale))
            }
            _ => self.value(None, c, k),
        }).collect();
        lap("values", &mut t);
        // One row per combination, built on every core (Nov 29: 6.2 s on one core for Sales by
        // CC's 4.17M rows); the order is the combinations' order, as before.
        let combos: Vec<Vec<u32>> = combos.into_iter().collect();
        let built: Vec<Res<Option<Row>>> = combos.par_iter().zip(&coords).zip(values).map(|((combo, cell), value)| {
            let value = match value {
                None | Some(V::Text(_)) => return Ok(None),
                Some(v) => v,
            };
            let mut key = Vec::with_capacity(mapped.len());
            for ((p, attribute), &e) in mapped.iter().zip(combo) {
                let sdim = &self.meta.dimensions[dims[*p]];
                key.push(match attribute {
                    None => Some(sdim.elements[e as usize].name.clone()),
                    Some(a) => {
                        let ac = self.cube(&json!(attribute_cube_name(&sdim.name)))?;
                        let aid = sdim.attributes.iter().position(|x| normalise(&x.0) == normalise(a)).unwrap() as u32;
                        match self.value(None, ac, &[e, aid]) {
                            None => None,
                            v => out(v).as_str().map(String::from),
                        }
                    }
                });
            }
            let shown: Map<String, Value> = if named {
                cell.iter().enumerate().map(|(p, &e)| (names[p].clone(), json!(self.meta.dimensions[dims[p]].elements[e as usize].name))).collect()
            } else {
                Map::new()
            };
            Ok(Some((key, value, shown)))
        }).collect();
        let mut rows = Vec::with_capacity(built.len());
        for b in built {
            if let Some(r) = b? {
                rows.push(r);
            }
        }
        lap("rows", &mut t);
        // Where a slow link read spends its time (Nov 29: Sales by CC took 22 s after every commit).
        if t0.elapsed().as_secs_f64() >= 0.5 {
            crate::log::event(crate::log::Level::Info, "link_read_phases", json!({"link": link.name, "rows": rows.len(),
                "phases": phases.iter().map(|(n, s)| json!([n, (s * 1000.0).round() / 1000.0])).collect::<Vec<_>>()}));
        }
        Ok(rows)
    }

    /// link_rows_with's plan: the link resolved against its source cube.
    fn link_plan(&self, link: &LinkMeta) -> Res<LinkPlan> {
        let c = self.cube(&json!(link.cube))?;
        let dims: Vec<usize> = self.meta.cubes[c].dims.clone();
        let names: Vec<String> = dims.iter().map(|&d| self.meta.dimensions[d].name.clone()).collect();
        let mut fixed: BTreeMap<usize, u32> = BTreeMap::new();
        for (dname, element) in &link.pins {
            let p = find(&names, dname, "dimension", link)?;
            fixed.insert(p, Self::resolve(&self.meta.dimensions[dims[p]], element.as_str().unwrap_or_default())?);
        }
        let mut mapped: Vec<(usize, Option<String>)> = Vec::new();
        for source in link.map.values() {
            let (sdim, attribute) = source_of(source);
            let p = find(&names, &sdim, "dimension", link)?;
            if fixed.contains_key(&p) {
                return Err(model_err(format!("Link '{}' both pins and maps '{}'.", link.name, names[p]), vec![], "Pin a dimension or map it, not both."));
            }
            if let Some(a) = &attribute {
                let sd = &self.meta.dimensions[dims[p]];
                let attrs: Vec<String> = sd.attributes.iter().filter(|a| !sd.attr_gone(&a.0)).map(|a| a.0.clone()).collect();
                find(&attrs, a, &format!("an attribute of {}:", names[p]), link)?;
            }
            mapped.push((p, attribute));
        }
        for p in 0..dims.len() {
            if !fixed.contains_key(&p) && !mapped.iter().any(|m| m.0 == p) {
                fixed.insert(p, top(&self.meta.dimensions[dims[p]])?);
            }
        }
        let mut keep: Vec<Vec<bool>> = dims.iter().map(|&d| vec![true; self.meta.dimensions[d].elements.len()]).collect();
        for (&p, &e) in &fixed {
            keep[p] = vec![false; keep[p].len()];
            for l in self.meta.dimensions[dims[p]].leaf_set_under(e) {
                keep[p][l as usize] = true;
            }
        }
        let at: Vec<usize> = mapped.iter().map(|m| m.0).collect();
        Ok(LinkPlan { c, dims, fixed, mapped, keep, at })
    }

    /// A combination's names in the reader, as link_rows_with gives them.
    fn combo_names(&self, plan: &LinkPlan, combo: &[u32]) -> Res<Vec<Option<String>>> {
        let mut key = Vec::with_capacity(plan.mapped.len());
        for ((p, attribute), &e) in plan.mapped.iter().zip(combo) {
            let sdim = &self.meta.dimensions[plan.dims[*p]];
            key.push(match attribute {
                None => Some(sdim.elements[e as usize].name.clone()),
                Some(a) => {
                    let ac = self.cube(&json!(attribute_cube_name(&sdim.name)))?;
                    let aid = sdim.attributes.iter().position(|x| normalise(&x.0) == normalise(a)).unwrap() as u32;
                    match self.value(None, ac, &[e, aid]) {
                        None => None,
                        v => out(v).as_str().map(String::from),
                    }
                }
            });
        }
        Ok(key)
    }

    /// A combination's value: its scan sum rounded as a read rounds it, or read (rules, floats).
    fn combo_value(&self, plan: &LinkPlan, scan: &crate::engine::LinkScan, g: u128, coord: &[u32], summable: bool) -> Option<V> {
        if summable {
            let sum = scan.cells.get(&g).map_or(0, |x| x.1);
            let t = self.model().cell_type(plan.c, coord);
            self.engine.grid_value(plan.c, coord, sum, scan.scale, scan.den).map(|q| V::Fixed(q.round_scaled(t.scale), t.scale))
        } else {
            self.value(None, plan.c, coord)
        }
    }

    /// The attribute cubes a link reads text from (it maps attributes): a text change there
    /// means a full read.
    fn link_text_cubes(&self, plan: &LinkPlan) -> Vec<usize> {
        plan.mapped.iter().filter(|m| m.1.is_some())
            .filter_map(|m| self.cube(&json!(attribute_cube_name(&self.meta.dimensions[plan.dims[m.0]].name))).ok()).collect()
    }

    /// A link read through its cache (docs/links-incremental.md): when the cache is for this
    /// engine and definition and its pin holds, only the combinations whose cells changed since
    /// (and those a sum does not give) are worked out again, and the keys whose sum moved come
    /// back. Otherwise the cube is read in full and a new cache made. Reads only: the hub pins
    /// the version once the fill is written. NIISA_LINK_VERIFY=1 compares every read with
    /// link_rows_with and stops the server (exit 98) on any difference.
    pub fn link_read(&self, link: &LinkMeta, def: String, cache: Option<LinkCache>) -> Res<(LinkRead, Option<LinkCache>)> {
        let t = std::time::Instant::now();
        let r = self.link_read_inner(link, def, cache)?;
        if let Some(cache) = &r.1 {
            if std::env::var("NIISA_LINK_VERIFY").is_ok_and(|v| v == "1") {
                self.verify_link_cache(link, cache)?;
            }
        }
        if t.elapsed().as_secs_f64() >= 0.5 {
            crate::log::event(crate::log::Level::Info, "link_read", json!({"link": link.name, "incremental": matches!(r.0, LinkRead::Keys(_)),
                "seconds": t.elapsed().as_secs_f64(), "combinations": r.1.as_ref().map(|c| c.combos.len())}));
        }
        Ok(r)
    }

    /// Dec 11: a cache read from the engine the last structure commit replaced, taken over by this
    /// one when that commit left the link's cube as it was (Api::link_carry): its cells the same
    /// at the same keys, no rule of it worked out again, no write, no rename; the cache up to date
    /// with the old engine; the link and its texts as they were; and the plan and weights the same
    /// for every element the old engine knew (new elements hold no cell of the cube). It then
    /// updates from the version pinned on the new engine at the swap. Before, every structure
    /// commit in the sales model read finance's links from the whole cube again (10 to 11 s at
    /// full size). NIISA_NO_LINK_CARRY=1 reads in full, as before; NIISA_LINK_VERIFY=1 checks.
    fn link_carry(&self, link: &LinkMeta, def: &str, mut c: LinkCache) -> (LinkCache, Option<u64>) {
        let log = std::env::var("NIISA_DERIVE_LOG").is_ok_and(|v| v == "1");
        let why = (|| -> Result<u64, &'static str> {
            let Some((from, to, pin, cubes)) = &self.link_carry else { return Err("no structure commit to carry over") };
            if c.engine != *from || self.engine.id != *to {
                return Err("read from another engine");
            }
            if std::env::var("NIISA_NO_LINK_CARRY").is_ok_and(|v| v == "1") {
                return Err("NIISA_NO_LINK_CARRY");
            }
            let Some(at) = c.pin else { return Err("not pinned") };
            match cubes.get(c.plan.c) {
                Some(Some(last)) if last.is_none_or(|l| l < at) => {}
                Some(Some(_)) => return Err("changed since its read"),
                _ => return Err("the cube's cells did not come over as they were"),
            }
            let parts = |d: &str| -> Option<(String, String)> {
                let mut it = d.rsplitn(3, '|');
                let reader = it.next()?.to_string();
                let _structure = it.next()?;
                Some((it.next()?.to_string(), reader))
            };
            if parts(&c.def).is_none() || parts(&c.def) != parts(def) {
                return Err("the link or its reader changed");
            }
            let plan = self.link_plan(link).map_err(|_| "no plan")?;
            let old = &c.plan;
            let same = plan.c == old.c && plan.dims == old.dims && plan.fixed == old.fixed && plan.mapped == old.mapped && plan.at == old.at
                && plan.keep.len() == old.keep.len()
                && plan.keep.iter().zip(&old.keep).all(|(n, o)| n.len() >= o.len() && n[..o.len()] == o[..]);
            if !same {
                return Err("the plan differs");
            }
            if self.text.last_change(&self.link_text_cubes(&plan)) != c.texts_at {
                return Err("texts changed");
            }
            let base = plan.coord(&vec![0; plan.at.len()]);
            if !self.engine.link_scan_carry(&mut c.scan, plan.c, &plan.at, &base) {
                return Err("weights differ");
            }
            c.plan = plan;
            Ok(*pin)
        })();
        match why {
            Ok(pin) => {
                if log {
                    eprintln!("link: {} carried over the structure commit", link.name);
                }
                c.engine = self.engine.id;
                c.pin = None; // the old engine's pin went with it; the hub pins this engine after the fill
                c.def = def.to_string();
                (c, Some(pin))
            }
            Err(why) => {
                if log && self.link_carry.is_some() {
                    eprintln!("link: {} not carried: {why}", link.name);
                }
                (c, None)
            }
        }
    }

    fn link_read_inner(&self, link: &LinkMeta, def: String, cache: Option<LinkCache>) -> Res<(LinkRead, Option<LinkCache>)> {
        let (cache, carried) = match cache {
            Some(c) if c.engine != self.engine.id => {
                let (c, p) = self.link_carry(link, &def, c);
                (Some(c), p)
            }
            other => (other, None),
        };
        let fresh = |c: &LinkCache| c.engine == self.engine.id && c.def == def && (c.pin.is_some() || carried.is_some())
            && self.text.last_change(&self.link_text_cubes(&c.plan)) == c.texts_at;
        if let Some(mut cache) = cache.filter(fresh) {
            let plan = cache.plan.clone();
            let texts = self.link_text_cubes(&plan);
            // NIISA_LINK_UPDATE_LIMIT (tests): a small limit, so both paths run on small models.
            let limit = std::env::var("NIISA_LINK_UPDATE_LIMIT").ok().and_then(|v| v.parse().ok()).unwrap_or((cache.combos.len() / 2).max(50_000));
            let moved = self.engine.link_update(&mut cache.scan, carried.or(cache.pin).unwrap(), plan.c, &plan.keep, &plan.at, &texts, limit);
            if let Some(moved) = moved {
                let todo: Vec<u128> = moved.iter().chain(cache.nonsum.iter().filter(|g| !moved.contains(g))).copied().collect();
                let scan = &cache.scan;
                let combos = &cache.combos;
                // Per combination: whether it is still there, and if so (new: its names and
                // whether a sum gives it) its value now.
                type Worked = (u128, Option<(Option<Vec<Option<String>>>, bool, Option<V>)>);
                let worked: Vec<Res<Worked>> = todo.par_iter().map(|&g| {
                    if !scan.cells.contains_key(&g) {
                        return Ok((g, None));
                    }
                    let coord = plan.coord(&crate::engine::key_coords(g, plan.at.len()));
                    let (names, summable) = match combos.get(&g) {
                        Some(c) => (None, c.summable),
                        None => (Some(self.combo_names(&plan, &crate::engine::key_coords(g, plan.at.len()))?), self.engine.link_summable(plan.c, &coord)),
                    };
                    Ok((g, Some((names, summable, self.combo_value(&plan, scan, g, &coord, summable)))))
                }).collect();
                let mut changed: BTreeSet<u32> = BTreeSet::new();
                for w in worked {
                    let (g, now) = w?;
                    let old = cache.combos.get(&g).cloned();
                    match now {
                        None => {
                            if let Some(o) = old {
                                if let Some(d) = o.value.as_ref().and_then(dec_of) {
                                    cache.key_sum[o.key as usize] = cache.key_sum[o.key as usize].sub(&d);
                                    changed.insert(o.key);
                                }
                                cache.combos.remove(&g);
                            }
                            cache.nonsum.remove(&g);
                        }
                        Some((names, summable, value)) => {
                            let key = match (&old, names) {
                                (Some(o), _) => o.key,
                                (None, Some(n)) => cache.key(n),
                                (None, None) => unreachable!("a new combination has its names"),
                            };
                            let (od, nd) = (old.as_ref().and_then(|o| o.value.as_ref()).and_then(dec_of), value.as_ref().and_then(dec_of));
                            let differs = match (&od, &nd) {
                                (Some(a), Some(b)) => !a.eq_value(b),
                                (None, None) => false,
                                _ => true,
                            };
                            if differs {
                                let mut sum = cache.key_sum[key as usize].clone();
                                if let Some(a) = &od {
                                    sum = sum.sub(a);
                                }
                                if let Some(b) = &nd {
                                    sum = sum.add(b);
                                }
                                cache.key_sum[key as usize] = sum;
                                changed.insert(key);
                            }
                            if !summable {
                                cache.nonsum.insert(g);
                            }
                            cache.combos.insert(g, Combo { key, summable, value });
                        }
                    }
                }
                cache.read_at = self.version;
                return Ok((LinkRead::Keys(changed.into_iter().collect()), Some(cache)));
            }
        }
        let plan = self.link_plan(link)?;
        if plan.at.len() > crate::engine::LINK_KEY_DIMS {
            return Ok((LinkRead::Full(self.link_rows_with(link, false)?), None));
        }
        let base = plan.coord(&vec![0; plan.at.len()]);
        let scan = self.engine.link_scan(plan.c, &plan.keep, &plan.at, &base);
        let gs: Vec<u128> = scan.cells.keys().copied().collect();
        type Made = (u128, Vec<Option<String>>, bool, Option<V>);
        let made: Vec<Res<Made>> = gs.par_iter().map(|&g| {
            let combo = crate::engine::key_coords(g, plan.at.len());
            let coord = plan.coord(&combo);
            let summable = self.engine.link_summable(plan.c, &coord);
            Ok((g, self.combo_names(&plan, &combo)?, summable, self.combo_value(&plan, &scan, g, &coord, summable)))
        }).collect();
        let texts_at = self.text.last_change(&self.link_text_cubes(&plan));
        let mut cache = LinkCache { engine: self.engine.id, def, pin: None, read_at: self.version, texts_at, plan, scan, combos: FxHashMap::default(),
                                    nonsum: FxHashSet::default(), keys: Vec::new(), key_ix: FxHashMap::default(), key_sum: Vec::new(),
                                    key_cell: Vec::new(), cells_taken: FxHashSet::default() };
        let mut rows = Vec::with_capacity(made.len());
        for m in made {
            let (g, names, summable, value) = m?;
            let key = cache.key(names.clone());
            if let Some(d) = value.as_ref().and_then(dec_of) {
                cache.key_sum[key as usize] = cache.key_sum[key as usize].add(&d);
            }
            if !summable {
                cache.nonsum.insert(g);
            }
            if let Some(v) = value.filter(|v| !matches!(v, V::Text(_))) {
                rows.push((names, v, Map::new()));
            }
            cache.combos.insert(g, Combo { key, summable, value });
        }
        Ok((LinkRead::Full(rows), Some(cache)))
    }

    /// NIISA_LINK_VERIFY: the cache's sum per key against a full read's (tests; exit 98 on a difference).
    fn verify_link_cache(&self, link: &LinkMeta, cache: &LinkCache) -> Res<()> {
        let mut want: BTreeMap<Vec<Option<String>>, Dec> = BTreeMap::new();
        for (names, v, _) in self.link_rows_with(link, false)? {
            if let Some(d) = dec_of(&v) {
                let s = want.remove(&names).map_or(d.clone(), |s| s.add(&d));
                want.insert(names, s);
            }
        }
        let zero = Dec::zero();
        let mut bad: Vec<String> = Vec::new();
        for (k, names) in cache.keys.iter().enumerate() {
            let w = want.remove(names).unwrap_or_else(Dec::zero);
            if !cache.key_sum[k].eq_value(&w) {
                bad.push(format!("{names:?}: cache {:?}, full {:?}", cache.key_sum[k], w));
            }
        }
        for (names, w) in want {
            if !w.eq_value(&zero) {
                bad.push(format!("{names:?}: not in the cache, full {w:?}"));
            }
        }
        if !bad.is_empty() {
            eprintln!("NIISA_LINK_VERIFY: link '{}' from its cache differs from a full read at {} keys; first: {:?}", link.name, bad.len(), &bad[..bad.len().min(3)]);
            std::process::exit(98);
        }
        Ok(())
    }

    /// The reader's side of a cache: the link cube cell each key names (None: none).
    pub fn link_cells_of(&self, name: &str, keys: &[Vec<Option<String>>]) -> Res<Vec<Option<Vec<u32>>>> {
        let c = self.cube(&json!(name))?;
        let dims: Vec<usize> = self.meta.cubes[c].dims.clone();
        Ok(keys.iter().map(|k| self.link_key(&dims, k)).collect())
    }

    /// fill_link for an update: only the cells whose sum moved, each with the exact sum of its
    /// rows (rounded here as fill_link rounds it; zero clears it). Whether it wrote anything.
    pub fn fill_link_cells(&mut self, name: &str, cells: Vec<(Vec<u32>, Dec)>) -> Res<bool> {
        let c = self.cube(&json!(name))?;
        let scale = self.model().cubes[c].scale;
        let mut writes: Vec<(CellKey, Option<In>)> = Vec::new();
        for (k, sum) in cells {
            let q = Dec::from_big(sum.quantize(scale), scale);
            let now = self.value(None, c, &k);
            if q.is_zero() {
                if now.is_some() {
                    writes.push(((c, k), None));
                }
                continue;
            }
            let same = match now {
                Some(V::Fixed(n, s)) => Dec::scaled(n, s).eq_value(&q),
                _ => false,
            };
            if !same {
                writes.push(((c, k), Some(In::Num(q))));
            }
        }
        if writes.is_empty() {
            return Ok(false);
        }
        self.apply(None, writes.iter().map(|(k, v)| (k, v.as_ref())))?;
        self.save_link_cube(name, c);
        self.note_filled();
        Ok(true)
    }

    /// The link pinned at this version for the cache (the hub, once the fill is written).
    pub fn link_pin(&mut self) -> (u64, u64) {
        (self.engine.id, self.engine.pin_version())
    }

    /// A link cache's pin let go, if it is this engine's.
    pub fn link_unpin(&mut self, engine: u64, pin: u64) {
        if engine == self.engine.id {
            self.engine.unpin_version(pin);
        }
    }

    /// link_cells' writing half and Server.fill_links' write: the link cube's cells from the
    /// rows (values mapping to one cell add up, then round to the cube's type), written to the
    /// base where they differ, cells no longer there cleared. Open sandboxes keep their view.
    /// Whether it wrote anything.
    pub fn fill_link(&mut self, name: &str, rows: Vec<Row>) -> Res<bool> {
        let c = self.cube(&json!(name))?;
        let dims: Vec<usize> = self.meta.cubes[c].dims.clone();
        let mut sums: BTreeMap<Vec<u32>, Dec> = BTreeMap::new();
        for (names, value, _) in rows {
            let Some(key) = self.link_key(&dims, &names) else { continue };
            let v = match value {
                V::Fixed(n, s) => Dec::scaled(n, s),
                V::Float(f) => match Dec::parse(&crate::dec::py_float_repr(f)) {
                    Some(crate::dec::Parsed::Finite(d)) => d,
                    _ => continue,
                },
                V::Text(_) => continue,
            };
            let sum = sums.remove(&key).map_or(v.clone(), |s| s.add(&v));
            sums.insert(key, sum);
        }
        let scale = self.model().cubes[c].scale;
        let mut wanted: BTreeMap<Vec<u32>, Dec> = BTreeMap::new();
        for (k, v) in sums {
            let q = Dec::from_big(v.quantize(scale), scale);
            if !q.is_zero() {
                wanted.insert(k, q);
            }
        }
        let keep: Vec<Vec<bool>> = dims.iter().map(|&d| vec![true; self.meta.dimensions[d].elements.len()]).collect();
        let held = self.engine.cells_where(None, c, &keep).map_err(crate::write::engine_err)?;
        let mut writes: Vec<(CellKey, Option<In>)> = Vec::new();
        for (k, _) in &held {
            if !wanted.contains_key(k) {
                writes.push(((c, k.clone()), None));
            }
        }
        for (k, v) in wanted {
            let same = match self.value(None, c, &k) {
                Some(V::Fixed(n, s)) => Dec::scaled(n, s).eq_value(&v),
                _ => false,
            };
            if !same {
                writes.push(((c, k), Some(In::Num(v))));
            }
        }
        if writes.is_empty() {
            return Ok(false);
        }
        self.apply(None, writes.iter().map(|(k, v)| (k, v.as_ref())))?;
        self.save_link_cube(name, c);
        self.note_filled();
        Ok(true)
    }

    /// The open sandboxes' bases moved without a new version: their next refresh replays.
    fn note_filled(&mut self) {
        let open: Vec<String> = self.sandboxes.iter().map(|sb| sb.id.clone()).collect();
        self.filled_since.extend(open);
    }

    /// Kept on disk, so a restart starts from these values and its fill changes nothing.
    fn save_link_cube(&self, name: &str, c: usize) {
        if let Some(dir) = self.persist.as_ref().map(|p| p.dir().to_path_buf()) {
            let dims: Vec<usize> = self.meta.cubes[c].dims.clone();
            let keep: Vec<Vec<bool>> = dims.iter().map(|&d| vec![true; self.meta.dimensions[d].elements.len()]).collect();
            let saved = self.engine.cells_where(None, c, &keep).map_err(|e| format!("{e:?}"))
                .and_then(|all| crate::load::write_cube_cells(&dir, &self.engine.model, c, &all));
            if let Err(e) = saved {
                crate::log::event(crate::log::Level::Warn, "link_not_saved", json!({"link": name, "problem": e}));
            }
        }
    }
}
