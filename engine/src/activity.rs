// SPDX-License-Identifier: AGPL-3.0-only
//! Activity (docs/activity-design.md): who changed what, for a model, a cube or a dimension.
//!
//! Each commit records a summary ("about"): who made it (the connection: session, kind, client
//! name and version, or the Explorer), through which call, from which sandbox, and what a revert
//! undid. It is kept with the commit's time in the log and the checkpoint. Cells come from the
//! history the model already keeps; an index of cells changed per version and cube is built the
//! first time Activity is asked for, then kept up to date by each commit. Structure changes come
//! from the structure history. Every list is paged; nothing reads all cells.

use crate::api::{Api, HistEntry, In, V};
use crate::key::Key;
use crate::meta::normalise;
use serde_json::{json, Map, Value};
use std::collections::{BTreeMap, BTreeSet};

/// A page holds at most this many commits or cells.
pub const PAGE_MAX: usize = 200;
/// A row lists at most this many structure changes (the rest are counted).
const OPS_SHOWN: usize = 5;
/// A commit's summary names at most this many of the totals spread in it (the rest are counted).
const SPREAD_KEPT: usize = 20;

/// Per version: per cube, the cells changed (numbers, text).
#[derive(Default, Clone, Debug, PartialEq)]
pub struct Index {
    pub cells: BTreeMap<u64, BTreeMap<usize, (usize, usize)>>,
}

impl Index {
    pub fn add(&mut self, version: u64, cube: usize, text: bool, n: usize) {
        let e = self.cells.entry(version).or_default().entry(cube).or_default();
        if text {
            e.1 += n;
        } else {
            e.0 += n;
        }
    }
}

pub fn is_text(e: &HistEntry) -> bool {
    matches!(e.new, Some(In::Text(_))) || matches!(e.old, Some(V::Text(_)))
}

/// A name in an operation: a string, or an object's "name".
fn name_of(v: &Value) -> Option<&str> {
    v.as_str().or_else(|| v["name"].as_str())
}

/// Long lists (a load adds thousands of elements) cut to their first three, with a count.
fn shorten(mut v: Value) -> Value {
    if let Some(m) = v.as_object_mut() {
        let long: Vec<(String, usize)> = m.iter().filter_map(|(k, x)| x.as_array().filter(|a| a.len() > 5).map(|a| (k.clone(), a.len()))).collect();
        for (k, n) in long {
            m[&k].as_array_mut().unwrap().truncate(3);
            m.insert(format!("{k}_count"), json!(n));
        }
    }
    v
}

impl<K: Key> Api<K> {
    /// The summary of commit `version`, made now: kept, and returned for the commit record.
    /// `sandbox` is (id, name, parent, who opened it) of the sandbox committed, if one was.
    /// `spread` are the totals spread in it (the cells typed at a total level), so Activity and
    /// an undo can show totals, not only the leaves a spread filled.
    pub(crate) fn about_commit(&mut self, version: u64, sandbox: Option<(&str, &str, &str, &Value)>, spread: &[crate::api::CellKey]) -> Value {
        let (by, tool) = crate::sessions::caller();
        let mut a = json!({"by": by, "tool": tool});
        if !spread.is_empty() {
            let mut keys: Vec<&crate::api::CellKey> = spread.iter().collect();
            keys.sort();
            a["spread"] = Value::Array(keys.iter().take(SPREAD_KEPT).map(|(c, coord)| json!({"cube": self.meta.cubes[*c].name, "cell": self.names(*c, coord)})).collect());
            if spread.len() > SPREAD_KEPT {
                a["spread_count"] = json!(spread.len());
            }
        }
        if let Some((id, name, parent, opened_by)) = sandbox {
            a["sandbox"] = json!({"id": id, "name": name});
            // A model admin committing someone else's sandbox: both are recorded.
            let opener = opened_by["principal"].as_str().unwrap_or("");
            let caller = a["by"]["principal"].as_str().unwrap_or("");
            if !opener.is_empty() && !caller.is_empty() && !opener.eq_ignore_ascii_case(caller) {
                a["opened_by"] = opened_by.clone();
            }
            if let Some(r) = parent.strip_prefix("revert of version ") {
                a["reverts"] = json!(r);
            }
            if let Some(r) = parent.strip_prefix("restore of version ") {
                a["restores"] = json!(r);
            }
            if let Some(c) = crate::sessions::creator(&self.meta.name, id) {
                if c["session"] != a["by"]["session"] {
                    a["created_by"] = c;
                }
            }
        }
        self.commit_about.insert(version, a.clone());
        // a server that saves nothing still knows when each commit was made
        self.commit_times.entry(version).or_insert_with(crate::log::now_iso);
        a
    }

    /// A commit's cells, into the index if it is built: (cube, text, count).
    pub(crate) fn index_cells(&mut self, version: u64, cells: impl IntoIterator<Item = (usize, bool, usize)>) {
        if let Some(ix) = self.activity_index.get_mut().unwrap_or_else(|p| p.into_inner()).as_mut() {
            for (c, t, n) in cells {
                ix.add(version, c, t, n);
            }
        }
    }

    /// The index counted from the history and the loads (what the kept index must equal).
    pub fn count_index(&self) -> Index {
        let mut ix = Index::default();
        for (k, list) in self.history.iter() {
            for e in list {
                ix.add(e.version, k.0, is_text(e), 1);
            }
        }
        for &(v, c, t, n) in &self.dropped {
            ix.add(v, c, t, n);
        }
        for l in &self.loads {
            if l.is_history() {
                (0..l.len()).for_each(|i| ix.add(l.version_at(i), l.cube, l.text_at(i), 1));
            } else {
                ix.add(l.version, l.cube, false, l.len());
            }
        }
        ix
    }

    fn with_index<T>(&self, f: impl FnOnce(&Index) -> T) -> T {
        let mut guard = self.activity_index.lock().unwrap_or_else(|p| p.into_inner());
        if guard.is_none() {
            let t = std::time::Instant::now();
            *guard = Some(self.count_index());
            crate::log::event(crate::log::Level::Debug, "activity_index", json!({"model": self.meta.name, "versions": guard.as_ref().unwrap().cells.len(),
                                                                               "ms": (t.elapsed().as_secs_f64() * 1e4).round() / 10.0}));
        }
        f(guard.as_ref().unwrap())
    }

    /// Every name an object of `kind` has had, from its name now back through its renames.
    fn names_over_time(&self, kind: &str, now: &str) -> BTreeSet<String> {
        let mut names = BTreeSet::from([normalise(now)]);
        for h in self.structure_history.iter().rev() {
            if h["op"] == "rename" && h["kind"] == kind && h["to"].as_str().is_some_and(|t| names.contains(&normalise(t))) {
                if let Some(f) = h["from"].as_str() {
                    names.insert(normalise(f));
                }
            }
        }
        names
    }

    /// Activity: commits, newest first, paged; for the model, or one cube or dimension.
    pub fn activity(&self, args: &Value) -> Result<Value, String> {
        let meta = &self.meta;
        let offset = args["offset"].as_u64().unwrap_or(0) as usize;
        let limit = (args["limit"].as_u64().unwrap_or(50) as usize).clamp(1, PAGE_MAX);
        let any = |names: &BTreeSet<String>, v: &Value| name_of(v).is_some_and(|n| names.contains(&normalise(n)));
        // which cubes' cells count, and which structure operations, for the object asked about
        let (object, cubes, touches): (Value, Option<BTreeSet<usize>>, Box<dyn Fn(&Value) -> bool + '_>) =
            if let Some(cube) = args["cube"].as_str().filter(|c| !c.is_empty()) {
                let ci = meta.cubes.iter().position(|c| normalise(&c.name) == normalise(cube)).ok_or_else(|| format!("There is no cube '{cube}'."))?;
                let names = self.names_over_time("cube", &meta.cubes[ci].name);
                (json!({"cube": meta.cubes[ci].name}), Some(BTreeSet::from([ci])),
                 Box::new(move |h: &Value| any(&names, &h["cube"]) || any(&names, &h["target"]["cube"]) || (h["op"] == "rename" && h["kind"] == "cube" && any(&names, &h["to"]))))
            } else if let Some(dim) = args["dimension"].as_str().filter(|d| !d.is_empty()) {
                let d = meta.dimensions.iter().find(|d| normalise(&d.name) == normalise(dim)).ok_or_else(|| format!("There is no dimension '{dim}'."))?;
                let names = self.names_over_time("dimension", &d.name);
                // its attribute values are cells of its attribute cube
                let attrs: BTreeSet<usize> = meta.cubes.iter().enumerate()
                    .filter(|(_, c)| c.kind == "attribute" && c.of.as_deref().is_some_and(|o| names.contains(&normalise(o)))).map(|(i, _)| i).collect();
                (json!({"dimension": d.name}), Some(attrs),
                 Box::new(move |h: &Value| any(&names, &h["dimension"]) || any(&names, &h["target"]["dimension"]) || (h["op"] == "rename" && h["kind"] == "dimension" && any(&names, &h["to"]))))
            } else {
                (json!({"model": meta.name}), None, Box::new(|_: &Value| true))
            };
        let mut ops: BTreeMap<u64, Vec<&Value>> = BTreeMap::new();
        for h in &self.structure_history {
            if let Some(v) = h["version"].as_u64() {
                if touches(h) {
                    ops.entry(v).or_default().push(h);
                }
            }
        }
        let wanted = |v: u64| -> bool {
            let about = self.commit_about.get(&v);
            let field = |path: &[&str]| path.iter().fold(about, |a, k| a.and_then(|a| a.get(*k))).and_then(|x| x.as_str()).unwrap_or("");
            let contains = |hay: &str, needle: &Value| needle.as_str().filter(|n| !n.is_empty()).is_none_or(|n| hay.to_lowercase().contains(&n.to_lowercase()));
            let by = format!("{} {} {}", field(&["by", "principal"]), field(&["by", "client"]), field(&["by", "kind"]));
            let at = self.commit_times.get(&v).map(String::as_str).unwrap_or("");
            contains(&by, &args["by"]) && args["tool"].as_str().filter(|t| !t.is_empty()).is_none_or(|t| field(&["tool"]) == t)
                && contains(field(&["sandbox", "name"]), &args["sandbox"])
                && args["since"].as_str().filter(|s| !s.is_empty()).is_none_or(|s| at >= s)
                && args["until"].as_str().filter(|u| !u.is_empty()).is_none_or(|u| !at.is_empty() && at <= u)
        };
        // Security step 3: a structure change naming an element the caller cannot see is counted, not shown or searched.
        let limited = crate::rights::active();
        let op_hidden = |h: &Value| (limited && crate::rights::label_hidden(meta, &crate::structure::op_label(h))) || crate::rights::private_hidden(h);
        self.with_index(|ix| {
            // words that must all appear in the commit's record: who, call, sandbox, cubes, structure
            let words: Vec<String> = args["text"].as_str().map(|t| t.to_lowercase().split_whitespace().map(String::from).collect()).unwrap_or_default();
            let said = |v: u64| -> bool {
                if words.is_empty() {
                    return true;
                }
                let mut hay = self.commit_about.get(&v).map(|a| a.to_string()).unwrap_or_default();
                for c in ix.cells.get(&v).into_iter().flat_map(|m| m.keys()) {
                    hay.push(' ');
                    hay.push_str(meta.cubes.get(*c).map_or("", |x| x.name.as_str()));
                }
                for h in ops.get(&v).into_iter().flatten().filter(|h| !op_hidden(h)) {
                    hay.push(' ');
                    hay.push_str(&h.to_string());
                }
                let hay = hay.to_lowercase();
                words.iter().all(|w| hay.contains(w.as_str()))
            };
            let versions: Vec<u64> = match &cubes {
                None => (1..=self.version).rev().filter(|&v| wanted(v) && said(v)).collect(),
                Some(cs) => {
                    let mut set: BTreeSet<u64> = ops.keys().copied().collect();
                    set.extend(ix.cells.iter().filter(|(_, m)| m.keys().any(|c| cs.contains(c))).map(|(v, _)| *v));
                    set.into_iter().rev().filter(|&v| wanted(v) && said(v)).collect()
                }
            };
            let rows: Vec<Value> = versions.iter().skip(offset).take(limit).map(|&v| {
                let cells: Vec<Value> = ix.cells.get(&v).into_iter().flatten().filter(|(c, _)| cubes.as_ref().is_none_or(|cs| cs.contains(c)))
                    .map(|(&c, &(n, t))| {
                        let cm = meta.cubes.get(c);
                        json!({"cube": cm.map(|x| x.name.clone()), "cube_index": c, "kind": cm.map(|x| x.kind.clone()),
                               "deleted": cm.is_some_and(|x| x.deleted), "cells": n, "text_cells": t})
                    }).collect();
                let all = ops.get(&v).map(Vec::as_slice).unwrap_or(&[]);
                let these: Vec<&Value> = all.iter().filter(|h| !op_hidden(h)).copied().collect();
                let structure: Vec<Value> = these.iter().take(OPS_SHOWN).map(|h| {
                    let mut l = shorten(crate::structure::op_label(h));
                    l["op"] = h["op"].clone();
                    l
                }).collect();
                let mut row = json!({"version": v, "at": self.commit_times.get(&v), "about": self.commit_about.get(&v),
                                     "cells": cells, "structure": structure});
                if these.len() > OPS_SHOWN {
                    row["structure_count"] = json!(these.len());
                }
                if these.len() < all.len() {
                    row["structure_you_cannot_read"] = json!(all.len() - these.len());
                }
                row
            }).collect();
            let mut out = Map::new();
            out.insert("object".into(), object.clone());
            out.insert("model_version".into(), json!(self.version));
            out.insert("total".into(), json!(versions.len()));
            out.insert("offset".into(), json!(offset));
            out.insert("commits".into(), json!(rows));
            if offset + limit < versions.len() {
                out.insert("next_offset".into(), json!(offset + limit));
            }
            Ok(Value::Object(out))
        })
    }

    /// One commit's cells in one cube, old and new, paged: from its load's file or the history.
    pub fn activity_cells(&self, args: &Value) -> Result<Value, String> {
        let meta = &self.meta;
        let v = args["version"].as_u64().ok_or("Give the commit's version.")?;
        let cube = args["cube"].as_str().unwrap_or("");
        let c = meta.cubes.iter().position(|x| normalise(&x.name) == normalise(cube)).ok_or_else(|| format!("There is no cube '{cube}'."))?;
        let offset = args["offset"].as_u64().unwrap_or(0) as usize;
        let limit = (args["limit"].as_u64().unwrap_or(100) as usize).clamp(1, PAGE_MAX);
        let named = |coord: &[u32]| -> Value {
            let m: Map<String, Value> = meta.cubes[c].dims.iter().zip(coord).map(|(&d, &e)| {
                let dm = &meta.dimensions[d];
                (dm.name.clone(), json!(dm.elements.get(e as usize).map(|x| x.name.as_str()).unwrap_or("?")))
            }).collect();
            Value::Object(m)
        };
        // Security step 3: a cell the caller may not read is counted, never named or valued.
        let limited = crate::rights::active();
        let rights = if limited { self.cube_rights_of(c) } else { None };
        let unread = std::cell::Cell::new(0usize);
        let hidden = |coord: &[u32]| -> bool {
            let h = limited
                && (meta.cubes[c].dims.iter().zip(coord).any(|(&d, &e)| !crate::rights::sees(&meta.dimensions[d], e))
                    || rights.as_ref().is_some_and(|r| r.level(coord) == 0));
            if h {
                unread.set(unread.get() + 1);
            }
            h
        };
        let old = |o: Option<V>| o.map_or(Value::Null, |x| x.to_json());
        let new = |n: Option<&In>| n.map_or(Value::Null, |x| x.to_json());
        let mut total: usize;
        let mut cells = Vec::new();
        if let Some(l) = self.loads.iter().find(|l| !l.is_history() && l.version == v && l.cube == c) {
            total = l.len();
            for i in offset..(offset + limit).min(total) {
                let (o, n) = l.entry(i)?;
                let Some(c) = l.coord(i)? else { continue }; // a later reshape left it nowhere
                if hidden(&c) {
                    continue;
                }
                cells.push(json!({"cell": named(&c), "old": old(o), "new": new(n.as_ref())}));
            }
        } else {
            // A commit's cells: in the history files written at checkpoints, then in memory.
            let filed: Vec<(&crate::loadhist::LoadHist, usize)> = self.loads.iter().filter(|l| l.is_history() && l.cube == c)
                .flat_map(|l| l.at_version(v).into_iter().map(move |i| (l, i))).collect();
            for &(l, i) in filed.iter().skip(offset).take(limit) {
                let (o, n) = l.entry(i)?;
                let Some(c) = l.coord(i)? else { continue }; // a later reshape left it nowhere
                if hidden(&c) {
                    continue;
                }
                cells.push(json!({"cell": named(&c), "old": old(o), "new": new(n.as_ref())}));
            }
            total = filed.len();
            // by cell, as the files hold them
            let mut found: Vec<(&[u32], &crate::api::HistEntry)> = self.history.iter()
                .filter(|(k, _)| k.0 == c)
                .filter_map(|(k, list)| list.iter().find(|e| e.version == v).map(|e| (k.1.as_slice(), e)))
                .collect();
            found.sort_unstable_by(|a, b| a.0.cmp(b.0));
            for (coord, e) in found {
                if total >= offset && cells.len() < limit && !hidden(coord) {
                    cells.push(json!({"cell": named(coord), "old": old(e.old), "new": new(e.new.as_ref())}));
                }
                total += 1;
            }
        }
        let mut out = json!({"version": v, "cube": meta.cubes[c].name, "total": total, "offset": offset, "cells": cells});
        if unread.get() > 0 {
            out["cells_you_cannot_read"] = json!(unread.get());
        }
        if v <= self.history_floor && v > 0 {
            out["note"] = json!(format!("History older than {} days is not kept (up to version {}): this commit's cells are no longer listed; \
                                         activity still counts them.", crate::persist::history_days(), self.history_floor));
        }
        if offset + limit < total {
            out["next_offset"] = json!(offset + limit);
        }
        Ok(out)
    }
}

impl<K: Key> Api<K> {
    /// The activity tool (agents): commits, or with version and cube one commit's cells.
    pub fn activity_tool(&self, args: &Map<String, Value>) -> crate::api::Res<Value> {
        let a = Value::Object(args.clone());
        let got = if a.get("version").is_some_and(|v| !v.is_null()) {
            if a["cube"].as_str().is_none_or(|c| c.is_empty()) {
                return Err(crate::api::api_err("With version, name the cube whose cells you want.", self.meta.cubes.iter().filter(|c| !c.deleted).map(|c| c.name.clone()).collect(),
                                               "activity without version lists the commits and the cubes each changed."));
            }
            self.activity_cells(&a)
        } else {
            self.activity(&a)
        };
        got.map_err(|p| crate::api::api_err(p, vec![], "Name a cube or dimension as describe_model lists them; give version as a number."))
    }
}
