// SPDX-License-Identifier: AGPL-3.0-only
//! Memory by object (docs/resources-design.md, step 1): what a model, its cubes, its dimensions,
//! its history and its open sandboxes hold, for the Explorer's Resources sections.
//!
//! Cells and aggregates are measured: the allocation sizes of their stores. Everything else is
//! estimated from lengths and capacities, and marked so. Nothing reads a cell, so the cost grows
//! with the number of chunks, elements and history entries, not with the cells. The server's
//! figure (Hub::memory) puts what the operating system counts beside these, and calls the rest
//! unassigned rather than spreading it over the objects.

use crate::api::Api;
use crate::key::Key;
use serde_json::{json, Value};

/// A standard library (SwissTable) hash map's bytes for `capacity` entries: its buckets, one
/// control byte each, and a group of spare control bytes. Estimated: buckets are the capacity
/// over 7/8, rounded up to a power of two.
pub fn std_map_bytes<K, V>(capacity: usize) -> usize {
    if capacity == 0 {
        return 0;
    }
    let buckets = if capacity < 8 { (capacity + 1).next_power_of_two().max(4) } else { (capacity * 8 / 7).next_power_of_two() };
    buckets * (std::mem::size_of::<(K, V)>() + 1) + 16
}

/// A vector's heap bytes (its capacity), not counting what its items hold elsewhere.
pub fn vec_bytes<T>(v: &Vec<T>) -> usize {
    v.capacity() * std::mem::size_of::<T>()
}

/// A string's heap bytes.
pub fn str_bytes(s: &str) -> usize {
    s.len()
}

/// A JSON value's bytes in memory, estimated: each value's slot, strings' text, and each
/// object entry's key and index (the model document and structure history are JSON).
pub fn json_bytes(v: &Value) -> usize {
    const SLOT: usize = std::mem::size_of::<Value>();
    SLOT + match v {
        Value::String(s) => s.capacity(),
        Value::Array(a) => a.capacity() * SLOT + a.iter().map(|x| json_bytes(x) - SLOT).sum::<usize>(),
        Value::Object(m) => m.iter().map(|(k, x)| k.capacity() + 24 + 16 + json_bytes(x)).sum::<usize>(),
        _ => 0,
    }
}

/// A figure: bytes, and whether they were measured (allocation sizes) or estimated.
fn part(bytes: usize, measured: bool) -> Value {
    json!({"bytes": bytes, "measured": measured})
}

impl<K: Key> Api<K> {
    /// The model's memory, by object. `total_bytes` is the sum of every part named here, each
    /// counted once: a cube's cells and aggregates, a dimension's elements and attribute values,
    /// the change history, the model document, and each open sandbox.
    pub fn memory(&self) -> Value {
        let meta = &self.meta;
        let model = &self.engine.model;
        let (mut measured, mut estimated) = (0usize, 0usize);
        let mut add = |b: usize, m: bool| if m { measured += b } else { estimated += b };

        // Attribute cubes and their name dimensions belong to the dimension they describe.
        let owner_of_cube = |ci: usize| -> Option<String> {
            let c = &meta.cubes[ci];
            (c.kind == "attribute").then(|| c.of.clone().unwrap_or_else(|| c.name.trim_start_matches("#_").to_string()))
        };
        let owner_of_dim = |name: &str| -> Option<String> {
            let inner = name.strip_prefix("#_")?.strip_suffix('_')?;
            meta.dimensions.iter().any(|d| d.name == inner).then(|| inner.to_string())
        };

        // per dimension: (structure estimated, attribute cells measured, attribute cells estimated)
        let mut dims: Vec<(String, usize, usize, usize, usize, bool)> = Vec::new(); // name, elements, structure, attr measured, attr estimated, deleted
        for d in &meta.dimensions {
            if owner_of_dim(&d.name).is_some() {
                continue;
            }
            let runtime = model.dims.iter().find(|x| x.name == d.name).map_or(0, |x| x.estimated_bytes());
            let live = d.elements.iter().filter(|e| !e.deleted).count();
            dims.push((d.name.clone(), live, d.estimated_bytes() + runtime, 0, 0, d.deleted));
        }
        // attribute name dimensions count with their owner
        for d in &meta.dimensions {
            if let Some(owner) = owner_of_dim(&d.name) {
                let runtime = model.dims.iter().find(|x| x.name == d.name).map_or(0, |x| x.estimated_bytes());
                if let Some(x) = dims.iter_mut().find(|x| x.0 == owner) {
                    x.2 += d.estimated_bytes() + runtime;
                }
            }
        }

        let mut cubes = Vec::new();
        let mut deleted_bytes = (0usize, 0usize);
        for (ci, c) in meta.cubes.iter().enumerate() {
            if ci >= self.engine.cubes.len() {
                break;
            }
            let (cells, aggs, n_aggs) = self.engine.cube_bytes(ci);
            let text = self.text.cube_bytes(ci);
            let rules = c.rules.iter().map(|r| r.len() + 24).sum::<usize>() + vec_bytes(&model.cubes[ci].rules) * 2;
            if let Some(owner) = owner_of_cube(ci) {
                if let Some(x) = dims.iter_mut().find(|x| x.0 == owner) {
                    x.3 += cells + aggs;
                    x.4 += text;
                    continue;
                }
            }
            if c.deleted {
                deleted_bytes.0 += cells + aggs;
                deleted_bytes.1 += text + rules;
                continue;
            }
            let cs = &self.engine.cubes[ci];
            add(cells + aggs, true);
            add(text + rules, false);
            cubes.push(json!({"cube": c.name, "kind": c.kind, "leaf_cells": cs.leaf.len(),
                "text_cells": self.text.base.get(ci).map_or(0, |m| m.len()), "aggregates": n_aggs,
                "cells": part(cells, true), "aggregate_cells": part(aggs, true), "text": part(text, false), "rules": part(rules, false),
                "total_bytes": cells + aggs + text + rules}));
        }
        let dimensions: Vec<Value> = dims.iter().filter(|d| !d.5).map(|(name, n, s, am, ae, _)| {
            json!({"dimension": name, "elements": n, "structure": part(*s, false), "attribute_values": part(am + ae, *ae == 0),
                   "total_bytes": s + am + ae})
        }).collect();
        for (_, _, s, am, ae, del) in &dims {
            if *del {
                deleted_bytes.0 += am;
                deleted_bytes.1 += s + ae;
            } else {
                add(*am, true);
                add(s + ae, false);
            }
        }
        add(deleted_bytes.0, true);
        add(deleted_bytes.1, false);

        // history: committed changes per input cell, load histories, structure operations
        // each cell's list of changes, from a sample of cells (a load changes 100,000s at once)
        let sample = self.history.sample(256);
        let per: usize = sample.iter().map(|(_, v)| vec_bytes(v) + v.iter().map(|h| h.sandbox.capacity() + json_bytes(&h.op_id) - std::mem::size_of::<Value>() + in_heap(h.new.as_ref())).sum::<usize>()).sum();
        let entries = if sample.is_empty() { 0 } else { per * self.history.len() / sample.len() };
        let history = self.history.bytes() + entries + self.loads.iter().map(|l| l.bytes()).sum::<usize>();
        // spread patterns (each total's shares), earlier writes' results kept for safe retries,
        // and the engine's cache of totals read: the model's own, beside its cells
        let patterns = patterns_bytes(&self.patterns);
        let retries = sampled_map_bytes(&self.direct_ops);
        let cache = self.engine.cache_bytes();
        add(patterns + retries + cache, false);
        // the document and structure history change only when structure is committed: counted
        // once for each, not on every call
        let (structure, document) = documents(&meta.name, self.structure_history.len(), self.source.as_ref().map(|d| d as *const Value as usize), || {
            (self.structure_history.iter().map(json_bytes).sum::<usize>(), self.source.as_ref().map_or(0, json_bytes))
        });
        add(history + structure + document, false);

        // sandboxes: their writes, their overlays (in the base's engine or in a side's), their text,
        // and a side engine of their own; a side shared by several (the base's earlier model) apart
        let mut sandboxes = Vec::new();
        let mut shared = std::collections::BTreeMap::<u32, usize>::new();
        for s in &self.sandboxes {
            if let Some(side) = s.side {
                *shared.entry(side).or_default() += 1;
            }
        }
        for s in &self.sandboxes {
            let engine = s.side.and_then(|id| self.sides.get(&id)).map_or(&self.engine, |side| &side.engine);
            let overlay: usize = engine.overlay_bytes(s.overlay).iter().sum();
            let text: usize = self.text.overlay_bytes(s.overlay).iter().sum();
            let s_work = s.work();
            let own_patterns = if std::sync::Arc::ptr_eq(&s_work.patterns, &self.patterns) { 0 } else { patterns_bytes(&s_work.patterns) };
            let write_values: usize = s_work.writes.sample(256).iter().map(|(_, w)| in_heap(w.value.as_ref()) + json_bytes(&w.op_id) - std::mem::size_of::<Value>()).sum::<usize>()
                * s_work.writes.len() / s_work.writes.sample(256).len().max(1);
            let writes = s_work.writes.bytes() + write_values + s.structure.iter().map(json_bytes).sum::<usize>() + sampled_map_bytes(&s_work.ops) + own_patterns;
            let own_side = s.side.filter(|id| shared.get(id) == Some(&1)).and_then(|id| self.sides.get(&id));
            let side = own_side.map_or(0, |x| {
                x.engine.total_bytes() - overlay + x.meta.dimensions.iter().map(|d| d.estimated_bytes()).sum::<usize>() + x.doc.as_ref().map_or(0, json_bytes)
            });
            add(overlay, false);
            add(text + writes + side, false);
            sandboxes.push(json!({"sandbox": s.name, "id": s.id, "base_version": s.base_version, "writes": s_work.writes.len(),
                "cells": part(overlay, false), "other": part(text + writes, false), "own_model": part(side, false),
                "total_bytes": overlay + text + writes + side}));
        }
        let earlier: usize = shared.iter().filter(|(_, n)| **n > 1).filter_map(|(id, _)| self.sides.get(id)).map(|x| {
            let overlays: usize = self.sandboxes.iter().filter(|s| s.side.is_some_and(|i| self.sides.get(&i).is_some_and(|y| std::ptr::eq(y, x))))
                .map(|s| x.engine.overlay_bytes(s.overlay).iter().sum::<usize>()).sum();
            x.engine.total_bytes() - overlays + x.meta.dimensions.iter().map(|d| d.estimated_bytes()).sum::<usize>()
        }).sum();
        add(earlier, false);

        json!({"model": meta.name, "version": self.version, "total_bytes": measured + estimated,
               "measured_bytes": measured, "estimated_bytes": estimated,
               "cubes": cubes, "dimensions": dimensions,
               "history": part(history, false), "structure_history": part(structure, false), "document": part(document, false),
               "sandboxes": sandboxes, "earlier_model_for_sandboxes": part(earlier, false),
               "spread_patterns": part(patterns, false), "write_results": part(retries, false), "read_cache": part(cache, false),
               "deleted_kept": part(deleted_bytes.0 + deleted_bytes.1, deleted_bytes.1 == 0)})
    }
}

/// A model's figure, worked out again unless the last one took over 5 ms and is under 10 s old
/// with the same version and open sandboxes: a big model is not counted on every page refresh.
pub fn cached(model: &str, version: u64, sandboxes: &[String], make: impl FnOnce() -> Value) -> Value {
    use std::collections::HashMap;
    use std::sync::{Mutex, OnceLock};
    use std::time::Instant;
    type Entry = (Instant, u64, Vec<String>, f64, Value);
    static LAST: OnceLock<Mutex<HashMap<String, Entry>>> = OnceLock::new();
    let last = LAST.get_or_init(Default::default);
    if let Some((at, v, s, took, figure)) = last.lock().unwrap_or_else(|p| p.into_inner()).get(model) {
        if *v == version && s == sandboxes && *took > 5.0 && at.elapsed().as_secs_f64() < 10.0 {
            let mut f = figure.clone();
            f["age_seconds"] = json!((at.elapsed().as_secs_f64() * 10.0).round() / 10.0);
            return f;
        }
    }
    let t = Instant::now();
    let mut figure = make();
    let took = t.elapsed().as_secs_f64() * 1000.0;
    figure["took_ms"] = json!((took * 100.0).round() / 100.0);
    figure["age_seconds"] = json!(0.0);
    last.lock().unwrap_or_else(|p| p.into_inner()).insert(model.to_string(), (Instant::now(), version, sandboxes.to_vec(), took, figure.clone()));
    figure
}

/// The document's and structure history's bytes, counted once for each (model, structure
/// history length, document) and then remembered.
fn documents(model: &str, structure_len: usize, doc: Option<usize>, count: impl FnOnce() -> (usize, usize)) -> (usize, usize) {
    use std::collections::HashMap;
    use std::sync::{Mutex, OnceLock};
    type Seen = HashMap<String, ((usize, Option<usize>), (usize, usize))>;
    static SEEN: OnceLock<Mutex<Seen>> = OnceLock::new();
    let seen = SEEN.get_or_init(Default::default);
    if let Some((key, got)) = seen.lock().unwrap_or_else(|p| p.into_inner()).get(model) {
        if *key == (structure_len, doc) {
            return *got;
        }
    }
    let got = count();
    seen.lock().unwrap_or_else(|p| p.into_inner()).insert(model.to_string(), ((structure_len, doc), got));
    got
}

/// With the count-alloc feature: an allocator (mimalloc, as in a normal build) that counts the bytes held, the measure the
/// figures are checked against (docs/resources-design.md, "Accepted when").
#[cfg(feature = "count-alloc")]
pub struct Counting;

#[cfg(feature = "count-alloc")]
pub static HELD: std::sync::atomic::AtomicIsize = std::sync::atomic::AtomicIsize::new(0);

#[cfg(feature = "count-alloc")]
unsafe impl std::alloc::GlobalAlloc for Counting {
    unsafe fn alloc(&self, l: std::alloc::Layout) -> *mut u8 {
        HELD.fetch_add(l.size() as isize, std::sync::atomic::Ordering::Relaxed);
        mimalloc::MiMalloc.alloc(l)
    }
    unsafe fn dealloc(&self, p: *mut u8, l: std::alloc::Layout) {
        HELD.fetch_sub(l.size() as isize, std::sync::atomic::Ordering::Relaxed);
        mimalloc::MiMalloc.dealloc(p, l)
    }
    unsafe fn alloc_zeroed(&self, l: std::alloc::Layout) -> *mut u8 {
        HELD.fetch_add(l.size() as isize, std::sync::atomic::Ordering::Relaxed);
        mimalloc::MiMalloc.alloc_zeroed(l)
    }
    unsafe fn realloc(&self, p: *mut u8, l: std::alloc::Layout, new: usize) -> *mut u8 {
        HELD.fetch_add(new as isize - l.size() as isize, std::sync::atomic::Ordering::Relaxed);
        mimalloc::MiMalloc.realloc(p, l, new)
    }
}

/// The bytes the counting allocator says are held (None in a normal build).
pub fn heap_bytes() -> Option<i64> {
    #[cfg(feature = "count-alloc")]
    return Some(HELD.load(std::sync::atomic::Ordering::Relaxed) as i64);
    #[cfg(not(feature = "count-alloc"))]
    None
}

/// What an exact decimal holds on the heap: its digits, at least one allocation of 16 bytes
/// when it is not zero.
fn dec_heap(d: &crate::dec::Dec) -> usize {
    let digits = d.coef.bits().div_ceil(64) as usize * 8;
    if digits == 0 { 0 } else { digits.max(16) }
}

fn in_heap(v: Option<&crate::api::In>) -> usize {
    match v {
        Some(crate::api::In::Num(d)) => dec_heap(d),
        _ => 0,
    }
}

/// Spread patterns: per total, its shares (a coordinate and a decimal each), from a sample of totals.
fn patterns_bytes(p: &std::collections::HashMap<crate::api::CellKey, crate::api::Pattern>) -> usize {
    if p.is_empty() {
        return 0;
    }
    let n = p.len();
    let step = n.div_ceil(256).max(1);
    let sample: Vec<_> = p.iter().step_by(step).collect();
    let per: usize = sample.iter().map(|((_, k), v)| {
        k.capacity() * 4 + vec_bytes(&v.shares) + v.shares.iter().map(|(c, d)| c.capacity() * 4 + dec_heap(d)).sum::<usize>()
            + json_bytes(&v.method) + json_bytes(&v.op_id) + v.shape_from.as_ref().map_or(0, json_bytes)
    }).sum();
    std_map_bytes::<crate::api::CellKey, crate::api::Pattern>(p.capacity()) + per * n / sample.len()
}

/// A map of op_id to result: its entries, from a sample of results.
fn sampled_map_bytes(m: &std::collections::HashMap<String, Value>) -> usize {
    if m.is_empty() {
        return 0;
    }
    let step = m.len().div_ceil(64).max(1);
    let sample: Vec<_> = m.iter().step_by(step).collect();
    let per: usize = sample.iter().map(|(k, v)| k.capacity() + json_bytes(v)).sum();
    std_map_bytes::<String, Value>(m.capacity()) + per * m.len() / sample.len()
}
