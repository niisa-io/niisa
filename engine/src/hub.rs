// SPDX-License-Identifier: AGPL-3.0-only
//! Several models in one server (stage plan 8a.6b): `niisa serve FOLDER --models` holds every
//! model in a models folder, `niisa serve DIR` one. Every tool takes `model` (by default the only
//! one); `create_model` and `rename_model` work on the folder. Mirrors niisa_ref/mcp_server.py
//! Server._route and its model tools.

use crate::key::Key;
use crate::log;
use crate::meta::normalise;
use crate::server::Server;
use serde_json::{json, Map, Value};
use std::collections::HashMap;
use std::io::{BufRead, Write};
use std::path::{Path, PathBuf};
use std::sync::atomic::Ordering;
use std::time::Instant;

/// One model's server, with the cell keys it needs.
pub enum Slot {
    Narrow(Server<u64>),
    Wide(Server<u128>),
    Gone,
}

impl Slot {
    /// One message in, its answer out, widening the cell keys when a call needs it (8a.5).
    pub fn handle(&mut self, message: &Value) -> Option<Value> {
        match self {
            Slot::Wide(s) => s.handle(message),
            Slot::Narrow(s) => {
                let r = s.handle(message);
                if !s.api.wants_wider.swap(false, Ordering::Relaxed) {
                    return r;
                }
                let Slot::Narrow(narrow) = std::mem::replace(self, Slot::Gone) else { unreachable!() };
                let _accepted = crate::engine::budget::pause(); // the same model at wider keys
                let t = Instant::now();
                let mut wide = narrow.widen::<u128>().unwrap_or_else(|e| {
                    log::event(log::Level::Error, "fatal", json!({"problem": e, "exit_code": 1}));
                    std::process::exit(1)
                });
                log::event(log::Level::Info, "keys_widened", json!({"bits": 128, "seconds": t.elapsed().as_secs_f64()}));
                let r = wide.handle(message);
                *self = Slot::Wide(wide);
                r
            }
            Slot::Gone => unreachable!("the server is put back after widening"),
        }
    }

    /// Crash-only writes: the panic that left this model possibly part changed, if one did.
    pub fn broken(&self) -> Option<String> {
        match self {
            Slot::Narrow(s) => s.is_broken(),
            Slot::Wide(s) => s.is_broken(),
            Slot::Gone => None,
        }
    }

    /// The plain check on this model's live state (docs/plain-check.md; NIISA_AUDIT=1 servers only).
    pub fn audit(&self, sample: usize, seed: u64) -> Value {
        match self {
            Slot::Narrow(s) => crate::plain::audit(&s.api, sample, seed),
            Slot::Wide(s) => crate::plain::audit(&s.api, sample, seed),
            Slot::Gone => json!({"ok": false, "problem": "the model is being opened again"}),
        }
    }

    /// The models its links read, as the links name them.
    pub fn link_models(&self) -> Vec<String> {
        self.with(|m| m.links()).into_iter().map(|l| l.model).collect()
    }

    /// Server::absorb_fresh, for this model.
    pub fn absorb_fresh(&mut self) {
        match self {
            Slot::Narrow(s) => s.api.absorb_fresh(),
            Slot::Wide(s) => s.api.absorb_fresh(),
            Slot::Gone => {}
        }
    }

    /// Server::can_share, for this model.
    pub fn can_share(&self, message: &Value) -> bool {
        match self {
            Slot::Narrow(s) => s.can_share(message),
            Slot::Wide(s) => s.can_share(message),
            Slot::Gone => false,
        }
    }

    /// Server::prepare, for this model.
    pub fn prepare(&self, message: &Value) {
        match self {
            Slot::Narrow(s) => s.prepare(message),
            Slot::Wide(s) => s.prepare(message),
            Slot::Gone => {}
        }
    }

    /// Server::plan_rebuild, for this model.
    pub fn plan_rebuild(&mut self, message: &Value) -> bool {
        match self {
            Slot::Narrow(s) => s.plan_rebuild(message),
            Slot::Wide(s) => s.plan_rebuild(message),
            Slot::Gone => false,
        }
    }

    /// Server::build_planned, for this model.
    pub fn build_planned(&self) {
        match self {
            Slot::Narrow(s) => s.build_planned(),
            Slot::Wide(s) => s.build_planned(),
            Slot::Gone => {}
        }
    }

    fn clear_prepared(&self) {
        match self {
            Slot::Narrow(s) => s.clear_prepared(),
            Slot::Wide(s) => s.clear_prepared(),
            Slot::Gone => {}
        }
    }

    /// Server::handle_read: a read that changes nothing (no widening is ever needed).
    pub fn handle_read(&self, message: &Value) -> Option<Value> {
        match self {
            Slot::Narrow(s) => s.handle_read(message),
            Slot::Wide(s) => s.handle_read(message),
            Slot::Gone => unreachable!("the server is put back after widening"),
        }
    }

    /// 8b.1: commit relink operations (api follow_renames).
    fn follow_renames(&mut self, source: &str, ops: &[Value]) -> Result<Value, Value> {
        match self {
            Slot::Narrow(s) => s.api.follow_renames(source, ops).map_err(|e| e.to_json()),
            Slot::Wide(s) => s.api.follow_renames(source, ops).map_err(|e| e.to_json()),
            Slot::Gone => unreachable!(),
        }
    }

    fn with<T>(&self, f: impl Fn(&dyn ModelInfo) -> T) -> T {
        match self {
            Slot::Narrow(s) => f(s),
            Slot::Wide(s) => f(s),
            Slot::Gone => unreachable!(),
        }
    }

    /// Write a link cube's cells from its source's rows (links.rs fill_link).
    fn fill_link(&mut self, name: &str, rows: Vec<crate::links::Row>) -> crate::api::Res<bool> {
        match self {
            Slot::Narrow(s) => s.api.fill_link(name, rows),
            Slot::Wide(s) => s.api.fill_link(name, rows),
            Slot::Gone => unreachable!(),
        }
    }

    fn fill_link_cells(&mut self, name: &str, cells: Vec<(Vec<u32>, crate::dec::Dec)>) -> crate::api::Res<bool> {
        match self {
            Slot::Narrow(s) => s.api.fill_link_cells(name, cells),
            Slot::Wide(s) => s.api.fill_link_cells(name, cells),
            Slot::Gone => unreachable!(),
        }
    }

    fn checkpoint_adopt(&mut self, dir: &Path, r: Result<Value, String>) {
        match self {
            Slot::Narrow(s) => s.api.checkpoint_adopt(dir, r),
            Slot::Wide(s) => s.api.checkpoint_adopt(dir, r),
            Slot::Gone => unreachable!(),
        }
    }

    fn link_pin(&mut self) -> (u64, u64) {
        match self {
            Slot::Narrow(s) => s.api.link_pin(),
            Slot::Wide(s) => s.api.link_pin(),
            Slot::Gone => unreachable!(),
        }
    }

    fn link_unpin(&mut self, engine: u64, pin: u64) {
        match self {
            Slot::Narrow(s) => s.api.link_unpin(engine, pin),
            Slot::Wide(s) => s.api.link_unpin(engine, pin),
            Slot::Gone => unreachable!(),
        }
    }

    fn set_peers(&mut self, peers: Option<Vec<(String, Option<Value>)>>) {
        match self {
            Slot::Narrow(s) => s.api.peers = peers,
            Slot::Wide(s) => s.api.peers = peers,
            Slot::Gone => unreachable!(),
        }
    }

    fn rename(&mut self, name: &str) {
        match self {
            Slot::Narrow(s) => s.api.rename(name),
            Slot::Wide(s) => s.api.rename(name),
            Slot::Gone => unreachable!(),
        }
    }
}

/// What the listing and the model tools read from a model's server.
trait ModelInfo {
    fn name(&self) -> String;
    fn listing(&self) -> Value;
    fn open_sandboxes(&self) -> Vec<String>;
    /// Api::rights_grid (the Explorer's grid shaded by a role's right).
    fn rights_grid(&self, args: &Map<String, Value>) -> Result<Value, Value>;
    /// The open sandboxes a restart would lose (Api::lost_on_restart).
    fn lost_on_restart(&self) -> Vec<String>;
    /// Api::sandbox_details.
    fn sandbox_details(&self) -> Vec<Value>;
    /// A committed cube's input cells by name, in coordinate order, as write_cells takes them.
    fn inputs(&self, cube: &str) -> Vec<Value> {
        self.leaf_cells(cube, false)
    }
    /// A committed cube's leaf cells with a value: inputs, and with `rules` also the cells rules
    /// calculate (as `niisa dump --rules`), by name in coordinate order.
    fn leaf_cells(&self, cube: &str, rules: bool) -> Vec<Value>;
    /// The committed model as a model directory in `out` (model.json and data/, as `niisa model`
    /// writes it from disk), for a package: each cube's name and how many cells its file holds.
    fn write_model_dir(&self, out: &Path) -> Result<Vec<Value>, String>;
    fn version(&self) -> u64;
    /// Api::checkpoint_beside.
    fn checkpoint_beside(&self, give_way: &dyn Fn() -> bool) -> Option<(std::path::PathBuf, Result<Value, String>)>;
    /// Api::checkpoint_pending.
    fn checkpoint_pending(&self) -> bool;
    /// The newest version that changed something (empty commits skipped): what a link fill depends on.
    fn content_version(&self) -> u64;
    /// The model's links (4b.5).
    fn links(&self) -> Vec<crate::meta::LinkMeta>;
    /// A link's rows read from this model, its source (links.rs link_rows).
    fn link_rows(&self, link: &crate::meta::LinkMeta) -> crate::api::Res<Vec<crate::links::Row>>;
    /// link_rows without the source cells' names (filling a link).
    fn fill_rows(&self, link: &crate::meta::LinkMeta) -> crate::api::Res<Vec<crate::links::Row>>;
    /// A link read through its cache (links.rs link_read; docs/links-incremental.md).
    fn link_read(&self, link: &crate::meta::LinkMeta, def: String, cache: Option<crate::links::LinkCache>)
        -> crate::api::Res<(crate::links::LinkRead, Option<crate::links::LinkCache>)>;
    /// The tools a batch may call (server.rs batch_tools).
    fn batch_tools(&self) -> Vec<String>;
    /// A call's answer and its log record, as the server makes them (server.rs finish): for a
    /// batch run call by call over a socket.
    #[allow(clippy::too_many_arguments)]
    fn finish_call(&self, name: &str, args: &Map<String, Value>, start: Instant, ts: f64, answer: Value, is_error: bool,
                   error: Option<(String, String)>) -> Value;
    /// The reader's link cube cell each key names.
    fn link_cells_of(&self, name: &str, keys: &[Vec<Option<String>>]) -> crate::api::Res<Vec<Option<Vec<u32>>>>;
    /// How many structure changes the model has had that can change what `link` reads from it (a
    /// link cache's definition includes it).
    fn structure_len(&self, link: &crate::meta::LinkMeta) -> usize;
    /// Its engine's number (an engine is rebuilt by structure commits).
    fn engine_id(&self) -> u64;
    /// The source cells behind a link cube cell, from its source's rows (links.rs link_sources).
    fn link_sources(&self, link: &crate::meta::LinkMeta, cell: &Value, rows: &[crate::links::Row]) -> Option<Value>;
    /// One page of a dimension's top elements, or of an element's children (the Explorer's tree).
    fn children(&self, dim: &str, parent: Option<&str>, names: Option<&[Value]>, offset: usize, limit: usize) -> Result<Value, String>;
    /// The Explorer's column filters: the elements whose attributes meet `where` (read_slice's
    /// conditions), in definition order, a page at a time, as children lists them.
    fn filter_elements(&self, dim: &str, spec: &Value, offset: usize, limit: usize) -> Result<Value, Value>;
    /// A subset's members, a page at a time, read from the dimension alone (a dimension no
    /// cube uses yet has subsets too).
    fn subset_elements(&self, dim: &str, subset: &str, offset: usize, limit: usize) -> Result<Value, Value>;
    /// The Explorer's column filter lists: a column's distinct values with how many of the
    /// elements that pass the other filters hold each (Excel's filter list).
    fn column_values(&self, dim: &str, column: &str, spec: &Value, search: &str, limit: usize) -> Result<Value, Value>;
    /// How many cells a cube holds: numeric leaf cells (inputs and rule results) and text cells.
    fn cube_cells(&self, cube: &str) -> Result<Value, String>;
    /// The Explorer's dimension overview: counts by kind and type, hierarchies, what uses it,
    /// and the last committed version that changed its structure.
    fn dim_info(&self, dim: &str) -> Result<Value, String>;
    /// read_cells for the Explorer's grid: each cell's value and kind (input, rule or total).
    fn read_grid(&self, cube: &str, cells: &[Value], locale: Option<&str>) -> Result<Value, String>;
    /// 8b.1: the renames a sandbox holds (its rename operations, without "was").
    fn sandbox_renames(&self, sandbox: &Value) -> Vec<Value>;
    /// The cubes a sandbox writes, whether it changes structure, and who opened it.
    fn sandbox_reach(&self, sandbox: &str) -> Option<(Vec<String>, Vec<Value>, Value)>;
    /// The model's cubes, by name.
    fn cube_names(&self) -> Vec<String>;
    /// The links as the model document declares them.
    fn doc_links(&self) -> Value;
    /// Activity (activity.rs): commits, and one commit's cells.
    fn activity(&self, args: &Value) -> Result<Value, String>;
    fn activity_cells(&self, args: &Value) -> Result<Value, String>;
    /// One commit's summary (who, how, the totals it spread), if kept.
    fn commit_about(&self, version: u64) -> Value;
    /// Names the naming rules (stage plan, Nov 26) refuse for new names, as (problem, fix): for niisa check.
    fn name_problems(&self) -> Vec<(String, String)>;
    /// The model's memory by object (resources.rs).
    fn memory(&self) -> Value;
    /// The committed model document (None for a model without one).
    fn base_doc(&self) -> Option<Value>;
    /// A cube's name and dimensions in order (the Explorer's exports).
    fn cube_dims(&self, cube: &str) -> Result<(String, Vec<String>), String>;
    /// A dimension as rows of element, parent, weight, type: one row per parent link, and one
    /// with no parent for each top element (the Explorer's exports).
    fn dim_rows(&self, dim: &str) -> Result<(String, Vec<[String; 4]>), String>;
}

impl<K: Key> Server<K> {
    /// The Explorer's filters: attribute conditions (`where`), and conditions on the element
    /// name (`element`: {"in": [...]} or {"contains": text}), its type (`type`: a list, "total"
    /// for a consolidated element) and level (`level`: a list). `skip` leaves out one column's
    /// own filter (its filter list shows what the others let through). Elements of the whole
    /// dimension, in definition order.
    fn ui_filtered(&self, dim: &str, spec: &Value, skip: Option<&str>) -> Result<(usize, Vec<u32>), Value> {
        let meta = self.api.base_meta();
        let di = meta.dimensions.iter().position(|d| normalise(&d.name) == normalise(dim))
            .ok_or_else(|| api_error(format!("There is no dimension '{dim}'."), vec![], "Name one of the model's dimensions."))?;
        let d = &meta.dimensions[di];
        let mut ids = d.live();
        if let Some(w) = spec.get("where").filter(|w| !w.is_null()) {
            let mut w = w.clone();
            if let (Some(c), Some(o)) = (skip, w.as_object_mut()) { o.retain(|k, _| normalise(k) != normalise(c)); }
            if w.as_object().is_none_or(|o| !o.is_empty()) {
                let tests = crate::api::parse_where(&d.name, &d.attr_kinds(), &w).map_err(|(p, o, s)| api_error(p, o, &s))?;
                ids = self.api.where_filter(di, &tests, ids, None);
            }
        }
        let list = |key: &str| -> Result<Option<Vec<String>>, Value> {
            match spec.get(key) {
                None | Some(Value::Null) => Ok(None),
                Some(Value::Array(xs)) => Ok(Some(xs.iter().map(|x| normalise(&match x { Value::String(s) => s.clone(), v => v.to_string() })).collect())),
                Some(v) => Err(api_error(format!("'{key}' must be a list, not {}.", crate::write::py_repr(v)), vec![], "Give a list of values.")),
            }
        };
        if skip != Some("@name") {
            match spec.get("element") {
                None | Some(Value::Null) => {}
                Some(c) => {
                    if let Some(t) = c.get("contains").and_then(|t| t.as_str()) {
                        let t = normalise(t);
                        ids.retain(|&e| normalise(&d.elements[e as usize].name).contains(&t));
                    } else if let Some(xs) = c.get("in").and_then(|x| x.as_array()) {
                        let want: std::collections::HashSet<String> = xs.iter().filter_map(|x| x.as_str()).map(normalise).collect();
                        ids.retain(|&e| want.contains(&normalise(&d.elements[e as usize].name)));
                    } else {
                        return Err(api_error(format!("Condition {} on the element is not understood.", crate::write::py_repr(c)), vec!["in".into(), "contains".into()],
                                             r#"Give {"in": ["A", "B"]} or {"contains": "text"}."#));
                    }
                }
            }
        }
        if skip != Some("@type") {
            if let Some(want) = list("type")? {
                ids.retain(|&e| { let el = &d.elements[e as usize]; want.contains(&normalise(type_of(el))) });
            }
        }
        if skip != Some("@level") {
            if let Some(want) = list("level")? {
                let lv = levels_of(d);
                ids.retain(|&e| want.contains(&lv[e as usize].to_string()));
            }
        }
        Ok((di, ids))
    }
}

/// An element's type as the Explorer shows it.
fn type_of(el: &crate::meta::ElemMeta) -> &str {
    el.ntype.as_deref().unwrap_or(if el.children.is_empty() { "number" } else { "total" })
}

/// Every element's level: 0 for a leaf, else one more than its highest child.
fn levels_of(d: &crate::meta::DimMeta) -> Vec<u32> {
    fn level(d: &crate::meta::DimMeta, e: u32, memo: &mut Vec<Option<u32>>) -> u32 {
        if let Some(l) = memo[e as usize] { return l; }
        let l = d.elements[e as usize].children.iter().map(|&(c, _)| level(d, c, memo) + 1).max().unwrap_or(0);
        memo[e as usize] = Some(l);
        l
    }
    let mut memo = vec![None; d.elements.len()];
    (0..d.elements.len() as u32).map(|e| level(d, e, &mut memo)).collect()
}

impl<K: Key> ModelInfo for Server<K> {
    fn activity(&self, args: &Value) -> Result<Value, String> {
        self.api.activity(args)
    }
    fn commit_about(&self, version: u64) -> Value {
        self.api.commit_about.get(&version).cloned().unwrap_or(Value::Null)
    }
    fn activity_cells(&self, args: &Value) -> Result<Value, String> {
        self.api.activity_cells(args)
    }
    fn name(&self) -> String {
        self.api.meta.name.clone()
    }
    fn memory(&self) -> Value {
        // the model's tool descriptions: each model's server keeps its own copy
        let mut v = self.api.memory();
        let tools = self.spec_bytes();
        v["tool_descriptions"] = json!({"bytes": tools, "measured": false});
        for k in ["total_bytes", "estimated_bytes"] {
            v[k] = json!(v[k].as_u64().unwrap_or(0) + tools as u64);
        }
        v
    }
    fn listing(&self) -> Value {
        let live = || self.api.meta.cubes.iter().filter(|c| !c.deleted);
        let cubes = live().filter(|c| c.kind == "model").count();
        let rules: usize = live().filter(|c| c.kind == "model").map(|c| c.rules.len()).sum();
        // the links it reads, each (link cube, source model, source cube); listed() leaves out what the caller may not read
        let links: Vec<Value> = live().filter(|c| c.kind == "link").filter_map(|c| {
            let (m, cube) = c.of.as_deref()?.split_once("::")?;
            Some(json!([c.name, m, cube]))
        }).collect();
        json!({"name": self.api.meta.name, "description": self.api.meta.description, "version": self.api.version,
               "cubes": cubes, "rules": rules, "links": links, "open_sandboxes": self.api.sandboxes.len()})
    }
    fn open_sandboxes(&self) -> Vec<String> {
        self.api.sandboxes.iter().map(|s| s.id.clone()).collect()
    }
    fn rights_grid(&self, args: &Map<String, Value>) -> Result<Value, Value> {
        self.api.rights_grid(args).map_err(|e| e.to_json())
    }
    fn lost_on_restart(&self) -> Vec<String> {
        self.api.sandboxes.iter().filter(|s| self.api.lost_on_restart(s)).map(|s| s.id.clone()).collect()
    }
    fn sandbox_details(&self) -> Vec<Value> {
        self.api.sandbox_details()
    }
    fn version(&self) -> u64 {
        self.api.version
    }
    fn checkpoint_beside(&self, give_way: &dyn Fn() -> bool) -> Option<(std::path::PathBuf, Result<Value, String>)> {
        self.api.checkpoint_beside(give_way)
    }
    fn checkpoint_pending(&self) -> bool {
        self.api.checkpoint_pending()
    }
    fn content_version(&self) -> u64 {
        let mut v = self.api.version;
        while v > 0 && self.api.empty_versions.contains(&v) {
            v -= 1;
        }
        v
    }
    fn links(&self) -> Vec<crate::meta::LinkMeta> {
        self.api.base_meta().links.clone()
    }
    fn link_rows(&self, link: &crate::meta::LinkMeta) -> crate::api::Res<Vec<crate::links::Row>> {
        self.api.link_rows(link)
    }
    fn fill_rows(&self, link: &crate::meta::LinkMeta) -> crate::api::Res<Vec<crate::links::Row>> {
        self.api.link_rows_with(link, false)
    }
    fn link_read(&self, link: &crate::meta::LinkMeta, def: String, cache: Option<crate::links::LinkCache>)
        -> crate::api::Res<(crate::links::LinkRead, Option<crate::links::LinkCache>)> {
        self.api.link_read(link, def, cache)
    }
    fn link_cells_of(&self, name: &str, keys: &[Vec<Option<String>>]) -> crate::api::Res<Vec<Option<Vec<u32>>>> {
        self.api.link_cells_of(name, keys)
    }
    fn batch_tools(&self) -> Vec<String> {
        Server::batch_tools(self)
    }
    fn finish_call(&self, name: &str, args: &Map<String, Value>, start: Instant, ts: f64, answer: Value, is_error: bool,
                   error: Option<(String, String)>) -> Value {
        self.finish(name, args, start, ts, answer, is_error, error)
    }
    fn structure_len(&self, link: &crate::meta::LinkMeta) -> usize {
        // Dec 9: labels (descriptions, reorders) change no link's cells: a link's cache keeps its
        // reads across them (a reorder's commit read every link from the sales model in full
        // again, 11.5 s at full size).
        // Dec 10: nor does an element rename in a dimension the link sums over or maps through an
        // attribute: its rows are keyed by names only where it maps a dimension as it is, or pins
        // it (a customer renamed read finance's Sales by CC in full again, 11 to 13 s).
        let by_name = |dim: &Value| {
            let d = normalise(dim.as_str().unwrap_or_default());
            link.pins.keys().any(|k| normalise(k) == d) || link.map.values().any(|v| match v {
                Value::String(x) => normalise(x) == d,
                Value::Object(m) => m.get("dimension").and_then(|x| x.as_str()).is_some_and(|x| normalise(x) == d)
                    && m.get("attribute").is_none_or(|a| a.is_null()),
                _ => true,
            })
        };
        self.api.structure_history.iter()
            .filter(|h| !crate::structure::is_label_op(h) && !(crate::structure::is_name_label(h) && !by_name(&h["dimension"])))
            .count()
    }
    fn engine_id(&self) -> u64 {
        self.api.engine.id
    }
    fn link_sources(&self, link: &crate::meta::LinkMeta, cell: &Value, rows: &[crate::links::Row]) -> Option<Value> {
        self.api.link_sources(link, cell, rows)
    }
    fn read_grid(&self, cube: &str, cells: &[Value], locale: Option<&str>) -> Result<Value, String> {
        let a = &self.api;
        let c = a.cube(&json!(cube)).map_err(|e| e.problem)?;
        let model = a.model();
        let parsed: Vec<_> = cells.iter().map(|cell| a.coord(c, cell)).collect();
        // The totals of a grid are summed together (one leaf scan, not one per total).
        let good: Vec<Vec<u32>> = parsed.iter().filter_map(|r| r.as_ref().ok().cloned()).collect();
        let mut values = a.values(None, c, &good).into_iter();
        let out: Vec<Value> = parsed.into_iter().map(|r| match r {
            Ok(k) => {
                let leaf = model.is_leaf_coord(c, &k);
                // A rule that stets calculates the cell unless it stets there (then it is an input).
                let calculated = model.winning(c, &k, leaf).is_some_and(|ri| !a.engine.stets(None, c, ri, &k, leaf));
                let kind = if calculated { "rule" } else if leaf { "input" } else { "total" };
                let v = values.next().unwrap();
                let mut cell = json!({"value": crate::api::out(v), "kind": kind});
                if let Some(t) = locale.and_then(|l| a.display(c, &k, v, l)) {
                    cell["text"] = json!(t);
                }
                cell
            }
            Err(e) => json!({"value": null, "kind": "error", "problem": e.problem}),
        }).collect();
        Ok(json!({"cells": out}))
    }
    fn sandbox_reach(&self, sandbox: &str) -> Option<(Vec<String>, Vec<Value>, Value)> {
        self.api.sandbox_reach(sandbox)
    }
    fn cube_names(&self) -> Vec<String> {
        self.api.cube_names()
    }
    fn sandbox_renames(&self, sandbox: &Value) -> Vec<Value> {
        let Ok(si) = self.api.sandbox_index(sandbox.as_str().unwrap_or_default()) else { return Vec::new() };
        self.api.sandboxes[si].structure.iter().filter(|op| op["op"] == "rename").map(|op| {
            let mut op = op.clone();
            if let Some(m) = op.as_object_mut() {
                m.shift_remove("was");
            }
            op
        }).collect()
    }
    fn name_problems(&self) -> Vec<(String, String)> {
        crate::structure::model_names(self.api.base_meta()).into_iter()
            .filter_map(|(what, owner, name)| crate::structure::name_problem(what, &owner, &name)).collect()
    }
    fn doc_links(&self) -> Value {
        self.api.source.as_ref().map(|d| d["links"].clone()).unwrap_or(Value::Null)
    }
    fn base_doc(&self) -> Option<Value> {
        self.api.source.clone()
    }
    fn cube_dims(&self, cube: &str) -> Result<(String, Vec<String>), String> {
        let a = &self.api;
        let c = a.cube(&json!(cube)).map_err(|e| e.problem)?;
        let cm = &a.meta.cubes[c];
        Ok((cm.name.clone(), cm.dims.iter().map(|&d| a.meta.dimensions[d].name.clone()).collect()))
    }
    fn dim_rows(&self, dim: &str) -> Result<(String, Vec<[String; 4]>), String> {
        let meta = self.api.base_meta();
        let d = meta.dimensions.iter().find(|d| normalise(&d.name) == normalise(dim)).ok_or_else(|| format!("There is no dimension '{dim}'."))?;
        let ty = |e: &crate::meta::ElemMeta| e.ntype.clone().unwrap_or_else(|| if e.children.is_empty() { "numeric".into() } else { "total".into() });
        let mut rows = Vec::new();
        for el in d.elements.iter().filter(|e| !e.deleted) {
            if el.parents.is_empty() {
                rows.push([el.name.clone(), String::new(), String::new(), ty(el)]);
            }
            for &(c, w) in &el.children {
                let ch = &d.elements[c as usize];
                rows.push([ch.name.clone(), el.name.clone(), crate::meta::weight_json(w).to_string().trim_matches('"').to_string(), ty(ch)]);
            }
        }
        Ok((d.name.clone(), rows))
    }
    fn dim_info(&self, dim: &str) -> Result<Value, String> {
        let a = &self.api;
        let meta = a.base_meta();
        let di = meta.dimensions.iter().position(|d| normalise(&d.name) == normalise(dim) && !d.deleted).ok_or_else(|| format!("There is no dimension '{dim}'."))?;
        let d = &meta.dimensions[di];
        let live: Vec<u32> = d.live();
        let el = |e: u32| &d.elements[e as usize];
        let leaves = live.iter().filter(|&&e| el(e).children.is_empty()).count();
        let mut types: std::collections::BTreeMap<String, usize> = Default::default();
        for &e in &live {
            let t = match &el(e).ntype {
                Some(t) if t.starts_with("text") => "text".to_string(),
                Some(t) => t.split('(').next().unwrap_or(t).to_string(),
                None => "untyped".to_string(),
            };
            *types.entry(t).or_default() += 1;
        }
        let standalone = live.iter().filter(|&&e| el(e).children.is_empty() && el(e).parents.is_empty()).count();
        let roots = d.roots().len();
        let hierarchies: Vec<Value> = d.hierarchies.iter().map(|(h, r)| {
            let under = d.descendants(*r).len();
            json!({"name": h, "top": el(*r).name, "elements": under})
        }).collect();
        let aliases = live.iter().filter(|&&e| !el(e).aliases.is_empty()).count();
        let cubes: Vec<String> = meta.cubes.iter().filter(|c| c.dims.contains(&di) && !c.deleted && c.kind != "input").map(|c| c.name.clone()).collect();
        let own_subsets = d.subsets.iter().filter(|s| !s.name.starts_with("#_")).count();
        let touches = |h: &Value| {
            let same = |v: &Value| v.as_str().is_some_and(|n| normalise(n) == normalise(&d.name));
            same(&h["dimension"]) || same(&h["target"]["dimension"]) || (h["op"] == "rename" && h["kind"] == "dimension" && same(&h["to"]))
        };
        // Long lists (a load adds thousands of elements) are cut to their first few and counted.
        let shorten = |mut v: Value| {
            if let Some(m) = v.as_object_mut() {
                let long: Vec<(String, usize)> = m.iter().filter_map(|(k, x)| x.as_array().filter(|a| a.len() > 5).map(|a| (k.clone(), a.len()))).collect();
                for (k, n) in long {
                    m[&k].as_array_mut().unwrap().truncate(3);
                    m.insert(format!("{k}_count"), json!(n));
                }
            }
            v
        };
        let last = a.structure_history.iter().rev().find(|h| touches(h))
            .map(|h| json!({"version": h["version"], "change": shorten(crate::structure::op_label(h)), "op": h["op"],
                         "at": h["version"].as_u64().and_then(|v| a.commit_times.get(&v))}));
        Ok(json!({"dimension": d.name, "description": d.description, "elements": live.len(), "leaves": leaves, "consolidated": live.len() - leaves, "types": types,
                  "hierarchies": hierarchies, "roots": roots, "standalone": standalone, "depth": d.depth(), "default": crate::api::Api::<K>::default_name(d),
                  "attributes": d.attributes.len(), "aliases": aliases, "subsets": own_subsets, "deleted_elements": d.elements.len() - live.len(),
                  "cubes": cubes, "model_version": a.version, "last_structure_change": last}))
    }
    fn filter_elements(&self, dim: &str, spec: &Value, offset: usize, limit: usize) -> Result<Value, Value> {
        let (di, ids) = self.ui_filtered(dim, spec, None)?;
        let d = &self.api.base_meta().dimensions[di];
        let names: Vec<Value> = ids.iter().skip(offset).take(limit).map(|&e| json!(d.elements[e as usize].name)).collect();
        let mut page = self.children(dim, None, Some(&names), 0, limit.max(1)).map_err(|p| api_error(p, vec![], "Name a dimension."))?;
        page["total"] = json!(ids.len());
        page["offset"] = json!(offset);
        Ok(page)
    }
    fn subset_elements(&self, dim: &str, subset: &str, offset: usize, limit: usize) -> Result<Value, Value> {
        let meta = self.api.base_meta();
        let di = meta.dimensions.iter().position(|d| normalise(&d.name) == normalise(dim))
            .ok_or_else(|| api_error(format!("There is no dimension '{dim}'."), vec![], "Name one of the model's dimensions."))?;
        let d = &meta.dimensions[di];
        let s = self.api.find_subset_in(di, &json!(subset), self.api.subset_pool(None, di)).map_err(|e| e.to_json())?;
        let ids = self.api.subset_members(di, s, None).map_err(|e| e.to_json())?;
        let names: Vec<Value> = ids.iter().skip(offset).take(limit).map(|&e| json!(d.elements[e as usize].name)).collect();
        let mut page = self.children(dim, None, Some(&names), 0, limit.max(1)).map_err(|p| api_error(p, vec![], "Name a dimension."))?;
        page["total"] = json!(ids.len());
        page["offset"] = json!(offset);
        page["subset"] = json!(s.name);
        Ok(page)
    }
    fn column_values(&self, dim: &str, column: &str, spec: &Value, search: &str, limit: usize) -> Result<Value, Value> {
        let (di, ids) = self.ui_filtered(dim, spec, Some(column))?;
        let meta = self.api.base_meta();
        let d = &meta.dimensions[di];
        let attr = if column.starts_with('@') { None } else {
            Some(d.attr_kinds().iter().position(|a| normalise(&a.0) == normalise(column))
                .ok_or_else(|| api_error(format!("Dimension '{}' has no attribute '{column}'.", d.name), d.attr_kinds().into_iter().map(|a| a.0).collect(), "Name one of its attributes."))?)
        };
        if attr.is_none() && !["@name", "@type", "@level"].contains(&column) {
            return Err(api_error(format!("'{column}' is not a column."), vec!["@name".into(), "@type".into(), "@level".into()], "Name an attribute or @name, @type, @level."));
        }
        let ac = attr.map(|_| self.api.attribute_cube(di));
        let levels = if column == "@level" { Some(levels_of(d)) } else { None };
        // value as the grid shows it (None for empty), grouped by its normalised text
        let mut groups: HashMap<String, (Value, usize)> = HashMap::new();
        let mut order: Vec<String> = Vec::new();
        let mut blanks = 0usize;
        for &e in &ids {
            let el = &d.elements[e as usize];
            let v: Value = match (column, attr) {
                ("@name", _) => json!(el.name),
                ("@type", _) => json!(type_of(el)),
                ("@level", _) => json!(levels.as_ref().unwrap()[e as usize]),
                (_, Some(aid)) => crate::api::out(self.api.value(None, ac.unwrap(), &[e, aid as u32])),
                _ => Value::Null,
            };
            let text = match &v { Value::Null => String::new(), Value::String(s) => s.clone(), x => x.to_string() };
            if text.is_empty() { blanks += 1; continue; }
            let key = normalise(&text);
            if !search.is_empty() && !key.contains(&normalise(search)) { continue; }
            match groups.get_mut(&key) {
                Some(g) => g.1 += 1,
                None => { order.push(key.clone()); groups.insert(key, (v, 1)); }
            }
        }
        // names keep the dimension's order; other columns sort, numbers as numbers
        if column != "@name" {
            let num = |v: &Value| v.as_f64().or_else(|| v.as_str().and_then(|s| s.parse::<f64>().ok()));
            order.sort_by(|a, b| match (num(&groups[a].0), num(&groups[b].0)) {
                (Some(x), Some(y)) => x.partial_cmp(&y).unwrap_or(std::cmp::Ordering::Equal),
                _ => a.cmp(b),
            });
        }
        let distinct = order.len();
        let values: Vec<Value> = order.iter().take(limit).map(|k| json!({"value": groups[k].0, "count": groups[k].1})).collect();
        Ok(json!({"dimension": d.name, "column": column, "values": values, "distinct": distinct, "blanks": blanks, "elements": ids.len()}))
    }
    fn cube_cells(&self, cube: &str) -> Result<Value, String> {
        let c = self.api.cube(&json!(cube)).map_err(|e| e.problem)?;
        Ok(json!({"cube": self.api.meta.cubes[c].name, "leaf_cells": self.api.engine.cubes[c].leaf.len(), "text_cells": self.api.text.cells(None, c).len()}))
    }
    fn children(&self, dim: &str, parent: Option<&str>, names: Option<&[Value]>, offset: usize, limit: usize) -> Result<Value, String> {
        let meta = self.api.base_meta();
        let d = meta.dimensions.iter().find(|d| normalise(&d.name) == normalise(dim)).ok_or_else(|| format!("There is no dimension '{dim}'."))?;
        let ids: Vec<(u32, Option<crate::num::Q>)> = match (parent, names) {
            // given elements (names not in the dimension are left out), in the order given
            (_, Some(names)) => names.iter().filter_map(|n| n.as_str().and_then(|n| d.find(n))).map(|e| (e, None)).collect(),
            // every element without a parent, totals and standalone leaves alike, in definition order
            (None, None) => d.live().into_iter().filter(|&e| d.elements[e as usize].parents.is_empty()).map(|e| (e, None)).collect(),
            (Some(p), None) => {
                let e = d.find(p).ok_or_else(|| format!("'{p}' is not an element of dimension '{}'.", d.name))?;
                d.elements[e as usize].children.iter().map(|&(c, w)| (c, Some(w))).collect()
            }
        };
        // level: 0 for a leaf, else one more than its highest child (as in subsets and rules)
        fn level(d: &crate::meta::DimMeta, e: u32, memo: &mut HashMap<u32, u32>) -> u32 {
            if let Some(&l) = memo.get(&e) { return l; }
            let kids: Vec<u32> = d.elements[e as usize].children.iter().map(|&(c, _)| c).collect();
            let l = kids.into_iter().map(|c| level(d, c, memo) + 1).max().unwrap_or(0);
            memo.insert(e, l);
            l
        }
        let mut memo = HashMap::new();
        let items: Vec<Value> = ids.iter().skip(offset).take(limit).map(|&(e, w)| {
            let el = &d.elements[e as usize];
            json!({"name": el.name, "children": el.children.len(), "type": el.ntype, "level": level(d, e, &mut memo), "weight": w.map(crate::meta::weight_json)})
        }).collect();
        Ok(json!({"dimension": d.name, "parent": parent, "total": ids.len(), "offset": offset, "elements": items}))
    }
    fn write_model_dir(&self, out: &Path) -> Result<Vec<Value>, String> {
        let a = &self.api;
        let mut doc = a.source.clone().ok_or("This model has no model document (it was compiled before niisa kept one); compile it again with niisa compile.")?;
        crate::document::strip_attribute_values(&mut doc);
        let model = a.model();
        std::fs::create_dir_all(out.join("data")).map_err(|e| e.to_string())?;
        let mut cubes = Vec::new();
        for (ci, cube) in model.cubes.iter().enumerate() {
            // Every cell an input can be: leaves, and in an attribute cube every element (document.rs write_model).
            let keep: Vec<Vec<bool>> = (0..model.ndims(ci))
                .map(|p| if cube.attribute { vec![true; model.dim(ci, p).n()] } else { model.dim(ci, p).is_leaf.clone() })
                .collect();
            let mut cells: Vec<(Vec<u32>, i64)> = a.engine.cells_where(None, ci, &keep)?.into_iter()
                .filter(|(k, v)| *v != 0 && model.winning(ci, k, true).is_none()).collect();
            cells.sort();
            let kept = |k: &[u32]| k.iter().enumerate().all(|(p, &e)| keep[p].get(e as usize).copied().unwrap_or(false));
            let texts: std::collections::BTreeMap<Vec<u32>, String> = a.text.cells(None, ci).into_iter()
                .filter(|(k, _)| kept(k)).map(|(k, id)| (k, crate::text::get(id).to_string())).collect();
            let path = if cube.attribute {
                out.join("data").join(format!("{}.attributes.csv", model.dims[cube.dims[0]].name))
            } else {
                out.join("data").join(format!("{}.csv", cube.name))
            };
            let n = crate::load::write_csv(&path, model, ci, &cells, &texts, false, &|_| true)?;
            if cube.attribute {
                // The attributes file names its columns element, attribute, value.
                let body = std::fs::read_to_string(&path).map_err(|e| e.to_string())?;
                let rest = body.split_once('\n').map_or("", |(_, r)| r);
                std::fs::write(&path, format!("element,attribute,value\n{rest}")).map_err(|e| e.to_string())?;
            }
            cubes.push(json!({"cube": cube.name, "cells": n}));
        }
        std::fs::write(out.join("model.json"), serde_json::to_string_pretty(&doc).unwrap() + "\n").map_err(|e| e.to_string())?;
        Ok(cubes)
    }
    fn leaf_cells(&self, cube: &str, rules: bool) -> Vec<Value> {
        let a = &self.api;
        let Ok(c) = a.cube(&json!(cube)) else { return Vec::new() };
        let model = a.model();
        let keep: Vec<Vec<bool>> = a.meta.cubes[c].dims.iter().map(|&d| vec![true; a.meta.dimensions[d].elements.len()]).collect();
        let mut coords: Vec<Vec<u32>> = a.engine.cells_where(None, c, &keep).unwrap_or_default().into_iter()
            .map(|(k, _)| k).filter(|k| rules || model.winning(c, k, true).is_none()).collect();
        coords.extend(a.text.cells(None, c).into_iter().map(|(k, _)| k));
        coords.sort();
        coords.dedup();
        coords.into_iter().filter_map(|k| {
            let v = a.value(None, c, &k);
            v.is_some().then(|| json!({"cell": a.names(c, &k), "value": crate::api::out(v)}))
        }).collect()
    }
}

/// How the server was started: safe mode, and which models to open (`--only`, `--skip`).
#[derive(Clone, Default)]
pub struct Opts {
    pub safe: bool,
    pub only: Vec<String>,
    pub skip: Vec<String>,
}

/// Security step 5c: a link cube's definition, to a reader of its target alone.
const LINK_HIDDEN: &str = "Filled by a link from a cube you cannot read; its definition is not shown.";

/// What describe_model says of a safe-mode server.
const SAFE_NOTE: &str = "every model is read only, links between models are not filled (link cubes show their last filled values, which may be older than their sources), and writes are refused until the server is restarted normally";

/// The tools a safe-mode server answers: reads only (export as text, not to a file).
const SAFE_TOOLS: [&str; 12] = ["guide", "describe_model", "search_elements", "list_functions", "read_slice", "read_cells", "explain_cell", "drill_through",
                                 "export", "batch", "server_log", "activity"];

/// A model in the folder that is not served: its name, folder and why.
#[derive(Clone)]
struct Unavailable {
    name: String,
    dir: PathBuf,
    problem: String,
    /// Left out on purpose (--only, --skip), not broken.
    skipped: bool,
    /// Being opened now, beside the models already served (opening.rs).
    opening: bool,
}

impl Unavailable {
    fn state(&self) -> &'static str {
        if self.opening { "opening" } else if self.skipped { "left out" } else { "down" }
    }
}

/// A model folder's name as its model calls itself (the compiled api.json), else the folder's.
fn model_name_in(engine: &Path) -> String {
    std::fs::read_to_string(engine.join("api.json")).ok().and_then(|t| serde_json::from_str::<Value>(&t).ok())
        .and_then(|v| v["name"].as_str().map(String::from))
        .unwrap_or_else(|| engine.parent().and_then(|p| p.file_name()).map(|n| n.to_string_lossy().into_owned()).unwrap_or_default())
}

/// A model whose files take more than this is opened again beside the others after a failed
/// call, not while they wait (NIISA_REOPEN_INLINE_MB; 50).
fn reopen_inline_bytes() -> u64 {
    std::env::var("NIISA_REOPEN_INLINE_MB").ok().and_then(|v| v.parse::<u64>().ok()).unwrap_or(50) << 20
}

/// What an opening model says until it is open.
const OPENING: &str = "niisa is opening it: reading its data and recalculating its rules";

/// Open a model; a panic while opening it is its problem, not the server's.
pub fn open_caught(dir: &Path, durable: bool) -> Result<Slot, String> {
    std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| crate::open_model(dir, durable)))
        .unwrap_or_else(|p| Err(format!("opening it failed inside niisa (a bug): {}", crate::server::panic_message(p.as_ref()))))
}

fn log_unavailable(name: &str, dir: &Path, problem: &str, t: Instant) {
    eprintln!("error: model '{name}' could not be opened, and is not served: {problem}");
    log::event(log::Level::Error, "model_unavailable", json!({"model": name, "dir": dir.display().to_string(), "problem": problem,
                                                               "seconds": t.elapsed().as_secs_f64()}));
}

/// Whether the model in `dir`, which is not served now, may have a link that reads `model`: its
/// files name it as a link's model (in its document, or in a structure change since). Read as
/// text, so a damaged file counts too.
fn may_read(dir: &Path, model: &str) -> bool {
    let quoted = json!(model).to_string().to_lowercase();
    let looks = [format!("\"model\":{quoted}"), format!("\"model\": {quoted}")];
    [dir.join("source.json"), dir.join("state.json"), dir.join("commits.log")].iter().any(|p| {
        std::fs::read(p).is_ok_and(|b| {
            let text = String::from_utf8_lossy(&b).to_lowercase();
            looks.iter().any(|l| text.contains(l.as_str()))
        })
    })
}

pub struct Hub {
    /// Each model with the directory it was opened from (its engine directory).
    models: Vec<(Slot, PathBuf)>,
    /// Models the folder holds that could not be opened, or were left out.
    unavailable: Vec<Unavailable>,
    opts: Opts,
    /// The models folder (`--models`): create_model adds models to it.
    folder: Option<PathBuf>,
    durable: bool,
    spec: Value,
    /// (reading model, link) -> the (reader, source) versions it was last filled at (4b.5).
    filled: std::collections::HashMap<(usize, String), (u64, u64, u64)>,
    /// Per model: how many link fills changed its cells (a source changed without a new version).
    fill_gen: std::collections::HashMap<usize, u64>,
    /// (reading model, link) by name -> what the link keeps between fills to update itself from
    /// what changed (docs/links-incremental.md). A Mutex: fills read beside readers (step B).
    link_caches: std::sync::Mutex<std::collections::HashMap<(String, String), crate::links::LinkCache>>,
    /// 8b: models delete_model moved to the trash and kept open (memory-only servers; a saving
    /// server moves the folder to .trash instead).
    trash: Vec<(String, Slot, PathBuf)>,
    /// Models just opened whose links are being filled (opening.rs): not served until they are.
    filling: std::collections::HashSet<PathBuf>,
    /// Where models to open go, when they are opened beside the ones served (opening.rs).
    opener: Option<std::sync::mpsc::Sender<PathBuf>>,
    /// Why links were last not filled, so that one problem is logged once.
    fill_problem: std::sync::Mutex<Option<String>>,
    /// Milestone 10 step 2: the models folder's access store (none: nothing is checked).
    access: crate::access::Watch,
}

fn tool_error(v: Value, is_error: bool) -> Value {
    json!({"content": [{"type": "text", "text": v.to_string()}], "isError": is_error})
}

fn api_error(problem: String, options: Vec<String>, suggestion: &str) -> Value {
    json!({"error": "ApiError", "problem": problem, "valid_options": options, "suggestion": suggestion})
}

/// copy_to_model copies at most this many cells.
const COPY_CELLS: usize = 200_000;

fn strings(v: &Value) -> Vec<String> {
    v.as_array().map(|a| a.iter().map(|x| x.as_str().map_or_else(|| x.to_string(), String::from)).collect()).unwrap_or_default()
}

/// mcp_server.py _cubes_read: the cube names a subset definition reads (any "cube" key, at any depth).
fn cubes_read(spec: &Value, out: &mut Vec<String>) {
    match spec {
        Value::Object(m) => {
            if let Some(Value::String(c)) = m.get("cube") {
                out.push(c.clone());
            }
            m.values().for_each(|v| cubes_read(v, out));
        }
        Value::Array(a) => a.iter().for_each(|v| cubes_read(v, out)),
        _ => {}
    }
}

/// mcp_server.py MODEL_NAME: 1 to 64 letters, digits, spaces, '.', '-' or '_', starting with a
/// letter or digit and not ending with a space or '.'.
fn good_name(name: &str) -> bool {
    let ok = |c: char| c.is_ascii_alphanumeric() || " ._-".contains(c);
    let mut chars = name.chars();
    chars.next().is_some_and(|c| c.is_ascii_alphanumeric())
        && name.chars().count() <= 64
        && name.chars().all(ok)
        && !name.ends_with(' ')
        && !name.ends_with('.')
}

impl Hub {
    /// One model (`niisa serve DIR`).
    pub fn single(slot: Slot, dir: PathBuf, durable: bool) -> Hub {
        let mut hub = Hub { models: vec![(slot, dir)], unavailable: Vec::new(), opts: Opts::default(), folder: None, durable, spec: serde_json::from_str(crate::server::TOOLS_JSON).expect("tools.json"),
                            filled: Default::default(), fill_gen: Default::default(), link_caches: Default::default(), trash: Vec::new(), filling: Default::default(), opener: None, fill_problem: Default::default(), access: crate::access::Watch::new(None) };
        hub.after_call();
        hub
    }

    /// The models of a folder to open (name, engine directory), in name order, and those `opts` leaves out.
    #[allow(clippy::type_complexity)]
    fn folder_models(folder: &Path, durable: bool, opts: &Opts) -> Result<(Vec<(String, PathBuf)>, Vec<Unavailable>), String> {
        let mut dirs: Vec<PathBuf> = std::fs::read_dir(folder)
            .map_err(|e| format!("{}: {e}", folder.display()))?
            .filter_map(|e| e.ok().map(|e| e.path()))
            .filter(|p| p.join("engine").join("api.json").exists())
            .filter(|p| !p.file_name().is_some_and(|n| n.to_string_lossy().starts_with('.'))) // one being made (.import-PID)
            .collect();
        dirs.sort();
        if durable && !opts.safe {
            crate::persist::remove_unfinished(folder);
        }
        for d in dirs.iter().filter(|_| durable && !opts.safe) {
            if let Err(e) = crate::persist::finish_rename(&d.join("engine")) {
                eprintln!("niisa: {e}"); // opening it says so again, for this model alone
            }
        }
        let named = |list: &[String], name: &str, dir: &Path| list.iter().any(|x| {
            normalise(x) == normalise(name) || dir.file_name().is_some_and(|f| normalise(&f.to_string_lossy()) == normalise(x))
        });
        let mut unavailable = Vec::new();
        let mut opening = Vec::new();
        for d in dirs {
            let engine = d.join("engine");
            let name = model_name_in(&engine);
            if (!opts.only.is_empty() && !named(&opts.only, &name, &d)) || named(&opts.skip, &name, &d) {
                let why = if named(&opts.skip, &name, &d) { "left out: the server was started with --skip" } else { "left out: the server was started with --only" };
                log::event(log::Level::Info, "model_left_out", json!({"model": name, "dir": engine.display().to_string(), "why": why}));
                unavailable.push(Unavailable { name, dir: engine, problem: why.to_string(), skipped: true, opening: false });
                continue;
            }
            opening.push((name, engine));
        }
        Ok((opening, unavailable))
    }

    /// Dec 20 (docs/running.md): a models folder's hub before any model is
    /// open, each listed as opening, and the models to open (opening.rs opens them).
    pub fn folder_opening(folder: &Path, durable: bool, opts: Opts) -> Result<(Hub, Vec<(String, PathBuf)>), String> {
        let (opening, mut unavailable) = Hub::folder_models(folder, durable, &opts)?;
        unavailable.extend(opening.iter().map(|(name, dir)| Unavailable { name: name.clone(), dir: dir.clone(), problem: OPENING.into(), skipped: false, opening: true }));
        crate::opening::set_opening(!opening.is_empty());
        let safe = opts.safe;
        let hub = Hub { models: Vec::new(), unavailable, opts, folder: Some(folder.to_path_buf()), durable: durable && !safe,
                        spec: serde_json::from_str(crate::server::TOOLS_JSON).expect("tools.json"),
                        filled: Default::default(), fill_gen: Default::default(), link_caches: Default::default(), trash: Vec::new(),
                        filling: Default::default(), opener: None, fill_problem: Default::default(), access: crate::access::Watch::new(Some(folder)) };
        Ok((hub, opening))
    }

    /// Every model in a models folder (each subfolder with an engine directory, in name order),
    /// started as `opts` says. A model that cannot be opened (or panics opening) is
    /// set aside, logged and listed as unavailable; the others are served. In safe mode every
    /// model is opened read only (nothing is written to its folder) and links are not filled.
    pub fn folder_with(folder: &Path, durable: bool, opts: Opts) -> Result<Hub, String> {
        let (opening, mut unavailable) = Hub::folder_models(folder, durable, &opts)?;
        let mut models = Vec::new();
        // Dec 8: the start, step by step, for Niisa Control's progress bar (startup.rs)
        let mut progress = crate::startup::Progress::begin(folder, &opening, !opts.safe);
        for (i, (name, engine)) in opening.into_iter().enumerate() {
            progress.step(i);
            let t = Instant::now();
            let opened = open_caught(&engine, durable && !opts.safe);
            progress.finished(i);
            let problem = match opened {
                Ok(slot) => {
                    models.push((slot, engine));
                    continue;
                }
                Err(e) => e,
            };
            log_unavailable(&name, &engine, &problem, t);
            unavailable.push(Unavailable { name, dir: engine, problem, skipped: false, opening: false });
        }
        let safe = opts.safe;
        let mut hub = Hub { models, unavailable, opts, folder: Some(folder.to_path_buf()), durable: durable && !safe,
                            spec: serde_json::from_str(crate::server::TOOLS_JSON).expect("tools.json"),
                            filled: Default::default(), fill_gen: Default::default(), link_caches: Default::default(), trash: Vec::new(), filling: Default::default(), opener: None, fill_problem: Default::default(), access: crate::access::Watch::new(Some(folder)) };
        let links_step = hub.models.len() + hub.unavailable.iter().filter(|u| !u.skipped).count();
        if hub.opts.safe {
            log::event(log::Level::Info, "links_not_filled", json!({"why": "safe mode"}));
        } else {
            progress.step(links_step);
            let t = Instant::now();
            let links: usize = (0..hub.models.len()).map(|i| hub.models[i].0.with(|m| m.links()).len()).sum();
            // A link that cannot be filled is logged; the models are still served.
            match hub.fill_links() {
                Ok(()) => log::event(log::Level::Info, "links_filled", json!({"links": links, "seconds": t.elapsed().as_secs_f64()})),
                Err(e) => {
                    eprintln!("error: links between models were not filled: {}", e["problem"].as_str().unwrap_or_default());
                    log::event(log::Level::Error, "links_not_filled", json!({"links": links, "problem": e["problem"], "seconds": t.elapsed().as_secs_f64()}));
                }
            }
            progress.finished(links_step);
        }
        progress.done();
        Ok(hub)
    }

    /// niisa check: each model served, by name, with its names the naming rules will refuse.
    pub fn name_problems(&self) -> Vec<(String, Vec<(String, String)>)> {
        self.models.iter().map(|(s, _)| (s.with(|m| m.name()), s.with(|m| m.name_problems()))).collect()
    }

    /// niisa check: why the links between models cannot be filled, if they cannot.
    pub fn links_problem(&mut self) -> Option<String> {
        self.fill_links().err().map(|e| e["problem"].as_str().unwrap_or_default().to_string())
    }

    /// Safe mode (read only), for the Explorer's banner and server_info.
    pub fn safe(&self) -> bool {
        self.opts.safe
    }

    /// The models not served, with why, for describe_model and the Explorer.
    pub fn unavailable_list(&self) -> Vec<Value> {
        self.unavailable.iter().map(|u| json!({"name": u.name, "folder": u.dir.display().to_string(), "problem": u.problem, "left_out": u.skipped, "state": u.state()})).collect()
    }

    // ----- models opened beside the ones served (opening.rs) ----------------------------------

    /// Models opened from now on go to `to`, not opened while the hub is held.
    pub fn set_opener(&mut self, to: std::sync::mpsc::Sender<PathBuf>) {
        self.opener = Some(to);
    }

    pub fn saves(&self) -> bool {
        self.durable
    }

    /// The names of the models still opening.
    pub fn opening(&self) -> Vec<String> {
        self.unavailable.iter().filter(|u| u.opening).map(|u| u.name.clone()).collect()
    }

    /// The name of a model set aside, by its directory.
    pub fn away_name(&self, dir: &Path) -> String {
        self.unavailable.iter().find(|u| u.dir == dir).map(|u| u.name.clone()).unwrap_or_else(|| model_name_in(dir))
    }

    /// An opened model joins the ones served, in its place by folder name; its links are still to
    /// fill (`filled`), so calls wait for it until then.
    pub fn join(&mut self, slot: Slot, dir: PathBuf) {
        let at = self.models.iter().position(|(_, d)| *d > dir).unwrap_or(self.models.len());
        self.unavailable.retain(|u| u.dir != dir);
        self.filling.insert(dir.clone());
        self.models.insert(at, (slot, dir));
        // The link bookkeeping is by place: those after it move up one.
        let up = |i: usize| if i >= at { i + 1 } else { i };
        self.filled = std::mem::take(&mut self.filled).into_iter().map(|((r, l), v)| ((up(r), l), v)).collect();
        self.fill_gen = std::mem::take(&mut self.fill_gen).into_iter().map(|(i, n)| (up(i), n)).collect();
    }

    /// Models `join` took in are served from now on.
    pub fn links_filled(&mut self, dirs: &[PathBuf]) {
        dirs.iter().for_each(|d| { self.filling.remove(d); });
        crate::opening::set_opening(self.still_opening(None));
    }

    /// A model that did not open stays set aside, with why.
    pub fn went_down(&mut self, dir: &Path, problem: String, t: Instant) {
        if let Some(u) = self.unavailable.iter_mut().find(|u| u.dir == dir) {
            log_unavailable(&u.name, dir, &problem, t);
            (u.opening, u.problem) = (false, problem);
        }
        crate::opening::set_opening(self.still_opening(None));
    }

    /// Open a model that is down again (the Explorer's Try again), beside the ones served.
    pub fn open_again(&mut self, model: &str) -> Result<Value, Value> {
        let names = self.names();
        let Some(u) = self.unavailable.iter_mut().find(|u| normalise(&u.name) == normalise(model)) else {
            return Err(api_error(format!("Model '{model}' is not set aside."), names, "Only a model that is down can be opened again."));
        };
        if u.skipped || self.opener.is_none() {
            return Err(api_error(format!("Model '{}' is not served: {}.", u.name, u.problem), names, "Restart the server to open it."));
        }
        if !u.opening {
            (u.opening, u.problem) = (true, OPENING.into());
            crate::opening::set_opening(true);
            let _ = self.opener.as_ref().expect("checked").send(u.dir.clone());
        }
        Ok(json!({"model": u.name, "opening": true}))
    }

    /// Whether a call that names `model` (or none) is worth holding for a moment: it needs a
    /// model that is still opening.
    pub fn still_opening(&self, model: Option<&str>) -> bool {
        match model.filter(|m| !m.is_empty()) {
            None => !self.filling.is_empty() || self.unavailable.iter().any(|u| u.opening),
            Some(m) => {
                let m = normalise(m);
                self.unavailable.iter().any(|u| u.opening && normalise(&u.name) == m)
                    || (!self.filling.is_empty() && self.models.iter().any(|(s, d)| self.filling.contains(d) && normalise(&s.with(|x| x.name())) == m))
            }
        }
    }

    fn opening_refusal(&self, name: &str) -> Value {
        json!({"error": "ModelOpening", "problem": format!("Model '{name}' is still opening, so it cannot answer yet."), "valid_options": self.names(),
               "suggestion": "Nothing was changed. The other models are served as usual; make this call again in a little while (describe_model without model says when it is open)."})
    }

    /// The links of model `i` whose source is not served now: (link, source as the server names
    /// it, its state). Their cubes keep the values they were last filled with.
    fn links_waiting(&self, i: usize) -> Vec<(String, String, &'static str)> {
        if self.unavailable.is_empty() || self.opts.safe {
            return Vec::new(); // safe mode says so of every link
        }
        self.models[i].0.with(|m| m.links()).into_iter().filter_map(|l| {
            let u = self.unavailable.iter().find(|u| normalise(&u.name) == normalise(&l.model))?;
            Some((l.name, u.name.clone(), u.state()))
        }).collect()
    }

    /// What someone working with model `i` should know of its state now, if anything: links that
    /// wait for a model that is not served, and (with `disk`) a disk too full to save on.
    fn model_warnings(&self, i: usize, rights: Option<&crate::access::Rights>, disk: bool) -> Vec<String> {
        let mut out = Vec::new();
        let mut by_source: Vec<(String, &'static str, Vec<String>)> = Vec::new();
        for (link, source, state) in self.links_waiting(i) {
            match by_source.iter_mut().find(|s| s.0 == source) {
                Some(s) => s.2.push(link),
                None => by_source.push((source, state, vec![link])),
            }
        }
        for (source, state, links) in by_source {
            let source = if rights.is_none_or(|r| r.sees_model(&source)) { format!("model '{source}'") } else { "another model".to_string() };
            let state = match state { "opening" => "still opening", "left out" => "not served", _ => "down" };
            out.push(format!("Links read {source}, which is {state}: {} hold{} the values last read from it, so numbers that use them may be out of date.",
                             links.join(", "), if links.len() == 1 { "s" } else { "" }));
        }
        if disk && self.durable {
            if let Some(why) = crate::disk::low(&self.models[i].1, 0) {
                out.push(format!("{why} Reads work; commits are refused until there is space."));
            }
        }
        out
    }

    /// Put `model_warnings` in a read's answer, or describe_model's.
    fn warn_in(&self, rights: &crate::access::Rights, i: usize, name: &str, r: &mut Option<Value>) {
        if !matches!(name, "describe_model" | "read_slice" | "read_cells" | "explain_cell" | "drill_through" | "export" | "batch") {
            return;
        }
        let warnings = self.model_warnings(i, Some(rights), name == "describe_model");
        if warnings.is_empty() {
            return;
        }
        let Some(resp) = r.as_mut().filter(|resp| resp["result"]["isError"] == false) else { return };
        if let Some(mut v) = resp["result"]["content"][0]["text"].as_str().and_then(|t| serde_json::from_str::<Value>(t).ok()) {
            if v.is_object() {
                v["model_warnings"] = json!(warnings);
                resp["result"]["content"][0]["text"] = json!(v.to_string());
            }
        }
    }

    /// The models not served now that may have links reading model `i`.
    fn away_readers(&self, i: usize) -> Vec<String> {
        if self.unavailable.is_empty() {
            return Vec::new();
        }
        let name = self.models[i].0.with(|m| m.name());
        self.unavailable.iter().filter(|u| may_read(&u.dir, &name)).map(|u| format!("{} ({})", u.name, u.state())).collect()
    }

    /// A commit that changes structure waits while a model that may link to this one is not
    /// served: its links could not follow a rename, nor a loop through it be found. (Dec 20:
    /// before, such a commit was taken and the other model's links broke when it opened.)
    fn away_refusal(&self, i: usize, name: &str, args: &Map<String, Value>) -> Option<Value> {
        let structural = match name {
            "commit_sandbox" => args.get("sandbox").and_then(Value::as_str).and_then(|s| self.models[i].0.with(|m| m.sandbox_reach(s))).is_some_and(|r| !r.1.is_empty()),
            "batch" => args.get("calls").and_then(Value::as_array).is_some_and(|c| c.iter().any(|x| x["tool"] == "commit_sandbox")),
            _ => false,
        };
        if !structural {
            return None;
        }
        let away = self.away_readers(i);
        (!away.is_empty()).then(|| json!({"error": "ModelUnavailable",
            "problem": "This commit changes the model's structure, and a model that may link to it is not open now, so its links could not follow. Nothing was committed.",
            "valid_options": away,
            "suggestion": "The sandbox stays open. Commit it once that model is open again; changes to values alone commit as usual."}))
    }

    // ----- links between models (4b.5; mcp_server.py fill_links) -----------------------------

    /// The model a link of model `reader` reads.
    fn source(&self, reader: usize, link: &crate::meta::LinkMeta) -> Result<usize, Value> {
        let names = self.names();
        names.iter().position(|n| normalise(n) == normalise(&link.model)).ok_or_else(|| {
            api_error(format!("Link '{}' of model '{}' reads model '{}', which this server does not hold.", link.name, names[reader], link.model),
                      names.clone(), "Serve the models together (a models folder), or fix the link's model.")
        })
    }

    /// The models, each after the models its links read where that can be (models may read each
    /// other; compile::check_models_cycles refuses only rules that loop).
    fn link_order(&self) -> Vec<usize> {
        let mut reads = Vec::new();
        for i in 0..self.models.len() {
            let links = self.models[i].0.with(|m| m.links());
            reads.push(links.iter().filter_map(|l| self.source(i, l).ok()).collect::<Vec<_>>()); // one not served is left out (fill_links_in says so)
        }
        fn visit(n: usize, state: &mut Vec<u8>, reads: &[Vec<usize>], order: &mut Vec<usize>) {
            if state[n] != 0 {
                return;
            }
            state[n] = 1;
            for &m in &reads[n] {
                visit(m, state, reads, order);
            }
            state[n] = 2;
            order.push(n);
        }
        let mut state = vec![0u8; self.models.len()];
        let mut order = Vec::new();
        for n in 0..self.models.len() {
            visit(n, &mut state, &reads, &mut order);
        }
        order
    }

    /// Bring every link cube up to date with its source's committed base, where the source or
    /// the reading model changed since, or a fill changed the source's cells; again until nothing
    /// changes, since models may read each other (mcp_server.py fill_links).
    /// A batch over a socket the caller may not make, checked as a whole before it runs call by
    /// call (as `call` checks it over stdio): the refusal, or None.
    pub fn batch_refusal(&self, args: &Map<String, Value>) -> Option<Value> {
        let rights = match self.caller_rights() {
            Ok(r) => r,
            Err(v) => return Some(v),
        };
        if rights.all {
            return None;
        }
        let i = match self.pick_for(&rights, args.get("model")) {
            Ok(i) => i,
            Err(v) => return Some(v),
        };
        self.access_refusal(&rights, i, "batch", args)
    }

    /// For a batch run call by call over a socket: the model it works on and the tools it may
    /// call. None (run it whole, as before) in safe mode, or when the hub cannot pick the model.
    pub fn batch_target(&self, model: Option<&Value>) -> Option<(usize, String, Vec<String>)> {
        if self.opts.safe {
            return None;
        }
        let i = self.pick(model).ok()?;
        let (own, tools) = self.models[i].0.with(|m| (m.name(), m.batch_tools()));
        Some((i, own, tools))
    }

    /// The batch's answer and log record, made by the model's server.
    #[allow(clippy::too_many_arguments)]
    pub fn finish_batch(&self, i: usize, args: &Map<String, Value>, start: Instant, ts: f64, answer: Value, is_error: bool,
                        error: Option<(String, String)>) -> Value {
        self.models[i].0.with(|m| m.finish_call("batch", args, start, ts, answer.clone(), is_error, error.clone()))
    }

    /// Let every link cache go, releasing its pin on whichever model's engine holds it (models
    /// were added, removed or reopened).
    fn drop_link_caches(&mut self) {
        let caches: Vec<crate::links::LinkCache> = self.link_caches.get_mut().unwrap_or_else(|p| p.into_inner()).drain().map(|(_, c)| c).collect();
        for c in caches {
            if let Some(p) = c.pin {
                self.unpin_any(c.engine, p);
            }
        }
    }

    /// A link cache's pin released on the model whose engine it belongs to, if any is still open.
    fn unpin_any(&mut self, engine: u64, pin: u64) {
        for (slot, _) in self.models.iter_mut() {
            if slot.with(|m| m.engine_id()) == engine {
                slot.link_unpin(engine, pin);
            }
        }
    }

    fn fill_links(&mut self) -> Result<(), Value> {
        fill_links_in(&mut Alone(self))
    }

    /// mcp_server.py _give_peers: for a call that may commit structure, every model's committed
    /// document (None for model i), so its commit can refuse rules that loop through links.
    fn give_peers(&mut self, i: usize) {
        let names = self.names();
        let peers = (0..self.models.len()).map(|k| (names[k].clone(), if k == i { None } else { self.models[k].0.with(|m| m.base_doc()) })).collect();
        self.models[i].0.set_peers(Some(peers));
    }

    /// After a call: the links follow what changed; a link that cannot be filled is logged.
    fn after_call(&mut self) {
        if !self.opts.safe {
            let r = fill_links_in(&mut Alone(self));
            self.log_fill(&r);
        }
        if !crate::socket::checkpoint_before_answer() && crate::checkpointer::running() {
            if self.checkpoint_pending() {
                crate::checkpointer::wanted(); // its own thread makes it (Dec 29)
            }
        } else {
            checkpoints_in(&mut Alone(self), &|| false);
        }
    }

    /// Log links that could not be filled, once for as long as the problem is the same.
    pub fn log_fill(&self, r: &Result<(), Value>) {
        let now = r.as_ref().err().map(|e| e["problem"].as_str().unwrap_or_default().to_string());
        let mut last = self.fill_problem.lock().unwrap_or_else(|p| p.into_inner());
        if *last != now {
            if let Some(p) = &now {
                log::event(log::Level::Warn, "links_not_filled", json!({"problem": p}));
            }
            *last = now;
        }
    }

    /// 8b.1 (mcp_server.py _links_follow): after model i commits renames, each other model
    /// whose links read what they renamed commits relink operations; what each did.
    fn links_follow(&mut self, i: usize, renames: &[Value]) -> Vec<Value> {
        let names = self.names();
        let mut out = Vec::new();
        for n in (0..self.models.len()).filter(|&n| n != i) {
            let links = self.models[n].0.with(|m| m.doc_links());
            let ops = crate::renames::relink_ops(&links, &names[i], renames);
            if ops.is_empty() {
                continue;
            }
            match self.models[n].0.follow_renames(&names[i], &ops) {
                Ok(done) => {
                    let mut linked: Vec<String> = ops.iter().filter_map(|o| o["link"].as_str().map(String::from)).collect();
                    linked.sort();
                    linked.dedup();
                    out.push(json!({"model": names[n], "version": done["version"], "links": linked}));
                }
                Err(e) => log::event(log::Level::Error, "links_not_followed", json!({"model": names[n], "problem": e["problem"]})),
            }
        }
        out
    }

    /// The links of other models that read model i, as 'model: link'.
    fn read_by(&self, i: usize) -> Vec<String> {
        let names = self.names();
        (0..self.models.len()).filter(|&n| n != i).flat_map(|n| {
            self.models[n].0.with(|m| m.links()).into_iter().filter(|l| normalise(&l.model) == normalise(&names[i]))
                .map(|l| format!("{}: {}", names[n], l.name)).collect::<Vec<_>>()
        }).chain(self.away_readers(i)).collect() // one not served now may read it too
    }

    /// The Explorer's server page: how this process runs and where each model lives.
    pub fn details(&self) -> Value {
        let secs = |t: std::time::SystemTime| t.duration_since(std::time::UNIX_EPOCH).map(|d| d.as_secs()).unwrap_or(0);
        let exe = std::env::current_exe().ok();
        let built = exe.as_ref().and_then(|p| std::fs::metadata(p).ok()).and_then(|m| m.modified().ok()).map(secs);
        let (limit, limit_from) = crate::memory::limit();
        let models: Vec<Value> = self.models.iter().map(|(s, dir)| {
            let log = std::fs::metadata(dir.join("commits.log")).ok();
            let mut v = s.with(|m| m.listing());
            v["folder"] = json!(dir.display().to_string());
            v["log_bytes"] = json!(log.as_ref().map(|m| m.len()).unwrap_or(0));
            v["last_commit"] = json!(log.and_then(|m| m.modified().ok()).map(secs));
            v["sandboxes"] = json!(s.with(|m| m.open_sandboxes()));
            v
        }).collect();
        json!({"binary": exe.map(|p| p.display().to_string()), "built": built, "pid": std::process::id(),
               "saves": if self.durable { "to disk" } else { "memory only (commits are lost on restart)" },
               "folder": self.folder.as_ref().map(|f| f.display().to_string()),
               "memory_machine_mb": crate::memory::mb(crate::memory::physical_bytes()),
               "memory_limit_mb": crate::memory::mb(limit), "memory_limit_from": limit_from, "models": models})
    }

    /// Each model's listing (name, description, version, cubes, open sandboxes), for the
    /// Explorer's server_info.
    pub fn listings(&self) -> Vec<Value> {
        self.listed(None)
    }

    /// The models served, as listed, each with what is wrong with it now, if anything (`warnings`).
    fn listed(&self, rights: Option<&crate::access::Rights>) -> Vec<Value> {
        let names: Vec<String> = self.models.iter().map(|(s, _)| s.with(|m| m.listing())["name"].as_str().unwrap_or_default().to_string()).collect();
        self.models.iter().enumerate().filter(|(_, (_, d))| !self.filling.contains(d)).map(|(i, (s, _))| {
            let mut v = s.with(|m| m.listing());
            // The map in one call (roadmap 0.2 item 8): a link the caller may not read, or from a
            // model or cube it may not read, is counted, never named.
            let me = v["name"].as_str().unwrap_or_default().to_string();
            let (mut shown, mut hidden) = (Vec::new(), 0u64);
            for l in v["links"].as_array().cloned().unwrap_or_default() {
                let (link, src, cube) = (l[0].as_str().unwrap_or_default(), l[1].as_str().unwrap_or_default(), l[2].as_str().unwrap_or_default());
                let src = names.iter().find(|n| crate::meta::normalise(n) == crate::meta::normalise(src)).map_or(src.to_string(), Clone::clone);
                if rights.is_none_or(|r| r.all || (r.sees_cube(&me, link) && r.sees_model(&src) && r.sees_cube(&src, cube))) {
                    shown.push(json!({"link": link, "from_model": src, "from_cube": cube}));
                } else {
                    hidden += 1;
                }
            }
            v["links"] = json!(shown);
            if hidden > 0 {
                v["links_not_shown"] = json!(hidden);
            }
            let warnings = self.model_warnings(i, rights, true);
            if !warnings.is_empty() {
                v["warnings"] = json!(warnings);
            }
            v
        }).collect()
    }

    /// dimension_children for the Explorer: a page of a dimension's top elements or of a parent's children.
    pub fn children(&self, model: Option<&Value>, dim: &str, parent: Option<&str>, names: Option<&[Value]>, offset: usize, limit: usize) -> Result<Value, Value> {
        let i = self.pick(model)?;
        self.models[i].0.with(|m| m.children(dim, parent, names, offset, limit)).map_err(|p| api_error(p, vec![], "Name a dimension and an element of it."))
    }

    /// The Explorer's grid shaded by one role's right: its element grants and rights rules in the
    /// model, as give_roles passes them for that role's calls, capped by its right on the cube.
    pub fn rights_grid(&self, args: &Value) -> Result<Value, Value> {
        let i = self.pick(args.get("model"))?;
        let role = args["role"].as_str().filter(|r| !r.trim().is_empty()).ok_or_else(|| api_error("Name a role.".into(), vec![], "Pick a role."))?.to_string();
        let mut a = args.as_object().cloned().unwrap_or_default();
        for k in ["model", "role", "cap", crate::rights::VIEWER_KEY, crate::rights::HIDDEN_KEY, crate::rights::ADMIN_KEY, crate::rights::PRINCIPAL_KEY] {
            a.shift_remove(k);
        }
        let model = self.names()[i].clone();
        let mut cap = 2;
        if let Ok(Some(store)) = self.access.current() {
            let one = store.role_rights(&role);
            if one.element_roles().is_some() {
                let cube = a.get("cube").and_then(Value::as_str).unwrap_or_default().to_string();
                cap = match one.cube(&model, &cube) {
                    crate::access::Right::None => 0,
                    crate::access::Right::Read => 1,
                    _ => 2,
                };
                let cubes = self.models[i].0.with(|m| m.cube_names());
                let (roles, hidden): (Vec<String>, Vec<Vec<String>>) = one.roles_in(&model, &cubes).into_iter().unzip();
                if roles.is_empty() {
                    cap = 0; // no read on the model at all
                }
                a.insert(crate::rights::VIEWER_KEY.into(), json!([role]));
                if hidden.iter().any(|h| !h.is_empty()) {
                    a.insert(crate::rights::HIDDEN_KEY.into(), json!(hidden));
                }
                if one.model(&model) == crate::access::Right::Admin {
                    a.insert(crate::rights::ADMIN_KEY.into(), json!(true));
                }
            }
        } else {
            a.insert(crate::rights::VIEWER_KEY.into(), json!([role])); // no access store: the grants alone
        }
        a.insert("cap".into(), json!(cap));
        self.models[i].0.with(|m| m.rights_grid(&a))
    }

    /// filter_elements for the Explorer (ModelInfo::filter_elements).
    pub fn filter_elements(&self, model: Option<&Value>, dim: &str, spec: &Value, offset: usize, limit: usize) -> Result<Value, Value> {
        let i = self.pick(model)?;
        self.models[i].0.with(|m| m.filter_elements(dim, spec, offset, limit))
    }

    /// A subset's members for the Explorer.
    pub fn subset_elements(&self, model: Option<&Value>, dim: &str, subset: &str, offset: usize, limit: usize) -> Result<Value, Value> {
        let i = self.pick(model)?;
        self.models[i].0.with(|m| m.subset_elements(dim, subset, offset, limit))
    }

    /// A column's filter list for the Explorer.
    pub fn column_values(&self, model: Option<&Value>, dim: &str, column: &str, spec: &Value, search: &str, limit: usize) -> Result<Value, Value> {
        let i = self.pick(model)?;
        self.models[i].0.with(|m| m.column_values(dim, column, spec, search, limit))
    }

    /// read_grid for the Explorer: values with their kind.
    pub fn read_grid(&self, model: Option<&Value>, cube: &str, cells: &[Value], locale: Option<&str>) -> Result<Value, Value> {
        let i = self.pick(model)?;
        self.models[i].0.with(|m| m.read_grid(cube, cells, locale)).map_err(|p| api_error(p, vec![], "Name one of the model's cubes."))
    }

    /// link_map for the Explorer: each source cell a link reads, the link cube cell it fills
    /// (names in this model; null where an element has no counterpart) and its value.
    pub fn link_map(&self, model: Option<&Value>, link: &str, offset: usize, limit: usize) -> Result<Value, Value> {
        let i = self.pick(model)?;
        let links = self.models[i].0.with(|m| m.links());
        let names: Vec<String> = links.iter().map(|l| l.name.clone()).collect();
        let l = links.iter().find(|l| normalise(&l.name) == normalise(link))
            .ok_or_else(|| api_error(format!("There is no link '{link}' in this model."), names, "Name one of the model's links."))?;
        let s = self.source(i, l)?;
        let rows = self.models[s].0.with(|m| m.link_rows(l)).map_err(|e| e.to_json())?;
        let dims: Vec<&String> = l.map.keys().collect();
        let shown: Vec<Value> = rows.iter().skip(offset).take(limit).map(|(into, v, source)| {
            let into: Map<String, Value> = dims.iter().zip(into).map(|(d, n)| ((*d).clone(), json!(n))).collect();
            json!({"source": source, "into": into, "value": crate::api::out(Some(*v))})
        }).collect();
        Ok(json!({"link": l.name, "model": l.model, "cube": l.cube, "pins": l.pins, "map": l.map, "total": rows.len(), "offset": offset, "rows": shown}))
    }

    /// (model, sandbox id) of every open sandbox, for the server page's sessions.
    pub fn open_pairs(&self) -> Vec<(String, String)> {
        let names = self.names();
        self.models.iter().enumerate().flat_map(|(i, (s, _))| s.with(|m| m.open_sandboxes()).into_iter().map(|id| (names[i].clone(), id)).collect::<Vec<_>>()).collect()
    }

    /// mcp_server.py _link_problem: what is wrong with a link save_link is given, against its
    /// source model (None: nothing; a malformed link is left to the model's compile).
    fn link_problem(&self, i: usize, spec: Option<&Value>) -> Option<Value> {
        let spec = spec?.as_object()?;
        let model = spec.get("model")?.as_str()?;
        let names = self.names();
        let refuse = |p: String, o: Vec<String>, s: &str| json!({"error": "StructureError", "problem": p, "valid_options": o, "suggestion": s});
        let others: Vec<String> = names.iter().enumerate().filter(|(n, _)| *n != i).map(|(_, x)| x.clone()).collect();
        let Some(s) = names.iter().position(|n| normalise(n) == normalise(model)) else {
            return Some(refuse(format!("There is no model '{model}' on this server."), others, "Name another model this server holds as the link's model."));
        };
        if s == i {
            return Some(refuse("A link reads another model; this one names its own.".into(), others, "Read this model's cubes with Cube![...] in a rule instead."));
        }
        let mut map = Map::new();
        if let Some(m) = spec.get("map") {
            for (k, v) in m.as_object()? {
                let src = match v {
                    Value::String(d) => json!({"dimension": d, "attribute": null}),
                    Value::Object(o) if o.get("dimension").is_some_and(|d| d.is_string()) => json!({"dimension": o["dimension"], "attribute": o.get("attribute").cloned().unwrap_or(Value::Null)}),
                    _ => return None,
                };
                map.insert(k.clone(), src);
            }
        }
        let pins = match spec.get("pins") {
            None | Some(Value::Null) => Map::new(),
            Some(Value::Object(p)) => p.iter().map(|(k, v)| (k.clone(), json!(crate::compile::py_str_pub(v)))).collect(),
            _ => return None,
        };
        let link = crate::meta::LinkMeta { name: spec.get("name")?.as_str()?.to_string(), model: model.to_string(), cube: spec.get("cube")?.as_str()?.to_string(), pins, map };
        self.models[s].0.with(|m| m.link_rows(&link)).err().map(|e| e.to_json())
    }

    /// dimension_info for the Explorer: the dimension's overview.
    pub fn dimension_info(&self, model: Option<&Value>, dim: &str) -> Result<Value, Value> {
        let i = self.pick(model)?;
        self.models[i].0.with(|m| m.dim_info(dim)).map_err(|p| api_error(p, vec![], "Name one of the model's dimensions."))
    }

    /// activity and activity_cells for the Explorer (activity.rs).
    pub fn activity(&self, args: &Value, cells: bool) -> Result<Value, Value> {
        let i = self.pick(args.get("model"))?;
        self.models[i].0.with(|m| if cells { m.activity_cells(args) } else { m.activity(args) })
            .map_err(|p| api_error(p, vec![], "Name the model's cube or dimension, as describe_model lists them."))
    }

    /// memory_info for the Explorer (resources.rs): one model's memory by object, or with no
    /// model the server's: what the operating system counts, each model's total, the shared text
    /// pool, models deleted but kept open, and the rest as unassigned (never spread over objects).
    pub fn memory(&self, model: Option<&Value>) -> Result<Value, Value> {
        let one = |slot: &Slot| -> Value {
            let (name, version, sandboxes) = slot.with(|m| (m.name(), m.version(), m.open_sandboxes()));
            crate::resources::cached(&name, version, &sandboxes, || slot.with(|m| m.memory()))
        };
        if model.is_some_and(|m| !m.is_null()) {
            let i = self.pick(model)?;
            return Ok(one(&self.models[i].0));
        }
        let resident = crate::memory::footprint_bytes() as i64;
        let models: Vec<Value> = self.models.iter().map(|(s, _)| one(s)).collect();
        let trash: i64 = self.trash.iter().map(|(_, s, _)| one(s)["total_bytes"].as_i64().unwrap_or(0)).sum();
        let pool = crate::text::pool_bytes() as i64;
        let accounted: i64 = models.iter().map(|m| m["total_bytes"].as_i64().unwrap_or(0)).sum::<i64>() + trash + pool;
        let rows: Vec<Value> = models.iter().map(|m| json!({"model": m["model"], "total_bytes": m["total_bytes"], "measured_bytes": m["measured_bytes"],
            "estimated_bytes": m["estimated_bytes"], "age_seconds": m["age_seconds"], "took_ms": m["took_ms"]})).collect();
        Ok(json!({"process_bytes": resident, "process_counted_as": if cfg!(target_os = "macos") { "physical footprint (as Activity Monitor shows it)" } else { "resident" }, "models": rows, "text_pool_bytes": pool, "deleted_models_bytes": trash,
                  "accounted_bytes": accounted, "unassigned_bytes": resident - accounted, "heap_bytes": crate::resources::heap_bytes()}))
    }

    /// cube_info for the Explorer: how many cells a cube holds.
    pub fn cube_cells(&self, model: Option<&Value>, cube: &str) -> Result<Value, Value> {
        let i = self.pick(model)?;
        self.models[i].0.with(|m| m.cube_cells(cube)).map_err(|p| api_error(p, vec![], "Name one of the model's cubes."))
    }

    // ----- the Explorer's server actions (step 5) ---------------------------------------------

    /// Read every model again from disk, in this process: committed data and structure as the
    /// files hold them (a models folder also picks up models added or removed there). Refused
    /// while any sandbox is open, since sandboxes live only in memory. If a model cannot be read,
    /// the models are opened again as they are and the problem is answered.
    /// Every open sandbox, as "model: sandbox".
    pub fn open_list(&self) -> Vec<String> {
        self.models.iter().flat_map(|(s, _)| {
            let n = s.with(|m| m.name());
            s.with(|m| m.open_sandboxes()).into_iter().map(move |x| format!("{n}: {x}"))
        }).collect()
    }

    /// Open sandboxes a restart would lose, as "model: id" (the others come back).
    pub fn lost_list(&self) -> Vec<String> {
        self.models.iter().flat_map(|(s, _)| {
            let n = s.with(|m| m.name());
            s.with(|m| m.lost_on_restart()).into_iter().map(move |x| format!("{n}: {x}"))
        }).collect()
    }

    pub fn reload(&mut self) -> Result<Value, Value> {
        let open = self.open_list();
        if !self.opening().is_empty() || !self.filling.is_empty() {
            return Err(api_error("Reload refused: models are still opening.".into(), self.opening(), "Reload once they are open."));
        }
        if !open.is_empty() {
            return Err(api_error(format!("Reload refused: {} open sandbox(es) would be lost ({}).", open.len(), open.join(", ")), open,
                                 "Commit or discard them, then reload."));
        }
        let t = Instant::now();
        let dirs: Vec<PathBuf> = self.models.iter().map(|(_, d)| d.clone()).collect();
        // drop the servers first: a durable server holds its directory's lock
        self.models.clear();
        self.filled.clear();
        self.drop_link_caches();
        self.fill_gen.clear();
        let fresh = match self.folder.clone() {
            Some(f) => Hub::folder_with(&f, self.durable, self.opts.clone()).map(|h| (h.models, h.unavailable)),
            None => crate::open_model(&dirs[0], self.durable).map(|s| (vec![(s, dirs[0].clone())], Vec::new())),
        };
        match fresh {
            Ok((models, unavailable)) => {
                self.models = models;
                self.unavailable = unavailable;
                self.after_call();
                let names = self.names();
                log::event(log::Level::Info, "reloaded", json!({"models": names, "seconds": t.elapsed().as_secs_f64()}));
                Ok(json!({"reloaded": names, "seconds": (t.elapsed().as_secs_f64() * 100.0).round() / 100.0}))
            }
            Err(e) => {
                for d in dirs {
                    match crate::open_model(&d, self.durable) {
                        Ok(s) => self.models.push((s, d)),
                        Err(e2) => log::event(log::Level::Error, "reload_lost_model", json!({"dir": d.display().to_string(), "problem": e2})),
                    }
                }
                self.after_call();
                Err(api_error(format!("Reload failed: {e}"), self.names(), "The models were opened again as they are on disk; fix the problem and reload."))
            }
        }
    }

    /// An export as CSV text: a cube's input cells, a dimension's elements and hierarchy, or its
    /// attribute values. Bounded: larger cubes are exported with the command line.
    pub fn export(&self, model: Option<&Value>, what: &str, name: &str, rules: bool) -> Result<Value, Value> {
        const MAX_ROWS: usize = 1_000_000;
        let i = self.pick(model)?;
        let slot = &self.models[i].0;
        let mname = slot.with(|m| m.name());
        let (file, header, rows): (String, Vec<String>, Vec<Vec<String>>) = match what {
            "cube" | "attributes" => {
                let cube = if what == "cube" { name.to_string() } else { format!("#_{}", slot.with(|m| m.dim_rows(name)).map_err(|p| api_error(p, vec![], "Name one of the model's dimensions."))?.0) };
                let (cname, dims) = slot.with(|m| m.cube_dims(&cube)).map_err(|p| api_error(p, vec![], "Name one of the model's cubes."))?;
                let cells = slot.with(|m| m.leaf_cells(&cname, rules && what == "cube"));
                if cells.len() > MAX_ROWS {
                    return Err(api_error(format!("{cname} holds {} {} cells; the Explorer exports at most {MAX_ROWS} for now.", cells.len(), if rules { "leaf" } else { "input" }), vec![],
                                         "Export it with the command line: niisa dump ENGINE_DIR CUBE OUT.csv (add --rules for rule values)."));
                }
                let rows = cells.iter().map(|c| {
                    let mut r: Vec<String> = dims.iter().map(|d| c["cell"][d].as_str().unwrap_or_default().to_string()).collect();
                    r.push(match &c["value"] { Value::String(v) => v.clone(), v => v.to_string() });
                    r
                }).collect();
                let label = if what != "cube" { format!("{name} attributes") } else if rules { format!("{cname} with rule values") } else { cname.clone() };
                (label, dims.into_iter().chain(["value".to_string()]).collect(), rows)
            }
            "dimension" => {
                let (dname, rows) = slot.with(|m| m.dim_rows(name)).map_err(|p| api_error(p, vec![], "Name one of the model's dimensions."))?;
                (dname, ["element", "parent", "weight", "type"].map(String::from).to_vec(), rows.into_iter().map(|r| r.to_vec()).collect())
            }
            _ => return Err(api_error(format!("Cannot export '{what}'."), ["cube", "dimension", "attributes"].map(String::from).to_vec(), "Export a cube, a dimension or its attributes.")),
        };
        let field = |f: &str| if f.contains([',', '"', '\n', '\r']) { format!("\"{}\"", f.replace('"', "\"\"")) } else { f.to_string() };
        let mut csv = header.iter().map(|h| field(h)).collect::<Vec<_>>().join(",") + "\n";
        for r in &rows {
            csv += &(r.iter().map(|f| field(f)).collect::<Vec<_>>().join(",") + "\n");
        }
        Ok(json!({"file": format!("{mname} - {file}.csv"), "rows": rows.len(), "csv": csv}))
    }

    /// Undo one commit from the Explorer's Activity tab, through the same calls an agent makes:
    /// `create_sandbox` with `revert_version`, then `diff_sandbox`. Without `confirm` the sandbox is
    /// discarded and the page shows what the undo would change; with it the sandbox is committed
    /// (checks, links and history as for any commit). `expect_writes` and `expect_structure`, from
    /// the preview, must still hold: if a commit since then changed what the undo covers, it is
    /// refused rather than committed unseen.
    /// Every model's open sandboxes, for the Explorer's server page (Nov 30: sandboxes agents
    /// left open, which hold back a restart, are seen and closed there).
    pub fn sandboxes(&self) -> Value {
        let names = self.names();
        let mut out = Vec::new();
        for (i, (s, _)) in self.models.iter().enumerate() {
            for mut x in s.with(|m| m.sandbox_details()) {
                x["model"] = json!(names[i]);
                out.push(x);
            }
        }
        json!({"sandboxes": out})
    }

    /// The Explorer's actions on an open sandbox: "diff" (what it changes, the first 50 cells),
    /// "commit" (commit_sandbox, which validates first) or "discard" (discard_sandbox). A commit
    /// is recorded in Activity as the Explorer's.
    pub fn sandbox_action(&mut self, model: Option<&Value>, args: &Value) -> Result<Value, Value> {
        let i = self.pick(model)?;
        let name = self.names()[i].clone();
        let Some(sandbox) = args["sandbox"].as_str() else {
            return Err(api_error("sandbox_action needs sandbox, the sandbox's id.".to_string(), vec![], "Pick a sandbox from the list."));
        };
        let (tool, a) = match args["action"].as_str() {
            Some("diff") => ("diff_sandbox", json!({"model": name, "sandbox": sandbox, "limit": 50})),
            Some("commit") => ("commit_sandbox", json!({"model": name, "sandbox": sandbox})),
            Some("discard") => ("discard_sandbox", json!({"model": name, "sandbox": sandbox})),
            _ => return Err(api_error("sandbox_action's action is diff, commit or discard.".to_string(), strings(&json!(["diff", "commit", "discard"])), "")),
        };
        let message = json!({"jsonrpc": "2.0", "id": 0, "method": "tools/call", "params": {"name": tool, "arguments": a}});
        let r = self.handle(&message).unwrap_or(Value::Null);
        let text = r["result"]["content"][0]["text"].as_str().unwrap_or("null");
        let v: Value = serde_json::from_str(text).unwrap_or(Value::Null);
        if r["result"]["isError"] != false {
            return Err(api_error(v["problem"].as_str().unwrap_or("The sandbox call failed.").to_string(), strings(&v["valid_options"]),
                                 v["suggestion"].as_str().unwrap_or_default()));
        }
        Ok(v)
    }

    /// A model's, cube's or dimension's description from the Explorer's Properties: set_metadata
    /// in a sandbox of its own, committed, so it is a version in Activity like any change ("" clears
    /// it). args: description, and cube or dimension (neither: the model's).
    pub fn set_description(&mut self, model: Option<&Value>, args: &Value) -> Result<Value, Value> {
        if let Some(refusal) = self.safe_refusal("set_metadata", &Map::new()) {
            return Err(refusal);
        }
        let i = self.pick(model)?;
        let name = self.names()[i].clone();
        let Some(text) = args["description"].as_str() else {
            return Err(api_error("set_description needs description.".to_string(), vec![], "Give the description (\"\" clears it)."));
        };
        let mut set = json!({"description": text});
        let what = match (args["cube"].as_str(), args["dimension"].as_str()) {
            (Some(c), None) => { set["cube"] = json!(c); format!("cube {c}") }
            (None, Some(d)) => match args["attribute"].as_str() {
                Some(a) => { set["dimension"] = json!(d); set["attribute"] = json!(a); format!("attribute {a} of {d}") }
                None => { set["dimension"] = json!(d); format!("dimension {d}") }
            },
            (None, None) => "the model".to_string(),
            _ => return Err(api_error("set_description takes a cube or a dimension, not both.".to_string(), vec![], "Name one.")),
        };
        let call = |hub: &mut Hub, tool: &str, mut a: Value| -> (Value, bool) {
            a["model"] = json!(name);
            let message = json!({"jsonrpc": "2.0", "id": 0, "method": "tools/call", "params": {"name": tool, "arguments": a}});
            let r = hub.handle(&message).unwrap_or(Value::Null);
            let text = r["result"]["content"][0]["text"].as_str().unwrap_or("null");
            (serde_json::from_str(text).unwrap_or(Value::Null), r["result"]["isError"] != false)
        };
        let fail = |v: &Value| api_error(v["problem"].as_str().unwrap_or("The description was not saved.").to_string(), strings(&v["valid_options"]),
                                         v["suggestion"].as_str().unwrap_or_default());
        let (sb, err) = call(self, "create_sandbox", json!({"name": format!("Explorer: description of {what}")}));
        if err {
            return Err(fail(&sb));
        }
        let id = sb["sandbox"].clone();
        set["sandbox"] = id.clone();
        let (v, err) = call(self, "set_metadata", set);
        let (v, err) = if err { (v, err) } else { call(self, "commit_sandbox", json!({"sandbox": id})) };
        if err {
            call(self, "discard_sandbox", json!({"sandbox": id}));
            return Err(fail(&v));
        }
        Ok(v)
    }

    pub fn undo_commit(&mut self, model: Option<&Value>, args: &Value) -> Result<Value, Value> {
        let confirm = args["confirm"].as_bool() == Some(true);
        let i = self.pick(model)?;
        let name = self.names()[i].clone();
        let version = args["version"].clone();
        if !version.is_u64() {
            return Err(api_error("undo_commit needs version, the commit's version number.".to_string(), vec![], "Pick a commit in Activity."));
        }
        let call = |hub: &mut Hub, tool: &str, mut a: Value| -> (Value, bool) {
            a["model"] = json!(name);
            let message = json!({"jsonrpc": "2.0", "id": 0, "method": "tools/call", "params": {"name": tool, "arguments": a}});
            let r = hub.handle(&message).unwrap_or(Value::Null);
            let text = r["result"]["content"][0]["text"].as_str().unwrap_or("null");
            (serde_json::from_str(text).unwrap_or(Value::Null), r["result"]["isError"] != false)
        };
        let fail = |v: &Value| api_error(v["problem"].as_str().unwrap_or("The undo failed.").to_string(), strings(&v["valid_options"]),
                                         v["suggestion"].as_str().unwrap_or_default());
        let (sb, err) = call(self, "create_sandbox", json!({"name": format!("Explorer: undo version {version}"), "revert_version": version}));
        if err {
            return Err(fail(&sb));
        }
        let id = sb["sandbox"].clone();
        let (diff, err) = call(self, "diff_sandbox", json!({"sandbox": id, "limit": 100}));
        let discard = |hub: &mut Hub| { call(hub, "discard_sandbox", json!({"sandbox": id})); };
        if err {
            discard(self);
            return Err(fail(&diff));
        }
        let structure = sb["structure_changes"].as_u64().unwrap_or(0);
        if !confirm {
            // Totals, now and after the undo: the totals that version spread (what was typed), then
            // each changed cube's grand total (every dimension at its top), so a spread or a load
            // shows more than the leaves it filled.
            let mut wanted: Vec<(String, Value, &str)> = Vec::new();
            let about = self.models[i].0.with(|m| m.commit_about(version.as_u64().unwrap_or(0)));
            for t in about["spread"].as_array().into_iter().flatten() {
                wanted.push((t["cube"].as_str().unwrap_or_default().to_string(), t["cell"].clone(), "spread"));
            }
            // A cube's total: every dimension at its top; a dimension without one top (Version:
            // Actual, Budget) takes the element of the first changed cell in that cube.
            let mut cubes: Vec<(String, Value)> = Vec::new();
            for c in diff["changes"].as_array().into_iter().flatten() {
                let n = c["cube"].as_str().unwrap_or_default().to_string();
                if !n.starts_with("#_") && !cubes.iter().any(|(x, _)| x == &n) {
                    // the dimensions every listed cell shares are given once, in fixed
                    let mut full = diff["fixed"].as_object().cloned().unwrap_or_default();
                    full.extend(c["cell"].as_object().cloned().unwrap_or_default());
                    cubes.push((n, Value::Object(full)));
                }
            }
            for (n, sample) in cubes.into_iter().take(10) {
                let mut cell = json!({});
                for _ in 0..12 {
                    let (v, err) = call(self, "read_cells", json!({"cube": n, "cells": [cell.clone()]}));
                    if !err {
                        wanted.push((n.clone(), cell, "cube total"));
                        break;
                    }
                    let problem = v["problem"].as_str().unwrap_or_default();
                    let Some(dim) = problem.strip_prefix("No element given for dimension '").and_then(|r| r.split('\'').next()) else { break };
                    let Some(el) = sample.get(dim).cloned() else { break };
                    cell[dim] = el;
                }
            }
            let mut totals = Vec::new();
            for (cube, cell, kind) in wanted.into_iter().take(30) {
                let read = |hub: &mut Hub, sandbox: Option<&Value>| {
                    let mut a = json!({"cube": cube, "cells": [cell.clone()]});
                    if let Some(s) = sandbox {
                        a["sandbox"] = s.clone();
                    }
                    let (v, err) = call(hub, "read_cells", a);
                    if err { None } else { Some((v["cells"][0]["value"].clone(), v["cells"][0]["cell"].clone())) }
                };
                if let (Some((now, named)), Some((after, _))) = (read(self, None), read(self, Some(&id))) {
                    if now != after || kind == "spread" {
                        totals.push(json!({"cube": cube, "cell": if kind == "spread" { cell.clone() } else { named.clone() }, "fixed": cell, "kind": kind, "now": now, "after": after}));
                    }
                }
            }
            discard(self);
            return Ok(json!({"version": version, "undo": sb, "diff": diff, "totals": totals, "expect_writes": sb["writes"], "expect_structure": structure}));
        }
        if sb["writes"].as_u64() != args["expect_writes"].as_u64() || Some(structure) != args["expect_structure"].as_u64() {
            discard(self);
            return Err(api_error(format!("The model changed since this undo was shown: it would now put back {} cells and {structure} definitions. Nothing was undone.",
                                         sb["writes"]), vec![], "Look at the undo again, then confirm it."));
        }
        let (c, err) = call(self, "commit_sandbox", json!({"sandbox": id}));
        if err {
            discard(self);
            return Err(fail(&c));
        }
        Ok(json!({"version": version, "undo": sb, "commit": c}))
    }

    /// Import CSV text the Explorer sent into a cube through load_data: the text is written to the
    /// model's import folder, loaded (or only checked, with dry_run) and removed again.
    pub fn import(&mut self, model: Option<&Value>, args: &Value) -> Result<Value, Value> {
        if let Some(refusal) = self.safe_refusal("load_data", &Map::new()) {
            return Err(refusal);
        }
        let i = self.pick(model)?;
        let (path, file) = self.import_file(i, args)?;
        let mut call = json!({"cube": args["cube"], "file": file, "mode": args["mode"].as_str().unwrap_or("set"), "dry_run": args["dry_run"].as_bool().unwrap_or(true)});
        for k in ["round", "decimal", "skip_refused", "clear"] {
            if !args[k].is_null() { call[k] = args[k].clone(); }
        }
        let r = self.tool_ok(i, "load_data", call);
        let _ = std::fs::remove_file(&path);
        self.after_call();
        r
    }

    /// A new cube and its data from a CSV through load_cube (a dry run unless dry_run is false).
    pub fn import_cube(&mut self, model: Option<&Value>, args: &Value) -> Result<Value, Value> {
        if let Some(refusal) = self.safe_refusal("load_cube", &Map::new()) {
            return Err(refusal);
        }
        let i = self.pick(model)?;
        let (path, file) = self.import_file(i, args)?;
        let mut call = json!({"cube": args["cube"], "file": file, "dry_run": args["dry_run"].as_bool().unwrap_or(true)});
        for k in ["description", "default_type", "round", "decimal", "skip_refused"] {
            if !args[k].is_null() && args[k] != json!("") { call[k] = args[k].clone(); }
        }
        if self.models.len() > 1 {
            self.give_peers(i);
        }
        let r = self.tool_ok(i, "load_cube", call);
        self.models[i].0.set_peers(None);
        let _ = std::fs::remove_file(&path);
        self.after_call();
        r
    }

    /// A dimension from a CSV through load_dimension (a dry run unless dry_run is false): its
    /// elements, parents, weights, types and attribute values; move and delete as the tool takes them.
    pub fn import_dimension(&mut self, model: Option<&Value>, args: &Value) -> Result<Value, Value> {
        if let Some(refusal) = self.safe_refusal("load_data", &Map::new()) {
            return Err(refusal);
        }
        let i = self.pick(model)?;
        let (path, file) = self.import_file(i, args)?;
        let mut call = json!({"dimension": args["dimension"], "file": file, "dry_run": args["dry_run"].as_bool().unwrap_or(true)});
        for k in ["move", "delete"] {
            if args[k].as_bool() == Some(true) { call[k] = json!(true); }
        }
        if !args["ignore_columns"].is_null() {
            call["ignore_columns"] = args["ignore_columns"].clone();
        }
        if self.models.len() > 1 {
            self.give_peers(i);
        }
        let r = self.tool_ok(i, "load_dimension", call);
        self.models[i].0.set_peers(None);
        let _ = std::fs::remove_file(&path);
        self.after_call();
        r
    }

    /// The page's CSV text written to the model's import folder: (path, file name).
    fn import_file(&self, i: usize, args: &Value) -> Result<(PathBuf, String), Value> {
        let text = args["csv"].as_str().unwrap_or_default();
        if text.trim().is_empty() {
            return Err(api_error("The file is empty.".into(), vec![], "Choose a CSV file with a header row."));
        }
        let folder = match std::env::var("NIISA_IMPORT_DIR") {
            Ok(v) if !v.is_empty() => PathBuf::from(v),
            _ => self.models[i].1.parent().map(|p| p.join("import")).unwrap_or_else(|| PathBuf::from("import")),
        };
        std::fs::create_dir_all(&folder).map_err(|e| api_error(format!("{}: {e}", folder.display()), vec![], "Check the import folder."))?;
        let file = format!("explorer-{}-{}.csv", std::process::id(), std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).map(|d| d.as_nanos()).unwrap_or(0));
        let path = folder.join(&file);
        std::fs::write(&path, text).map_err(|e| api_error(format!("{}: {e}", path.display()), vec![], "Check the import folder."))?;
        Ok((path, file))
    }

    /// The models served, by name (the UI's model picker).
    pub fn model_names(&self) -> Vec<String> {
        self.names()
    }

    /// Safe mode's answer to a call it does not take: anything but a read, an export to a file,
    /// or a batch holding either.
    fn safe_refusal(&self, name: &str, args: &Map<String, Value>) -> Option<Value> {
        if !self.opts.safe {
            return None;
        }
        let writes = |tool: &str, a: &Value| !SAFE_TOOLS.contains(&tool) || tool == "batch" || (tool == "export" && !a.get("file").is_none_or(Value::is_null));
        let refused = if name == "batch" {
            args.get("calls").and_then(Value::as_array).into_iter().flatten()
                .find(|c| writes(c["tool"].as_str().unwrap_or(""), &c["arguments"])).map(|c| c["tool"].as_str().unwrap_or("").to_string())
        } else if writes(name, &Value::Object(args.clone())) && name != "batch" {
            Some(name.to_string())
        } else {
            None
        };
        refused.map(|tool| json!({"error": "SafeMode", "problem": format!("The server runs in safe mode, so every model is read only: {tool} is refused."),
                                  "valid_options": SAFE_TOOLS.iter().filter(|t| **t != "batch").collect::<Vec<_>>(),
                                  "suggestion": "Reads, explain_cell and export as text work. Writes wait until the person running the server restarts it normally (niisa restart, or Restart normally in the Explorer)."}))
    }

    fn names(&self) -> Vec<String> {
        self.models.iter().map(|(s, _)| s.with(|m| m.name())).collect()
    }

    /// mcp_server.py _pick: the model's index, or the refusal.
    fn pick(&self, given: Option<&Value>) -> Result<usize, Value> {
        let names = self.names();
        let opening = self.unavailable.iter().any(|u| u.opening);
        match given {
            None | Some(Value::Null) => {}
            Some(Value::String(s)) if s.is_empty() => {}
            Some(Value::String(s)) => {
                let found = names.iter().position(|n| normalise(n) == normalise(s));
                if let Some(i) = found.filter(|&i| self.filling.contains(&self.models[i].1)) {
                    return Err(self.opening_refusal(&names[i]));
                }
                return found.ok_or_else(|| {
                    match self.unavailable.iter().find(|u| normalise(&u.name) == normalise(s)) {
                        Some(u) if u.opening => self.opening_refusal(&u.name),
                        Some(u) if u.skipped => api_error(format!("Model '{}' is not served: {}.", u.name, u.problem), names.clone(),
                                                          "Ask the person running the server to restart it with this model."),
                        Some(u) => json!({"error": "ModelUnavailable", "problem": format!("Model '{}' could not be opened, so it is not served: {}", u.name, u.problem),
                                          "valid_options": names.clone(),
                                          "suggestion": "The other models are served as usual. Tell the person running the server: niisa check on the model's folder says what is wrong, and the server log has the details."}),
                        None => api_error(format!("There is no model '{s}'."), names.clone(), "describe_model without model lists the models; create_model makes one."),
                    }
                })
            }
            Some(other) => {
                return Err(api_error(format!("There is no model {}.", crate::write::py_repr(other)), names,
                                     "describe_model without model lists the models; create_model makes one."))
            }
        }
        if names.len() == 1 && !opening && self.filling.is_empty() {
            return Ok(0);
        }
        if names.is_empty() {
            return Err(json!({"error": "ModelOpening", "problem": "No model is open yet.", "valid_options": [],
                              "suggestion": "describe_model without model lists the models and which are still opening; make this call again in a little while."}));
        }
        let first = names.first().cloned().unwrap_or_default();
        Err(api_error(format!("This server holds {} models; say which with model.", names.len()), names,
                      &format!("Pass model, e.g. \"{first}\"; describe_model without model lists them.")))
    }

    pub fn handle(&mut self, message: &Value) -> Option<Value> {
        let t = Instant::now();
        self.absorb_fresh(); // held alone: see the stdio loop
        let r = self.handle_call(message);
        links_after(&mut Alone(self), message, t);
        r
    }

    /// `handle` without the link fills that follow a tool call (`links_after`).
    pub fn handle_call(&mut self, message: &Value) -> Option<Value> {
        let before = self.reopen_broken(); // a plan pass (5b.1) that panicked
        let mut r = self.handle_one(message);
        // A plan prepared for this call is for it alone (step B).
        for (m, _) in &self.models {
            m.clear_prepared();
        }
        let mut reopened = before;
        reopened.extend(self.reopen_broken());
        note_reopened(&mut r, reopened);
        r
    }

    /// Whether a model must be opened again: a sandbox write on the shared path (Step E)
    /// panicked partway, so its sandbox may be half changed (Server::broken_shared).
    /// A model has a checkpoint wanted (checkpointer.rs).
    pub fn checkpoint_pending(&self) -> bool {
        self.models.iter().any(|m| m.0.with(|m| m.checkpoint_pending()))
    }

    pub fn any_broken(&self) -> bool {
        self.models.iter().any(|(s, _)| s.broken().is_some())
    }

    /// After such a call, with the hub alone: reopen the models it left broken, and say so in
    /// its answer, as a call that held the hub alone does (`handle_call`).
    pub fn reopen_into(&mut self, r: &mut Option<Value>) {
        let reopened = self.reopen_broken();
        note_reopened(r, reopened);
    }

    /// Crash-only writes (docs/roadmap.md, Dec 1): each model a panic may have left part changed
    /// is dropped and opened again from its folder, as its last commit left it; on a durable
    /// server its open sandboxes come back from their files as their last answered calls left
    /// them, where they can (docs/durable-sandboxes.md). Links are filled again from scratch.
    /// What was done, for the answer.
    fn reopen_broken(&mut self) -> Vec<Value> {
        let broken: Vec<(usize, String)> = self.models.iter().enumerate().filter_map(|(i, (s, _))| s.broken().map(|p| (i, p))).collect();
        if broken.is_empty() {
            return Vec::new();
        }
        let _accepted = crate::engine::budget::pause();
        // Link bookkeeping is by model index and engine: start it again for every model.
        self.drop_link_caches();
        self.filled.clear();
        self.fill_gen.clear();
        let mut out = Vec::new();
        for (i, problem) in broken.into_iter().rev() {
            let t = Instant::now();
            let name = self.models[i].0.with(|m| m.name());
            let lost: Vec<Value> = self.models[i].0.with(|m| m.sandbox_details()).into_iter()
                .map(|d| if d["name"].is_string() { d["name"].clone() } else { d["id"].clone() }).collect();
            let dir = self.models[i].1.clone();
            // Dropped first: a durable server holds its directory's lock.
            self.models[i].0 = Slot::Gone;
            let cause = if problem.starts_with(crate::persist::NOT_SAVED) { "A change could not be saved" } else { "A call failed inside niisa (a bug) partway through" };
            // A large model is opened again beside the others (Dec 20: minutes at full size, which
            // every model's calls waited for).
            if let Some(opener) = self.opener.as_ref().filter(|_| crate::startup::bytes_under(&dir) > reopen_inline_bytes()) {
                self.models.remove(i);
                self.unavailable.push(Unavailable { name: name.clone(), dir: dir.clone(), problem: format!("{cause}, so niisa is opening it again as its last commit left it"), skipped: false, opening: true });
                crate::opening::set_opening(true);
                let _ = opener.send(dir);
                let sandboxes = if self.durable { "its open sandboxes come back with it where their files allow" } else { "its open sandboxes were lost" };
                let note = json!({"model": name, "problem": problem, "sandboxes_lost": if self.durable { json!([]) } else { json!(lost) }, "opening": true,
                                  "note": format!("{cause}, so the model is being opened again from disk as its last commit left it; {sandboxes}. The other models are served meanwhile.")});
                log::event(log::Level::Error, "model_reopening", note.clone());
                out.push(note);
                continue;
            }
            let opened = open_caught(&dir, self.durable);
            let mut note = json!({"model": name, "problem": problem, "sandboxes_lost": lost, "seconds": t.elapsed().as_secs_f64()});
            match opened {
                Ok(slot) => {
                    let version = slot.with(|m| m.version());
                    let back: Vec<Value> = slot.with(|m| m.sandbox_details()).into_iter()
                        .map(|d| if d["name"].is_string() { d["name"].clone() } else { d["id"].clone() }).collect();
                    let lost: Vec<Value> = lost.into_iter().filter(|l| !back.contains(l)).collect();
                    note["sandboxes_lost"] = json!(lost);
                    self.models[i].0 = slot;
                    note["version"] = json!(version);
                    note["note"] = json!(if self.durable {
                        let gone = if lost.is_empty() { String::new() } else { format!(" except {} (their base had moved on or they changed structure)", lost.iter().filter_map(|l| l.as_str()).collect::<Vec<_>>().join(", ")) };
                        format!("{cause}, so the model was opened again from disk as its last commit left it, with its open sandboxes as their last answered calls left them{gone}.")
                    } else {
                        format!("{cause}, so the model was opened again from its folder (this server does not save commits: changes since it started were lost, with its open sandboxes).")
                    });
                    log::event(log::Level::Error, "model_reopened", note.clone());
                }
                Err(e) => {
                    self.models.remove(i);
                    self.unavailable.push(Unavailable { name: name.clone(), dir, problem: format!("reopening it after a failed call failed: {e}"), skipped: false, opening: false });
                    note["note"] = json!(format!("{cause}, and the model could not be opened again ({e}); the other models are served as usual."));
                    log::event(log::Level::Error, "model_unavailable", note.clone());
                }
            }
            out.push(note);
        }
        out
    }

    fn handle_one(&mut self, message: &Value) -> Option<Value> {
        let id = message.get("id").filter(|i| !i.is_null())?.clone();
        let method = message["method"].as_str().unwrap_or("");
        let params = message.get("params").cloned().unwrap_or(json!({}));
        if method == "tools/call" {
            return self.call(message, &id, &params);
        }
        Some(self.protocol(method, &params, &id))
    }

    /// initialize, ping and tools/list (anything else is not a method).
    fn protocol(&self, method: &str, params: &Value, id: &Value) -> Value {
        let result = match method {
            "initialize" => {
                let versions = self.spec["protocol_versions"].as_array().unwrap();
                let asked = &params["protocolVersion"];
                let version = if versions.contains(asked) { asked.clone() } else { versions[0].clone() };
                let mut instructions = self.spec["instructions"].as_str().unwrap_or_default().to_string();
                if self.access_off() {
                    instructions = format!("{}{instructions}", crate::access::OFF_INSTRUCTIONS);
                }
                if self.opts.safe {
                    instructions = format!("This server runs in safe mode: {SAFE_NOTE}. {instructions}");
                }
                Ok(json!({"protocolVersion": version, "capabilities": {"tools": {"listChanged": false}},
                          "serverInfo": crate::about::server_info(&self.spec["server_info"]), "instructions": instructions}))
            }
            "ping" => Ok(json!({})),
            "tools/list" => {
                // The access tools only for a server admin of a server with an access store (they
                // cost every other agent tokens to read).
                let show = matches!(self.access.current(), Ok(Some(_))) && self.caller_rights().is_ok_and(|r| r.all);
                let off = self.access_off();
                let tools: Vec<Value> = self.spec["tools"].as_array().unwrap().iter()
                    .filter(|t| {
                        let n = t["name"].as_str().unwrap_or("");
                        show || !crate::access::ADMIN_TOOLS.contains(&n) || (off && crate::access::OFF_TOOLS.contains(&n))
                    }).cloned().collect();
                Ok(json!({"tools": tools}))
            }
            other => Err((-32601, format!("Method not found: {other}"))),
        };
        match result {
            Ok(r) => json!({"jsonrpc": "2.0", "id": id, "result": r}),
            Err((code, msg)) => json!({"jsonrpc": "2.0", "id": id, "error": {"code": code, "message": msg}}),
        }
    }

    /// Dec 6 (mcp_server.py _one): a link maps or pins every dimension of what it reads; following
    /// a dimension added to the cube (or, Dec 7, removed from it) is not built, so restructure_cube add (and remove) is refused while
    /// another model's link reads the cube (the user, Dec 7: it stays refused). Checked before
    /// the 5b.1 plan pass too, so the refused add builds nothing (Dec 7: at full size it built the
    /// whole reshape, 30 s, before saying no).
    fn linked_add_refusal(&self, name: &str, args: &serde_json::Map<String, Value>, i: usize) -> Option<Value> {
        let has = |k: &str| args.get("steps").and_then(|s| s.as_array()).is_some_and(|s| s.iter().any(|x| x.as_object().is_some_and(|o| o.contains_key(k))));
        let adds = has("add");
        if name != "restructure_cube" || self.models.len() < 2 || !(adds || has("remove")) {
            return None;
        }
        let names = self.names();
        let probe = json!({"kind": "cube", "from": args.get("cube").cloned().unwrap_or(Value::Null)});
        let mut held = Vec::new();
        for n in (0..self.models.len()).filter(|&n| n != i) {
            let links = self.models[n].0.with(|m| m.doc_links());
            for link in links.as_array().into_iter().flatten() {
                if link["model"].as_str().is_some_and(|m| normalise(m) == normalise(&names[i])) && crate::renames::link_reads(link, &probe) {
                    held.push(format!("{}: {}", names[n], link["name"].as_str().unwrap_or_default()));
                }
            }
        }
        if held.is_empty() {
            return None;
        }
        let shown = args.get("cube").map(crate::compile::py_str_pub).unwrap_or_default();
        Some(json!({"error": "StructureError",
                    "problem": format!("Links in other models read cube '{shown}', so a dimension cannot be {} it yet.", if adds { "added to" } else { "removed from" }),
                    "valid_options": held,
                    "suggestion": if adds { "Delete those links first, or add the dimension to a copy of the cube (add_cube)." }
                                  else { "Delete those links first, then remove the dimension." }}))
    }

    fn call(&mut self, message: &Value, id: &Value, params: &Value) -> Option<Value> {
        let name = params["name"].as_str().unwrap_or("").to_string();
        if name == "audit" && std::env::var("NIISA_AUDIT").is_ok_and(|v| v == "1") {
            // The plain check on a model's live state, after the writes and commits it served
            // (docs/plain-check.md). Not a tool agents see: tests and the gate turn it on.
            let args = params["arguments"].as_object().cloned().unwrap_or_default();
            let i = match self.pick(args.get("model")) {
                Ok(i) => i,
                Err(v) => return Some(json!({"jsonrpc": "2.0", "id": id, "result": tool_error(v, true)})),
            };
            let n = |k: &str, d: u64| args.get(k).and_then(|v| v.as_u64()).unwrap_or(d);
            let r = self.models[i].0.audit(n("sample", 1000) as usize, n("seed", 1));
            let bad = r["ok"] != true;
            return Some(json!({"jsonrpc": "2.0", "id": id, "result": tool_error(r, bad)}));
        }
        let known = self.spec["tools"].as_array().unwrap().iter().any(|t| t["name"] == name.as_str());
        if !known {
            return Some(json!({"jsonrpc": "2.0", "id": id, "error": {"code": -32602, "message": format!("Unknown tool '{name}'.")}}));
        }
        let args = params["arguments"].as_object().cloned().unwrap_or_default();
        let answer = |v: Value, e: bool| Some(json!({"jsonrpc": "2.0", "id": id, "result": tool_error(v, e)}));
        if let Some(refusal) = self.safe_refusal(&name, &args) {
            return answer(refusal, true);
        }
        let rights = match self.caller_rights() {
            Ok(r) => r,
            Err(v) => return answer(v, true),
        };
        if name == "guide" {
            // Any connected session may read the guide: it holds no model's data.
            return match crate::server::check_args(&self.spec, &name, &args) {
                Some(err) => answer(err, true),
                None => match crate::guide::answer(&args) {
                    Ok(v) => answer(v, false),
                    Err(v) => answer(v, true),
                },
            };
        }
        if let Some(refusal) = self.server_tool_refusal(&rights, &name, &args) {
            return answer(refusal, true);
        }
        if crate::access::ADMIN_TOOLS.contains(&name.as_str()) {
            if let Some(err) = crate::server::check_args(&self.spec, &name, &args) {
                return answer(err, true);
            }
            return match self.admin_tool(&rights, &name, &args) {
                Ok(v) => answer(v, false),
                Err(v) => answer(v, true),
            };
        }
        if name == "server_log" {
            if let Some(err) = crate::server::check_args(&self.spec, &name, &args) {
                return answer(err, true);
            }
            if let Some(l) = args.get("level").filter(|l| !l.is_null()) {
                if l.as_str().and_then(log::Level::parse).is_none() {
                    return answer(api_error(format!("level must be debug, info, warn or error, not {}.", crate::write::py_repr(l)),
                                            vec!["debug".into(), "info".into(), "warn".into(), "error".into()], "Leave level out to see every level."), true);
                }
            }
            let mut v = log::read(&args);
            if !self.unavailable.is_empty() {
                v["unavailable"] = json!(self.unavailable_list());
            }
            return answer(v, false);
        }
        if matches!(name.as_str(), "create_model" | "rename_model" | "copy_to_model" | "delete_model" | "restore_model" | "export_model" | "import_model") {
            if let Some(err) = crate::server::check_args(&self.spec, &name, &args) {
                return answer(err, true);
            }
            let done = match name.as_str() {
                "create_model" => self.create_model(&args),
                "rename_model" => self.rename_model(&args),
                "delete_model" => self.delete_model(&args),
                "restore_model" => self.restore_model(&args),
                "export_model" => self.export_model(&args),
                "import_model" => self.import_model(&args),
                _ => self.copy_to_model(&args),
            };
            return match done {
                Ok(v) => answer(v, false),
                Err(v) => answer(v, true),
            };
        }
        let mut args = args;
        let given = args.shift_remove("model");
        if self.lists_models(&name, &given, &args) {
            return answer(self.models_overview_for(&rights), false);
        }
        let given = self.function_model(&name, given);
        let i = match self.pick_for(&rights, given.as_ref()) {
            Ok(i) => i,
            Err(v) => return answer(v, true),
        };
        if let Some(refusal) = self.access_refusal(&rights, i, &name, &args) {
            return answer(refusal, true);
        }
        // 8b: save_link is checked against its source model (mcp_server.py _link_problem)
        if name == "save_link" {
            if let Some(problem) = self.link_problem(i, args.get("link")) {
                return answer(problem, true);
            }
        }
        // Dec 6: an add to a cube another model's link reads (the Rust server took it, and after an
        // add of a dimension with several elements the link stopped following the cube's cells).
        if let Some(refusal) = self.linked_add_refusal(&name, &args, i) {
            return answer(refusal, true);
        }
        if let Some(refusal) = self.away_refusal(i, &name, &args) {
            return answer(refusal, true);
        }
        // 8b: a delete is refused while another model's link pins the element
        if matches!(name.as_str(), "delete_element" | "delete_cube" | "delete_dimension" | "delete_attribute") && self.models.len() > 1 {
            let names = self.names();
            let what = match name.as_str() { "delete_element" => "element", "delete_cube" => "cube", "delete_attribute" => "attribute", _ => "dimension" };
            let probe = if name == "delete_element" || name == "delete_attribute" {
                json!({"kind": what, "dimension": args.get("dimension").cloned().unwrap_or(Value::Null), "from": args.get(what).cloned().unwrap_or(Value::Null)})
            } else {
                json!({"kind": what, "from": args.get(what).cloned().unwrap_or(Value::Null)})
            };
            let mut held = Vec::new();
            for n in (0..self.models.len()).filter(|&n| n != i) {
                let links = self.models[n].0.with(|m| m.doc_links());
                for link in links.as_array().into_iter().flatten() {
                    if link["model"].as_str().is_some_and(|m| normalise(m) == normalise(&names[i])) && crate::renames::link_reads(link, &probe) {
                        held.push(format!("{}: {}", names[n], link["name"].as_str().unwrap_or_default()));
                    }
                }
            }
            if !held.is_empty() {
                let shown = args.get(what).map(crate::compile::py_str_pub).unwrap_or_default();
                return answer(json!({"error": "StructureError", "problem": format!("Links in other models read '{shown}', so it cannot be deleted yet."),
                                     "valid_options": held, "suggestion": "Change those links (their pins) first, then delete it."}), true);
            }
        }
        // 0.2 item 10 (the user, Dec 29): a ready-to-file issue, from what this caller may read
        if name == "report_issue" {
            if let Some(err) = crate::server::check_args(&self.spec, &name, &args) {
                return answer(err, true);
            }
            return match self.report_issue(&rights, i, &args) {
                Ok(v) => answer(v, false),
                Err(v) => answer(v, true),
            };
        }
        // 8b.1: renames this commit makes, for the links of other models that read them
        let renames = if name == "commit_sandbox" && self.models.len() > 1 {
            let sb = args.get("sandbox").cloned().unwrap_or(Value::Null);
            self.models[i].0.with(|m| m.sandbox_renames(&sb))
        } else {
            Vec::new()
        };
        self.give_roles(&rights, i, &mut args);
        let mut forwarded = message.clone();
        forwarded["params"]["arguments"] = Value::Object(args);
        let peered = matches!(name.as_str(), "commit_sandbox" | "load_dimension" | "load_cube" | "batch") && self.models.len() > 1;
        if peered {
            self.give_peers(i);
        }
        let mut r = self.models[i].0.handle(&forwarded);
        if peered {
            self.models[i].0.set_peers(None);
        }
        if !renames.is_empty() {
            if let Some(resp) = r.as_mut().filter(|resp| resp["result"]["isError"] == false) {
                let followed = self.links_follow(i, &renames);
                if !followed.is_empty() {
                    if let Some(mut v) = resp["result"]["content"][0]["text"].as_str().and_then(|t| serde_json::from_str::<Value>(t).ok()) {
                        v["links_followed"] = json!(followed);
                        resp["result"]["content"][0]["text"] = json!(v.to_string());
                    }
                }
            }
        }
        if name == "explain_cell" {
            if let Some(r) = r.as_mut() {
                self.link_sources(i, r);
            }
        }
        self.filter_answer(&rights, i, &name, &mut r);
        self.warn_in(&rights, i, &name, &mut r);
        r
    }

    // ---- Rights (milestone 10 step 2, docs/identity-and-access.md) ----

    fn caller_rights(&self) -> Result<crate::access::Rights, Value> {
        self.access.for_caller()
    }

    fn denied(rights: &crate::access::Rights, problem: String) -> Value {
        json!({"error": "AccessDenied", "problem": format!("{problem} (principal '{}').", rights.principal), "valid_options": [],
               "suggestion": "Ask a server admin to grant one of this principal's roles that right: niisa grant ROLE MODEL[/CUBE] RIGHT."})
    }

    fn visible_models(&self, rights: &crate::access::Rights) -> Vec<String> {
        self.names().into_iter().filter(|n| rights.sees_model(n)).collect()
    }

    fn no_model(&self, rights: &crate::access::Rights, given: Option<&Value>) -> Value {
        let problem = match given.and_then(Value::as_str).filter(|g| !g.is_empty()) {
            Some(g) => format!("There is no model '{g}'."),
            None => "There is no model this principal may use on this server.".into(),
        };
        api_error(problem, self.visible_models(rights), "describe_model without model lists the models; create_model makes one.")
    }

    /// pick, as the caller sees the server: a model it may not see answers as one that does not exist.
    fn pick_for(&self, rights: &crate::access::Rights, given: Option<&Value>) -> Result<usize, Value> {
        if rights.all {
            return self.pick(given);
        }
        let named = given.and_then(Value::as_str).filter(|g| !g.is_empty());
        match self.pick(given) {
            Ok(i) if rights.sees_model(&self.names()[i]) => Ok(i),
            Ok(_) => Err(self.no_model(rights, given)),
            Err(_) if named.is_some_and(|g| !rights.sees_model(g)) => Err(self.no_model(rights, given)),
            Err(mut e) => {
                if let Some(o) = e.get_mut("valid_options").and_then(Value::as_array_mut) {
                    o.retain(|n| n.as_str().is_some_and(|n| rights.sees_model(n)));
                }
                Err(e)
            }
        }
    }

    fn models_overview_for(&self, rights: &crate::access::Rights) -> Value {
        let mut v = self.models_overview(rights);
        if !rights.all {
            if let Some(list) = v.get_mut("models").and_then(Value::as_array_mut) {
                list.retain(|m| m["name"].as_str().is_some_and(|n| rights.sees_model(n)));
            }
            if let Some(list) = v.get_mut("unavailable").and_then(Value::as_array_mut) {
                list.retain(|m| m["name"].as_str().is_some_and(|n| rights.sees_model(n)));
            }
        }
        v
    }

    /// The server tools (server admins only) and the two model tools checked before a model is
    /// picked: export_model (admin on it) and copy_to_model (read on the source, admin on the target).
    fn server_tool_refusal(&self, rights: &crate::access::Rights, name: &str, args: &Map<String, Value>) -> Option<Value> {
        use crate::access::{Class, Right};
        if rights.all {
            return None;
        }
        let class = self.spec["access"][name].as_str().and_then(Class::parse).unwrap_or(Class::Server);
        match name {
            "export_model" | "copy_to_model" => {
                let i = match self.pick_for(rights, args.get("model")) {
                    Ok(i) => i,
                    Err(v) => return Some(v),
                };
                let model = self.names()[i].clone();
                if name == "export_model" {
                    return (rights.model(&model) < Right::Admin).then(|| Self::denied(rights, format!("export_model needs admin on model '{model}'")));
                }
                if let Some(c) = args.get("cube").and_then(Value::as_str).filter(|c| !c.is_empty()) {
                    if !rights.sees_cube(&model, c) {
                        return Some(self.no_cube(rights, i, c));
                    }
                }
                let to = match self.pick_for(rights, args.get("to_model")) {
                    Ok(t) => self.names()[t].clone(),
                    Err(v) => return Some(v),
                };
                (rights.model(&to) < Right::Admin).then(|| Self::denied(rights, format!("copy_to_model needs admin on model '{to}', the one it copies into")))
            }
            _ if class == Class::Server => Some(Self::denied(rights, format!("{name} needs a server admin"))),
            _ => None,
        }
    }

    /// The access store's tools (milestone 10 step 3), for server admins: list it, or change it
    /// as the command line does (access.rs), each change logged as made by the caller.
    /// Access control is off for this session: a models folder with no access store, and no token.
    fn access_off(&self) -> bool {
        self.access.folder().is_some_and(crate::access::is_off) && crate::sessions::caller().0["token"].is_null()
    }

    fn admin_tool(&self, rights: &crate::access::Rights, name: &str, args: &Map<String, Value>) -> Result<Value, Value> {
        use crate::access;
        let Some(folder) = self.access.folder().map(Path::to_path_buf) else {
            return Err(api_error("This server serves one model, so it has no access store.".into(), vec![],
                                 "Start niisa with --models FOLDER to say who may do what."));
        };
        let text = |k: &str| args.get(k).and_then(Value::as_str).filter(|t| !t.is_empty());
        let list = |k: &str| args.get(k).and_then(Value::as_array).map(|a| a.iter().filter_map(|x| x.as_str().map(String::from)).collect::<Vec<_>>());
        let refused = |problem: String| api_error(problem, vec![], "list_access shows the principals, roles, grants and tokens.");
        if name == "list_access" {
            let store = access::load_for_change(&folder).map_err(refused)?;
            let mut v = json!({"access": store.shown(&access::last_used(&folder))});
            if !access::store_path(&folder).exists() {
                v["note"] = json!(access::OFF_NOTE);
                v["turn_on"] = json!(access::off_suggestion(&rights.principal));
            }
            return Ok(v);
        }
        if !access::store_path(&folder).exists() && !(name == "create_principal" && args.get("turn_on") == Some(&Value::Bool(true))) {
            return Err(json!({"error": "AccessControlOff", "problem": access::OFF_NOTE, "valid_options": [],
                              "suggestion": access::off_suggestion(&rights.principal)}));
        }
        let by = rights.principal.clone();
        if name == "create_token" {
            let days = access::parse_expiry(text("expires")).map_err(refused)?;
            let mut secret = String::new();
            let what = access::change(&folder, &by, |st| {
                let (s, what) = st.create_token(text("principal").unwrap_or(""), list("models"), text("ceiling"), days, &by)?;
                secret = s;
                Ok(what)
            }).map_err(refused)?;
            return Ok(json!({"token": secret, "id": what["id"], "principal": what["principal"], "models": what["models"], "ceiling": what["ceiling"],
                             "expires": what["expires"],
                             "note": "Shown once: niisa keeps only its hash. The agent gives it with niisa connect --token (or, over HTTP, Authorization: Bearer)."}));
        }
        let what = access::change(&folder, &by, |st| match name {
            "create_principal" if crate::api::truthy(args.get("remove")) => st.remove_principal(text("name").unwrap_or("")),
            "create_principal" => st.set_principal(text("name").unwrap_or(""), list("roles"), text("kind")),
            "grant" => st.set_grant(text("role").unwrap_or(""), text("model").unwrap_or(""), text("cube"), text("right").unwrap_or("")),
            "revoke" => st.remove_grant(text("role").unwrap_or(""), text("model").unwrap_or(""), text("cube")),
            _ => st.revoke_token(text("id").unwrap_or("")),
        }).map_err(refused)?;
        Ok(json!({"done": what}))
    }

    fn no_cube(&self, rights: &crate::access::Rights, i: usize, cube: &str) -> Value {
        let model = self.names()[i].clone();
        let cubes: Vec<String> = self.models[i].0.with(|m| m.cube_names()).into_iter().filter(|c| rights.sees_cube(&model, c)).collect();
        json!({"error": "ModelError", "problem": format!("There is no cube '{cube}'."), "valid_options": cubes, "suggestion": "Use one of the model's cubes."})
    }

    /// A call on model i the caller may not make, or None: its tool's access class, the cube it
    /// names, the sandbox's owner, and at commit what the sandbox changes. batch: each call in it.
    fn access_refusal(&self, rights: &crate::access::Rights, i: usize, tool: &str, args: &Map<String, Value>) -> Option<Value> {
        use crate::access::{Class, Right};
        if rights.all {
            return None;
        }
        let model = self.names()[i].clone();
        if tool == "batch" {
            // Refused as a whole before any call runs, naming the first call refused.
            return args.get("calls").and_then(Value::as_array).into_iter().flatten().enumerate().find_map(|(k, c)| {
                let inner = c["arguments"].as_object().cloned().unwrap_or_default();
                let mut r = self.access_refusal(rights, i, c["tool"].as_str().unwrap_or(""), &inner)?;
                r["problem"] = json!(format!("Call {}: {}", k + 1, r["problem"].as_str().unwrap_or("")));
                Some(r)
            });
        }
        if self.spec["access"][tool].as_str() == Some("anyone") {
            return None; // guide; a batch refuses it as a tool it does not take
        }
        let class = self.spec["access"][tool].as_str().and_then(Class::parse).unwrap_or(Class::Server);
        let cube: Option<String> = if tool == "export" {
            args.get("name").and_then(Value::as_str).filter(|_| matches!(args.get("what").and_then(Value::as_str), Some("cube") | Some("rules"))).map(String::from)
        } else {
            args.get("cube").and_then(Value::as_str).filter(|c| !c.is_empty()).map(String::from)
        };
        if let Some(c) = &cube {
            if !rights.sees_cube(&model, c) {
                return Some(self.no_cube(rights, i, c));
            }
        }
        let writes_file = tool == "export" && args.get("file").is_some_and(|f| !f.is_null());
        let reverts = tool == "create_sandbox" && args.get("revert_version").is_some_and(|v| !v.is_null());
        let needs = match class {
            Class::Server => return Some(Self::denied(rights, format!("{tool} needs a server admin"))),
            Class::Admin => Right::Admin,
            Class::Write => Right::Write,
            Class::Read if writes_file => Right::Write,
            Class::Read => Right::Read,
        };
        let needs = if reverts { Right::Admin } else { needs };
        // step 5b: a right of maintain on the dimension lets a writer change its elements
        let maintain = needs == Right::Admin && !reverts && rights.model(&model) < Right::Admin && rights.anywhere(&model) >= Right::Write
            && crate::rights::maintain_dimension(tool, args).is_some_and(|d| self.maintains(rights, i, &d));
        let needs = if maintain { Right::Write } else { needs };
        // step 5d: a private subset is its owner's, saved with read on the model
        let needs = if crate::rights::private_save(tool, args) { Right::Read } else { needs };
        let (has, on) = match (&cube, needs) {
            (_, Right::Admin) => (rights.model(&model), format!("model '{model}'")),
            (Some(c), _) => (rights.cube(&model, c), format!("cube '{c}' of model '{model}'")),
            (None, Right::Write) => (rights.anywhere(&model), format!("model '{model}' or one of its cubes")),
            (None, _) => (rights.anywhere(&model), format!("model '{model}'")),
        };
        if has < needs {
            let what = if reverts { "create_sandbox with revert_version".to_string() } else { tool.to_string() };
            return Some(Self::denied(rights, format!("{what} needs {} on {on}; this principal has {}", needs.name(), has.name())));
        }
        // A sandbox belongs to the principal that opened it. A model admin may also read, check,
        // commit or discard it (a manager reviewing workers), but only its owner writes into it.
        for key in ["sandbox", "from_sandbox", "against"] {
        let sandbox = args.get(key).and_then(Value::as_str).filter(|s| !s.is_empty());
        if let Some((cubes, structure, by)) = sandbox.and_then(|sb| self.models[i].0.with(|m| m.sandbox_reach(sb))) {
            let owner = by["principal"].as_str().unwrap_or("");
            let admin = rights.model(&model) == Right::Admin;
            if !owner.eq_ignore_ascii_case(&rights.principal) && !(admin && Self::admin_may_use(&self.spec, tool)) {
                let why = if admin { "only its owner writes into it" } else { "only its owner and a model admin use it" };
                return Some(Self::denied(rights, format!("Sandbox '{}' belongs to '{owner}': {why}", sandbox.unwrap_or(""))));
            }
            if tool == "commit_sandbox" {
                // Rights may have changed since the writes: checked again here.
                if !structure.is_empty() && !admin && !self.maintain_only(rights, i, &structure) {
                    return Some(Self::denied(rights, format!("The sandbox changes the structure of model '{model}', so committing it needs admin there")));
                }
                if let Some(c) = cubes.iter().find(|c| rights.cube(&model, c) < Right::Write) {
                    return Some(Self::denied(rights, format!("The sandbox writes cells of cube '{c}', and committing them needs write there; this principal has {}", rights.cube(&model, c).name())));
                }
            }
        }
        }
        None
    }

    /// mcp_server.py _maintains: whether one of the caller's roles has a right of maintain on the
    /// dimension in the committed model (security step 5b).
    fn maintains(&self, rights: &crate::access::Rights, i: usize, dimension: &str) -> bool {
        let roles: Vec<String> = rights.roles_in(&self.names()[i], &[]).into_iter().map(|(r, _)| normalise(&r)).collect();
        let Some(doc) = self.models[i].0.with(|m| m.base_doc()) else { return false };
        doc["dimensions"].as_array().into_iter().flatten().filter(|d| d["name"].as_str().is_some_and(|n| normalise(n) == normalise(dimension)))
            .flat_map(|d| d["grants"].as_array().cloned().unwrap_or_default())
            .any(|g| g["role"].as_str().is_some_and(|r| roles.contains(&normalise(r))) && g["right"] == "maintain"
                 && ["element", "subset", "attribute"].iter().all(|k| g.get(*k).is_none()))
    }

    /// mcp_server.py _maintain_only: whether every structure operation of a sandbox changes
    /// elements of a dimension the caller maintains (step 5b).
    fn maintain_only(&self, rights: &crate::access::Rights, i: usize, ops: &[Value]) -> bool {
        let dim_of = |op: &Value| -> Option<String> {
            let kind = op["op"].as_str().unwrap_or_default();
            if matches!(kind, "add_elements" | "move_element" | "delete_element" | "restore_element")
                || (matches!(kind, "rename" | "relink") && op["kind"] == "element") {
                return op["dimension"].as_str().map(String::from);
            }
            let t = op["target"].as_object().filter(|_| kind == "set_metadata")?;
            (t.len() == 2 && t.contains_key("dimension") && t.contains_key("element")).then(|| t["dimension"].as_str().map(String::from)).flatten()
        };
        !ops.is_empty() && ops.iter().all(|op| dim_of(op).is_some_and(|d| self.maintains(rights, i, &d)))
    }

    /// Security step 1c: the caller's roles, for the model to work out what it may see. A value a
    /// client sent under that name is never passed on.
    /// report_issue: the model's shape as this caller may see it, the call (given, or the session's
    /// last refused one), the cells it touched when asked, and for server admins the log's latest
    /// warnings and errors.
    fn report_issue(&mut self, rights: &crate::access::Rights, i: usize, args: &Map<String, Value>) -> Result<Value, Value> {
        let summary = args.get("summary").and_then(Value::as_str).filter(|s| !s.trim().is_empty())
            .ok_or_else(|| api_error("Say what happened in summary: what you asked, what you expected, what niisa did.".into(), vec![], "Pass summary, and call or last_error."))?;
        let flag = |k: &str| crate::api::truthy(args.get(k));
        let call = match args.get("call").filter(|c| c.is_object()) {
            Some(c) => Some(c.clone()),
            None if args.get("last_error") != Some(&Value::Bool(false)) => crate::report::last(),
            None => None,
        };
        let mut dargs = Map::new();
        dargs.insert("document".into(), json!(true));
        self.give_roles(rights, i, &mut dargs);
        let (described, err) = self.tool(i, "describe_model", Value::Object(dargs));
        if err {
            return Err(described);
        }
        let values = match (&call, flag("include_values")) {
            (Some(c), true) => {
                let cells = crate::report::cells_of(&c["arguments"]);
                match c["arguments"]["cube"].as_str() {
                    Some(cube) if !cells.is_empty() => {
                        let mut r = Map::new();
                        r.insert("cube".into(), json!(cube));
                        r.insert("cells".into(), json!(cells));
                        if let Some(sb) = c["arguments"].get("sandbox").filter(|s| !s.is_null()) {
                            r.insert("sandbox".into(), sb.clone());
                        }
                        self.give_roles(rights, i, &mut r);
                        Some(self.tool(i, "read_cells", Value::Object(r)).0)
                    }
                    _ => None,
                }
            }
            _ => None,
        };
        let model = self.names()[i].clone();
        let log = rights.all.then(|| {
            let mut q = Map::new();
            q.insert("level".into(), json!("warn"));
            q.insert("limit".into(), json!(20));
            crate::log::read(&q)
        });
        let folder = crate::access::folder();
        Ok(crate::report::build(crate::report::Parts {
            model: &model, summary, title: args.get("title").and_then(Value::as_str).filter(|t| !t.is_empty()), call,
            doc: &described["document"], include_elements: flag("include_elements"), values, log,
        }, folder.as_deref()))
    }

    fn give_roles(&self, rights: &crate::access::Rights, i: usize, args: &mut Map<String, Value>) {
        args.shift_remove(crate::rights::VIEWER_KEY);
        args.shift_remove(crate::rights::ADMIN_KEY);
        args.shift_remove(crate::rights::HIDDEN_KEY);
        args.shift_remove(crate::rights::PRINCIPAL_KEY);
        if rights.element_roles().is_some() {
            // step 5d: whose private subsets it sees
            args.insert(crate::rights::PRINCIPAL_KEY.into(), json!(rights.principal));
            // only the roles with a right in this model, each with the cubes it cannot read
            let cubes = self.models[i].0.with(|m| m.cube_names());
            let (roles, hidden): (Vec<String>, Vec<Vec<String>>) = rights.roles_in(&self.names()[i], &cubes).into_iter().unzip();
            args.insert(crate::rights::VIEWER_KEY.into(), json!(roles));
            if hidden.iter().any(|h| !h.is_empty()) {
                args.insert(crate::rights::HIDDEN_KEY.into(), json!(hidden));
            }
            // security step 4b: a model admin writes the cells rights rules read
            if rights.model(&self.names()[i]) == crate::access::Right::Admin {
                args.insert(crate::rights::ADMIN_KEY.into(), json!(true));
            }
        }
    }

    /// Whether a model admin may call `tool` on a sandbox someone else opened: anything that
    /// reads it, checks it, commits it, discards it or copies it, not a write into it.
    fn admin_may_use(spec: &Value, tool: &str) -> bool {
        spec["access"][tool].as_str() == Some("read")
            || matches!(tool, "diff_sandbox" | "validate_sandbox" | "refresh_sandbox" | "commit_sandbox" | "discard_sandbox" | "create_sandbox")
    }

    /// What the caller may not see taken out of an answer: cubes it cannot read (describe_model,
    /// explain_cell's inputs, activity's cells), and sandboxes not its own unless it is model admin.
    /// mcp_server.py _reads_link_source: whether the caller may read the cube link `link` of
    /// model i reads (step 5c): rights on it, and some such role with no dimension of it hidden
    /// by a right of none there.
    fn reads_link_source(&self, rights: &crate::access::Rights, i: usize, link: &str) -> bool {
        let key = |s: &str| normalise(s);
        let Some(doc) = self.models[i].0.with(|m| m.base_doc()) else { return false };
        let Some(found) = doc["links"].as_array().into_iter().flatten().find(|l| l["name"].as_str().is_some_and(|n| key(n) == key(link))) else { return false };
        let (src_model, src_cube) = (found["model"].as_str().unwrap_or_default(), found["cube"].as_str().unwrap_or_default());
        let names = self.names();
        let Some(j) = names.iter().position(|n| key(n) == key(src_model)) else { return false };
        let Some(src) = self.models[j].0.with(|m| m.base_doc()) else { return false };
        let Some(cube) = src["cubes"].as_array().into_iter().flatten().find(|c| c["name"].as_str().is_some_and(|n| key(n) == key(src_cube))) else { return false };
        let cname = cube["name"].as_str().unwrap_or_default();
        if !rights.sees_cube(&names[j], cname) {
            return false;
        }
        if rights.element_roles().is_none() {
            return true;
        }
        let dims: Vec<String> = cube["dimensions"].as_array().into_iter().flatten().filter_map(|d| d.as_str().map(key)).collect();
        let grants: Vec<Value> = src["dimensions"].as_array().into_iter().flatten()
            .filter(|d| d["name"].as_str().is_some_and(|n| dims.contains(&key(n))))
            .flat_map(|d| d["grants"].as_array().cloned().unwrap_or_default()).collect();
        rights.roles_in(&names[j], &[cname.to_string()]).into_iter().filter(|(_, hidden)| hidden.is_empty()).any(|(role, _)| {
            !grants.iter().any(|g| g["role"].as_str().is_some_and(|r| key(r) == key(&role)) && g["right"] == "none"
                               && ["element", "subset", "attribute"].iter().all(|k| g.get(*k).is_none()))
        })
    }

    fn filter_answer(&self, rights: &crate::access::Rights, i: usize, tool: &str, r: &mut Option<Value>) {
        use crate::access::Right;
        if rights.all || !matches!(tool, "describe_model" | "explain_cell" | "activity") {
            return;
        }
        let Some(resp) = r.as_mut().filter(|resp| resp["result"]["isError"] == false) else { return };
        let Some(mut v) = resp["result"]["content"][0]["text"].as_str().and_then(|t| serde_json::from_str::<Value>(t).ok()) else { return };
        let model = self.names()[i].clone();
        let sees = |c: &Value| c.as_str().is_none_or(|c| rights.sees_cube(&model, c));
        let keep_named = |list: Option<&mut Value>| {
            if let Some(list) = list.and_then(Value::as_array_mut) {
                list.retain(|c| sees(&c["name"]));
            }
        };
        match tool {
            "describe_model" => {
                keep_named(v.get_mut("cubes"));
                for c in v.get_mut("cubes").and_then(Value::as_array_mut).into_iter().flatten() {
                    // step 5c: a link's definition only to a reader of its source
                    if c["link"].is_object() && !self.reads_link_source(rights, i, c["name"].as_str().unwrap_or_default()) {
                        c["link"] = json!({"note": LINK_HIDDEN});
                    }
                }
                keep_named(v.get_mut("document").and_then(|d| d.get_mut("cubes")));
                if rights.model(&model) < Right::Admin {
                    let mine: Vec<String> = self.models[i].0.with(|m| m.sandbox_details()).into_iter()
                        .filter(|d| d["by"]["principal"].as_str().is_some_and(|p| p.eq_ignore_ascii_case(&rights.principal)))
                        .flat_map(|d| [d["id"].as_str().map(String::from), d["name"].as_str().map(String::from)]).flatten().collect();
                    if let Some(list) = v.get_mut("open_sandboxes").and_then(Value::as_array_mut) {
                        list.retain(|s| {
                            let key = s.as_str().map(String::from).or_else(|| s["id"].as_str().map(String::from)).unwrap_or_default();
                            let name = s["name"].as_str().unwrap_or("");
                            mine.iter().any(|m| *m == key || (!name.is_empty() && m == name))
                        });
                    }
                }
            }
            "explain_cell" => {
                let mut hidden = 0;
                for key in ["inputs", "top_contributors"] {
                    if let Some(list) = v.get_mut(key).and_then(Value::as_array_mut) {
                        let before = list.len();
                        list.retain(|x| sees(&x["cube"]));
                        if key == "inputs" {
                            hidden += before - list.len();
                        }
                    }
                }
                if hidden > 0 {
                    v["inputs_you_cannot_read"] = json!(v["inputs_you_cannot_read"].as_u64().unwrap_or(0) + hidden as u64);
                }
            }
            _ => {
                for c in v.get_mut("commits").and_then(Value::as_array_mut).into_iter().flatten() {
                    if let Some(cells) = c.get_mut("cells").and_then(Value::as_array_mut) {
                        cells.retain(|x| sees(&x["cube"]));
                    }
                }
            }
        }
        resp["result"]["content"][0]["text"] = json!(v.to_string());
    }

    /// describe_model without model on a server of several models: the list of them.
    fn lists_models(&self, name: &str, given: &Option<Value>, args: &Map<String, Value>) -> bool {
        let blank = matches!(given, None | Some(Value::Null)) || given.as_ref().is_some_and(|g| g == "");
        blank && (self.models.len() != 1 || !self.unavailable.is_empty()) && name == "describe_model" && !crate::api::truthy(args.get("sandbox"))
    }

    fn models_overview(&self, rights: &crate::access::Rights) -> Value {
        let models = self.listed(Some(rights));
        let mut out = json!({"models": models,
                             "note": "This server holds several models: pass model to every tool, e.g. describe_model with model. \
                                      links are what each model reads from others: from_model and from_cube."});
        if !self.unavailable.is_empty() {
            out["unavailable"] = json!(self.unavailable.iter().map(|u| json!({"name": u.name, "state": u.state(), "problem": u.problem})).collect::<Vec<_>>());
        }
        if self.opts.safe {
            out["server_mode"] = json!(format!("safe: {SAFE_NOTE}"));
        }
        out
    }

    /// list_functions without model: the first model's (the same for every model).
    fn function_model(&self, name: &str, given: Option<Value>) -> Option<Value> {
        if name == "list_functions" && given.as_ref().is_none_or(|g| g.is_null() || g.as_str() == Some("")) && !self.models.is_empty() {
            Some(json!(self.names()[0]))
        } else {
            given
        }
    }

    /// A shared read (`can_share`): the model it reads and the message as that model gets it, or
    /// the hub's own answer (a refusal, or the list of models).
    fn read_route(&self, message: &Value) -> Result<(usize, Value), Value> {
        let params = &message["params"];
        let name = params["name"].as_str().unwrap_or("").to_string();
        let mut args = params["arguments"].as_object().cloned().unwrap_or_default();
        if let Some(refusal) = self.safe_refusal(&name, &args) {
            return Err(tool_error(refusal, true));
        }
        let rights = self.caller_rights().map_err(|v| tool_error(v, true))?;
        if let Some(refusal) = self.server_tool_refusal(&rights, &name, &args) {
            return Err(tool_error(refusal, true));
        }
        let given = args.shift_remove("model");
        if self.lists_models(&name, &given, &args) {
            return Err(tool_error(self.models_overview_for(&rights), false));
        }
        let given = self.function_model(&name, given);
        let i = self.pick_for(&rights, given.as_ref()).map_err(|v| tool_error(v, true))?;
        if let Some(refusal) = self.access_refusal(&rights, i, &name, &args) {
            return Err(tool_error(refusal, true));
        }
        self.give_roles(&rights, i, &mut args);
        let mut forwarded = message.clone();
        forwarded["params"]["arguments"] = Value::Object(args);
        Ok((i, forwarded))
    }

    /// 5b.1 (docs/sandbox-rebuilds.md), with the hub alone: a structure call's plan pass on its
    /// model, recording the rebuild it needs. True when `build_planned` has one to make.
    pub fn plan_rebuild(&mut self, message: &Value) -> bool {
        if crate::server::no_plan() || message["method"] != "tools/call"
            || !crate::server::PLANNED_REBUILDS.contains(&message["params"]["name"].as_str().unwrap_or("")) {
            return false;
        }
        match self.read_route(message) {
            Ok((i, forwarded)) => {
                let args = forwarded["params"]["arguments"].as_object().cloned().unwrap_or_default();
                let name = forwarded["params"]["name"].as_str().unwrap_or("");
                self.linked_add_refusal(name, &args, i).is_none() && self.models[i].0.plan_rebuild(&forwarded)
            }
            Err(_) => false,
        }
    }

    /// 5b.1, with the hub shared with readers: make the rebuild `plan_rebuild` recorded.
    pub fn build_planned(&self, message: &Value) {
        if let Ok((i, _)) = self.read_route(message) {
            self.models[i].0.build_planned();
        }
    }

    /// Step B (docs/concurrency.md): plan a write beside readers, with the hub taken shared, for
    /// `handle` to take. Only load_data plans so far; anything else prepares nothing.
    pub fn prepare(&self, message: &Value) {
        if message["method"] != "tools/call" || message["params"]["name"] != "load_data" {
            return;
        }
        if let Ok((i, forwarded)) = self.read_route(message) {
            self.models[i].0.prepare(&forwarded);
        }
    }

    /// Take in, on every model, the sandboxes opened beside other calls (docs/create-sandbox-alongside.md):
    /// whoever takes the hub alone does this first (sessions.rs `hold`, `upgrade`).
    pub fn absorb_fresh(&mut self) {
        for (slot, _) in self.models.iter_mut() {
            slot.absorb_fresh();
        }
    }

    /// Whether `handle_read` can answer this message with the hub taken shared (docs/concurrency.md,
    /// step A): the protocol's own calls, and the read tools on a model (`Server::can_share`).
    pub fn can_share(&self, message: &Value) -> bool {
        match message["method"].as_str() {
            Some("initialize" | "ping" | "tools/list") => true,
            Some("tools/call") => {
                let name = message["params"]["name"].as_str().unwrap_or("");
                if !crate::server::SHARED_READS.contains(&name) && !crate::server::SHARED_WRITES.contains(&name) && name != "create_sandbox" {
                    return false;
                }
                match self.read_route(message) {
                    Ok((i, forwarded)) => self.models[i].0.can_share(&forwarded),
                    Err(_) => true,
                }
            }
            _ => false,
        }
    }

    /// `handle` for a message `can_share` allows, with the hub taken shared. It changes no
    /// model, so no link needs filling after it.
    pub fn handle_read(&self, message: &Value) -> Option<Value> {
        let id = message.get("id").filter(|i| !i.is_null())?.clone();
        if message["method"] != "tools/call" {
            let params = message.get("params").cloned().unwrap_or(json!({}));
            return Some(self.protocol(message["method"].as_str().unwrap_or(""), &params, &id));
        }
        let name = message["params"]["name"].as_str().unwrap_or("");
        match self.read_route(message) {
            Err(result) => Some(json!({"jsonrpc": "2.0", "id": id, "result": result})),
            Ok((i, forwarded)) => {
                let mut r = self.models[i].0.handle_read(&forwarded);
                if name == "explain_cell" {
                    if let Some(r) = r.as_mut() {
                        self.link_sources(i, r);
                    }
                }
                if let Ok(rights) = self.caller_rights() {
                    self.filter_answer(&rights, i, name, &mut r);
                    self.warn_in(&rights, i, name, &mut r);
                }
                r
            }
        }
    }

    /// explain_cell on a model with links (mcp_server.py _link_sources): each link cube cell
    /// read, and the cell itself if in a link cube, says which source cells it holds ("from").
    fn link_sources(&self, i: usize, response: &mut Value) {
        let links = self.models[i].0.with(|m| m.links());
        if links.is_empty() || response["result"]["isError"] != false {
            return;
        }
        let Some(mut e) = response["result"]["content"][0]["text"].as_str().and_then(|t| serde_json::from_str::<Value>(t).ok()) else { return };
        let sources = |cube: &Value, cell: &Value| -> Option<Value> {
            let link = links.iter().find(|l| cube.as_str().is_some_and(|c| normalise(c) == normalise(&l.name)))?;
            let s = self.source(i, link).ok()?;
            let rows = self.models[s].0.with(|m| m.link_rows(link)).ok()?;
            self.models[i].0.with(|m| m.link_sources(link, cell, &rows))
        };
        if let Some(inputs) = e.get_mut("inputs").and_then(|x| x.as_array_mut()) {
            for input in inputs.iter_mut() {
                if let Some(found) = sources(&input["cube"], &input["cell"]) {
                    input["from"] = found;
                }
            }
        }
        if let Some(found) = sources(&e["context"]["cube"], &e["cell"]) {
            e["linked_from"] = found;
        }
        response["result"]["content"][0]["text"] = json!(e.to_string());
    }

    fn create_model(&mut self, args: &Map<String, Value>) -> Result<Value, Value> {
        let Some(folder) = self.folder.clone() else {
            return Err(api_error("This server serves one model, so it cannot create others.".into(), vec![],
                                 "Start niisa with --models FOLDER to hold several models and create them through MCP."));
        };
        let name = self.check_name(&args["name"], None)?;
        let description = match args.get("description") {
            None | Some(Value::Null) => None,
            Some(Value::String(d)) => Some(d.clone()).filter(|d| !d.is_empty()),
            Some(other) => return Err(api_error(format!("description must be text, not {}.", crate::write::py_repr(other)), vec![],
                                                "Give the description as a string.")),
        };
        let dir = folder.join(&name);
        if dir.exists() {
            return Err(api_error(format!("The models folder already holds a folder named '{name}'."), self.names(),
                                 "Choose another name, or move that folder away."));
        }
        let tmp = folder.join(format!(".new-{}", std::process::id())); // made aside: there whole or not at all
        let _ = std::fs::remove_dir_all(&tmp);
        let made = crate::document::init_with(&tmp, &name, description.as_deref()).map_err(|e| e.to_string()).and_then(|_| crate::persist::publish(&tmp, &dir));
        if let Err(e) = made {
            let _ = std::fs::remove_dir_all(&tmp);
            return Err(api_error(e, vec![], "See the problem."));
        }
        let engine = dir.join("engine");
        let slot = crate::open_model(&engine, self.durable).map_err(|e| api_error(e, vec![], "See the problem."))?;
        self.models.push((slot, engine));
        log::event(log::Level::Info, "model_created", json!({"model": name, "dir": dir.display().to_string()}));
        Ok(json!({"model": name, "created": true, "models": self.names(),
                  "note": "An empty model. Build it in a sandbox: create_sandbox with model, add_dimension and add_cube, then commit_sandbox."}))
    }

    /// mcp_server.py _check_name.
    fn check_name(&self, name: &Value, keep: Option<usize>) -> Result<String, Value> {
        let text = name.as_str().filter(|n| good_name(n));
        let Some(text) = text else {
            return Err(api_error(format!("{} cannot name a model: use 1 to 64 letters, digits, spaces, '.', '-' or '_', \
starting with a letter or digit and not ending with a space or '.'.", crate::write::py_repr(name)), vec![],
                                 "Choose a name such as \"Sales Plan 2027\"."));
        };
        let names = self.names();
        if let Some((_, taken)) = names.iter().enumerate().find(|(i, n)| normalise(n) == normalise(text) && Some(*i) != keep) {
            return Err(api_error(format!("There is already a model '{taken}'."), names.clone(), "Choose another name."));
        }
        if let Some(u) = self.unavailable.iter().find(|u| normalise(&u.name) == normalise(text)) {
            return Err(api_error(format!("There is already a model '{}' (not served now: {}).", u.name, u.problem), names, "Choose another name."));
        }
        Ok(text.to_string())
    }

    /// The trash's models: in memory, or the folders under the models folder's .trash.
    /// Whether this server has a trash: one serving a models folder.
    pub fn has_trash(&self) -> bool {
        self.folder.is_some()
    }

    pub fn trash_names(&self) -> Vec<String> {
        if self.durable {
            let Some(dir) = self.folder.as_ref().map(|f| f.join(".trash")) else { return Vec::new() };
            let mut names: Vec<String> = std::fs::read_dir(&dir).into_iter().flatten().filter_map(|e| e.ok())
                .filter(|e| e.path().join("engine").join("api.json").exists()).filter_map(|e| e.file_name().into_string().ok()).collect();
            names.sort();
            names
        } else {
            self.trash.iter().map(|(n, _, _)| n.clone()).collect()
        }
    }

    /// mcp_server.py delete_model (8b): the model to the trash.
    fn delete_model(&mut self, args: &Map<String, Value>) -> Result<Value, Value> {
        let Some(folder) = self.folder.clone() else {
            return Err(api_error("This server serves one model, so it cannot delete it.".into(), vec![], "Start niisa with --models FOLDER to hold several models."));
        };
        let given = args.get("model");
        if matches!(given, None | Some(Value::Null)) || given.is_some_and(|g| g == "") {
            return Err(api_error("delete_model needs the model to delete.".into(), self.names(), "Name it with model."));
        }
        let i = self.pick(given)?;
        let name = self.names()[i].clone();
        let readers = self.read_by(i);
        if !readers.is_empty() {
            return Err(api_error(format!("Model '{name}' is read by links in other models, so it cannot be deleted yet."), readers,
                                 "Delete those links first (delete_link in each reading model), then delete it."));
        }
        let open = self.models[i].0.with(|m| m.open_sandboxes());
        if !open.is_empty() {
            let n = open.len();
            return Err(api_error(format!("Model '{name}' has {n} open sandbox{}; delete it when none are open.", if n != 1 { "es" } else { "" }),
                                 open, "Commit or discard them first."));
        }
        if self.models.len() == 1 {
            return Err(api_error(format!("'{name}' is the server's only model."), vec![name.clone()], "A server keeps at least one model."));
        }
        if self.trash_names().iter().any(|n| *n == name) {
            return Err(api_error(format!("The trash already holds a model '{name}'."), self.trash_names(), "Restore it, or rename this model first."));
        }
        let (slot, engine) = self.models.remove(i);
        if self.durable {
            drop(slot); // releases the lock
            let from = engine.parent().map(Path::to_path_buf).unwrap_or_else(|| engine.clone());
            let to = folder.join(".trash").join(&name);
            if let Err(e) = crate::persist::make_dir(&folder.join(".trash")).and_then(|_| crate::persist::move_dir(&from, &to)).or_else(|e| if from.exists() { Err(e) } else { eprintln!("niisa: {e}"); Ok(()) }) {
                let back = crate::open_model(&engine, true).map_err(|e| api_error(e, vec![], "See the problem."))?;
                self.models.insert(i, (back, engine));
                return Err(api_error(format!("Moving model '{name}' to the trash failed: {e}"), vec![], "See the problem."));
            }
        } else {
            self.trash.push((name.clone(), slot, engine));
        }
        self.filled.clear();
        self.drop_link_caches();
        self.fill_gen.clear();
        log::event(log::Level::Info, "model_deleted", json!({"model": name}));
        Ok(json!({"model": name, "deleted": true, "models": self.names(), "trash": self.trash_names(),
                  "note": "Moved to the trash with its data and history; restore_model brings it back."}))
    }

    /// mcp_server.py restore_model (8b): a model back from the trash.
    fn restore_model(&mut self, args: &Map<String, Value>) -> Result<Value, Value> {
        let Some(folder) = self.folder.clone() else {
            return Err(api_error("This server serves one model, so it has no trash.".into(), vec![], "Start niisa with --models FOLDER to hold several models."));
        };
        let given = args.get("model").and_then(|m| m.as_str()).unwrap_or_default().to_string();
        let names = self.trash_names();
        let Some(key) = names.iter().find(|n| normalise(n) == normalise(&given)).cloned() else {
            let shown = args.get("model").map(crate::compile::py_str_pub).unwrap_or_else(|| "None".into());
            return Err(api_error(format!("The trash holds no model '{shown}'."), if names.is_empty() { vec!["(the trash is empty)".into()] } else { names },
                                 "Name a model delete_model moved to the trash."));
        };
        if self.names().iter().any(|n| normalise(n) == normalise(&key)) {
            return Err(api_error(format!("There is a model '{key}' again, so the deleted one cannot come back under that name."), self.names(),
                                 "Rename the model that has the name now (rename_model), then restore."));
        }
        if self.durable {
            let (from, to) = (folder.join(".trash").join(&key), folder.join(&key));
            if to.exists() {
                return Err(api_error(format!("The models folder already holds a folder named '{key}'."), self.names(), "Move that folder away first."));
            }
            crate::persist::move_dir(&from, &to).map_err(|e| api_error(format!("Restoring model '{key}' failed: {e}"), vec![], "See the problem."))?;
            let engine = to.join("engine");
            let slot = crate::open_model(&engine, true).map_err(|e| api_error(e, vec![], "See the problem."))?;
            self.models.push((slot, engine));
        } else {
            let at = self.trash.iter().position(|(n, _, _)| *n == key).unwrap();
            let (_, slot, engine) = self.trash.remove(at);
            self.models.push((slot, engine));
        }
        self.filled.clear();
        self.drop_link_caches();
        self.fill_gen.clear();
        log::event(log::Level::Info, "model_restored", json!({"model": key}));
        Ok(json!({"model": key, "restored": true, "models": self.names()}))
    }

    /// The Explorer's Trash (the user, Dec 3): the deleted models, each with when it was deleted
    /// and its size on disk (a saving server; a memory-only one knows only the names).
    pub fn trash_list(&self) -> Value {
        let folder = self.folder.as_ref().map(|f| f.join(".trash"));
        let models: Vec<Value> = self.trash_names().into_iter().map(|name| {
            let at = folder.as_ref().filter(|_| self.durable).map(|f| f.join(&name));
            // Moving a folder into the trash changes its status time, not its modified time.
            let deleted = at.as_ref().and_then(|p| std::fs::metadata(p).ok()).map(|m| std::os::unix::fs::MetadataExt::ctime(&m));
            json!({"name": name, "deleted": deleted, "bytes": at.as_deref().map(folder_bytes)})
        }).collect();
        json!({"models": models, "kept_on_disk": self.durable, "multi": self.folder.is_some()})
    }

    /// The Explorer's Trash: restore a model, delete one for good, or empty the trash. Deleting
    /// removes the model's folder with its data and history; it cannot be undone.
    pub fn trash_action(&mut self, args: &Map<String, Value>) -> Result<Value, Value> {
        let action = args.get("action").and_then(Value::as_str).unwrap_or_default();
        let tool = if action == "restore" { "restore_model" } else { "empty_trash" };
        if let Some(refusal) = self.safe_refusal(tool, args) {
            return Err(refusal);
        }
        match action {
            "restore" => self.restore_model(args),
            "delete" | "empty" => {
                let names = self.trash_names();
                let gone: Vec<String> = if action == "empty" {
                    names.clone()
                } else {
                    let given = args.get("model").and_then(Value::as_str).unwrap_or_default();
                    match names.iter().find(|n| *n == given) {
                        Some(n) => vec![n.clone()],
                        None => return Err(api_error(format!("The trash holds no model '{given}'."), if names.is_empty() { vec!["(the trash is empty)".into()] } else { names },
                                                     "Name a model in the trash.")),
                    }
                };
                for name in &gone {
                    if self.durable {
                        // Only a name the trash folder lists, so the path stays inside it.
                        let Some(dir) = self.folder.as_ref().map(|f| f.join(".trash").join(name)) else { continue };
                        std::fs::remove_dir_all(&dir).map_err(|e| api_error(format!("Deleting model '{name}' for good failed: {e}"), vec![], "See the problem; the trash is as it was for the models not yet deleted."))?;
                    } else if let Some(at) = self.trash.iter().position(|(n, _, _)| n == name) {
                        self.trash.remove(at);
                    }
                    log::event(log::Level::Info, "model_deleted_for_good", json!({"model": name}));
                }
                Ok(json!({"deleted_for_good": gone, "trash": self.trash_names()}))
            }
            other => Err(api_error(format!("'{other}' is not something the trash does."), vec!["restore".into(), "delete".into(), "empty".into()], "Give action.")),
        }
    }

    /// A package file named in args, checked: (its name, the packages folder).
    fn package_file(&self, given: Option<&Value>, tool: &str) -> Result<Option<String>, Value> {
        match given {
            None | Some(Value::Null) => Ok(None),
            Some(Value::String(f)) if crate::package::good_file(f) => Ok(Some(f.clone())),
            Some(other) => Err(api_error(format!("{} cannot name a model package.", crate::write::py_repr(other)), vec![],
                                         &format!("Give a file name ending in {}, such as \"Sales{}\"{}.", crate::package::SUFFIX, crate::package::SUFFIX,
                                                  if tool == "import_model" { ", in the models folder's packages folder" } else { "" }))),
        }
    }

    /// The packages folder (package.rs) and whether files may be written there: (folder, refusal).
    /// The Explorer's Download and Upload use it; a one-model or safe-mode server has none to write.
    pub fn packages_dir(&self) -> (Option<PathBuf>, Option<Value>) {
        let dir = self.folder.as_ref().map(|f| f.join(crate::package::FOLDER));
        (dir, self.safe_refusal("import_model", &Map::new()))
    }

    /// Model packages (roadmap, Nov 30): the committed model, without its history or open
    /// sandboxes, as one file in the models folder's packages folder (package.rs).
    fn export_model(&mut self, args: &Map<String, Value>) -> Result<Value, Value> {
        let Some(folder) = self.folder.clone() else {
            return Err(api_error("This server serves one model, so it has no packages folder.".into(), vec![],
                                 "Start niisa with --models FOLDER; or copy the model with niisa model ENGINE_DIR --out DIR."));
        };
        let i = self.pick(args.get("model"))?;
        let name = self.names()[i].clone();
        let version = self.models[i].0.with(|m| m.version());
        let file = self.package_file(args.get("file"), "export_model")?.unwrap_or_else(|| crate::package::default_file(&name, version));
        let dir = folder.join(crate::package::FOLDER);
        let path = dir.join(&file);
        if path.exists() {
            return Err(api_error(format!("The packages folder already holds '{file}'."), vec![],
                                 "Give another file name with file, or move that file away."));
        }
        let tmp = dir.join(format!(".export-{}-{}", std::process::id(), version));
        let _ = std::fs::remove_dir_all(&tmp);
        let made = std::fs::create_dir_all(&tmp).map_err(|e| e.to_string())
            .and_then(|_| self.models[i].0.with(|m| m.write_model_dir(&tmp)))
            .and_then(|cubes| {
                let manifest = json!({"format": crate::package::FORMAT, "model": name, "version": version, "cubes": cubes, "history": false,
                                      "made_by": format!("niisa {}", env!("CARGO_PKG_VERSION"))});
                crate::package::pack(&tmp, &manifest, &path).map(|_| cubes)
            });
        let _ = std::fs::remove_dir_all(&tmp);
        made.map_err(|e| api_error(format!("Exporting model '{name}' failed: {e}"), vec![], "See the problem."))?;
        let links: Vec<String> = self.models[i].0.with(|m| m.links()).iter().map(|l| l.model.clone()).collect::<std::collections::BTreeSet<_>>().into_iter().collect();
        log::event(log::Level::Info, "model_exported", json!({"model": name, "file": file, "version": version}));
        let mut out = json!({"model": name, "file": file, "folder": crate::package::FOLDER, "version": version,
                             "note": "The model's structure and committed input cells, without its history or open sandboxes. \
Give the file to someone: they put it in their models folder's packages folder and call import_model."});
        if !links.is_empty() {
            out["links_read"] = json!(links);
            out["note"] = json!(format!("{} Its links read other models ({}), which are not in the package: \
the link cubes keep the values they had until those models are there too.", out["note"].as_str().unwrap(), links.join(", ")));
        }
        Ok(out)
    }

    /// A model package (export_model) from the packages folder, as a new model.
    fn import_model(&mut self, args: &Map<String, Value>) -> Result<Value, Value> {
        let Some(folder) = self.folder.clone() else {
            return Err(api_error("This server serves one model, so it cannot import others.".into(), vec![],
                                 "Start niisa with --models FOLDER to hold several models."));
        };
        let dir = folder.join(crate::package::FOLDER);
        let listed = || -> Vec<String> {
            let mut v: Vec<String> = std::fs::read_dir(&dir).into_iter().flatten().filter_map(|e| e.ok())
                .filter_map(|e| e.file_name().into_string().ok()).filter(|n| crate::package::good_file(n)).collect();
            v.sort();
            if v.is_empty() { vec!["(the packages folder is empty)".into()] } else { v }
        };
        let Some(file) = self.package_file(args.get("file"), "import_model")? else {
            return Err(api_error("import_model needs file, the package to import.".into(), listed(), "Name one of the packages folder's files."));
        };
        let path = dir.join(&file);
        if !path.is_file() {
            return Err(api_error(format!("The packages folder holds no '{file}'."), listed(),
                                 "Put the file in the models folder's packages folder first, or name one that is there."));
        }
        if let Some(n) = args.get("name").filter(|n| !n.is_null()) {
            self.check_name(n, None)?;
        }
        let tmp = folder.join(format!(".import-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&tmp);
        let manifest = match crate::package::unpack(&path, &tmp) {
            Ok(m) => m,
            Err(e) => {
                let _ = std::fs::remove_dir_all(&tmp);
                return Err(api_error(format!("'{file}' cannot be imported: {e}."), vec![], "Export the model again with export_model, and import that file."));
            }
        };
        let given = args.get("name").filter(|n| !n.is_null()).cloned().unwrap_or_else(|| manifest["model"].clone());
        let name = match self.check_name(&given, None) {
            Ok(n) => n,
            Err(e) => {
                let _ = std::fs::remove_dir_all(&tmp);
                return Err(e);
            }
        };
        let target = folder.join(&name);
        if target.exists() {
            let _ = std::fs::remove_dir_all(&tmp);
            return Err(api_error(format!("The models folder already holds a folder named '{name}'."), self.names(),
                                 "Import it under another name with name, or move that folder away."));
        }
        let placed = (|| -> Result<(), String> {
            let mpath = tmp.join("model.json");
            let mut doc: Value = serde_json::from_str(&std::fs::read_to_string(&mpath).map_err(|e| e.to_string())?).map_err(|e| format!("model.json: {e}"))?;
            doc["name"] = json!(name);
            std::fs::write(&mpath, serde_json::to_string_pretty(&doc).unwrap() + "\n").map_err(|e| e.to_string())?;
            crate::compile::compile_dir(&tmp, None, false).map_err(|e| e["problem"].as_str().map(String::from).unwrap_or_else(|| e.to_string()))?;
            crate::persist::publish(&tmp, &target) // whole or not at all
        })();
        let opened = placed.and_then(|_| crate::open_model(&target.join("engine"), self.durable));
        let slot = match opened {
            Ok(s) => s,
            Err(e) => {
                // the folder is this call's own (it did not exist before), so nothing else is lost
                let _ = std::fs::remove_dir_all(&tmp);
                let _ = std::fs::remove_dir_all(&target);
                return Err(api_error(format!("'{file}' cannot be imported: {e}"), vec![], "See the problem."));
            }
        };
        self.models.push((slot, target.join("engine")));
        self.filled.clear();
        self.drop_link_caches();
        self.fill_gen.clear();
        let names = self.names();
        let i = names.iter().position(|n| *n == name).unwrap_or(names.len() - 1);
        let missing: Vec<String> = self.models[i].0.with(|m| m.links()).iter().map(|l| l.model.clone())
            .filter(|m| !names.iter().any(|n| normalise(n) == normalise(m))).collect::<std::collections::BTreeSet<_>>().into_iter().collect();
        log::event(log::Level::Info, "model_imported", json!({"model": name, "file": file, "from_version": manifest["version"]}));
        let mut out = json!({"model": name, "imported": true, "file": file, "from_model": manifest["model"], "from_version": manifest["version"],
                             "models": names,
                             "note": "A new model holding the package's structure and input cells; its history starts here."});
        if !missing.is_empty() {
            out["links_without_source"] = json!(missing);
            out["note"] = json!(format!("{} Its links read models this server does not hold ({}): their link cubes keep the values they were exported with.",
                                        out["note"].as_str().unwrap(), missing.join(", ")));
        }
        Ok(out)
    }

    fn rename_model(&mut self, args: &Map<String, Value>) -> Result<Value, Value> {
        let given = args.get("model");
        if matches!(given, None | Some(Value::Null)) || given.is_some_and(|g| g == "") {
            return Err(api_error("rename_model needs the model to rename.".into(), self.names(), "Name it with model."));
        }
        let i = self.pick(given)?;
        let old = self.names()[i].clone();
        let name = self.check_name(&args["name"], Some(i))?;
        let readers = self.read_by(i);
        if !readers.is_empty() {
            return Err(api_error(format!("Model '{old}' is read by links in other models, so it cannot be renamed yet."), readers,
                                 "Change those links first; renaming a model a link reads comes with 8b."));
        }
        let open = self.models[i].0.with(|m| m.open_sandboxes());
        if !open.is_empty() {
            let n = open.len();
            return Err(api_error(format!("Model '{old}' has {n} open sandbox{}; rename it when none are open.", if n != 1 { "es" } else { "" }),
                                 open, "Commit or discard them first."));
        }
        if self.durable {
            self.rename_on_disk(i, &name).map_err(|e| api_error(format!("Renaming model '{old}' failed: {e}"), vec![], "See the problem."))?;
        } else {
            self.models[i].0.rename(&name);
        }
        log::event(log::Level::Info, "model_renamed", json!({"model": name, "was": old}));
        Ok(json!({"model": name, "was": old, "models": self.names()}))
    }

    /// A tool call on one model, as the agent would make it: (answer, is_error).
    fn tool(&mut self, i: usize, name: &str, args: Value) -> (Value, bool) {
        let message = json!({"jsonrpc": "2.0", "id": 0, "method": "tools/call", "params": {"name": name, "arguments": args}});
        let r = self.models[i].0.handle(&message).unwrap_or(Value::Null);
        let text = r["result"]["content"][0]["text"].as_str().unwrap_or("null");
        (serde_json::from_str(text).unwrap_or(Value::Null), r["result"]["isError"] == true)
    }

    fn tool_ok(&mut self, i: usize, name: &str, args: Value) -> Result<Value, Value> {
        let (v, err) = self.tool(i, name, args);
        if err {
            return Err(api_error(v["problem"].as_str().unwrap_or_default().to_string(), strings(&v["valid_options"]),
                                 v["suggestion"].as_str().unwrap_or_default()));
        }
        Ok(v)
    }

    fn needed(&self, given: Option<&Value>, arg: &str, what: &str) -> Result<usize, Value> {
        if matches!(given, None | Some(Value::Null)) || given.is_some_and(|g| g == "") {
            return Err(api_error(format!("copy_to_model needs {arg}, {what}."), self.names(), &format!("Name it with {arg}.")));
        }
        self.pick(given)
    }

    /// mcp_server.py copy_to_model: a dimension, or a cube with the dimensions the target lacks,
    /// and their input cells, into another model, in a new sandbox there.
    fn copy_to_model(&mut self, args: &Map<String, Value>) -> Result<Value, Value> {
        let names = self.names();
        let src = self.needed(args.get("model"), "model", "the model to copy from")?;
        let dst = self.needed(args.get("to_model"), "to_model", "the model to copy into")?;
        if src == dst {
            return Err(api_error(format!("model and to_model both name '{}'.", names[src]), names.clone(),
                                 "Copy into another model; within a model, use add_dimension or add_cube."));
        }
        let given = |k: &str| args.get(k).filter(|v| !v.is_null() && *v != "").cloned();
        let (dimension, cube) = (given("dimension"), given("cube"));
        if dimension.is_some() == cube.is_some() {
            return Err(api_error("copy_to_model copies a dimension or a cube: give one of them.".into(), vec!["dimension".into(), "cube".into()],
                                 "Name the dimension, or the cube (its dimensions come along)."));
        }
        let data = match args.get("data") {
            None => true,
            Some(Value::Bool(b)) => *b,
            Some(other) => return Err(api_error(format!("data must be true or false, not {}.", crate::write::py_repr(other)), vec![],
                                                "Leave data out to copy the values too.")),
        };
        let (from, to) = (names[src].clone(), names[dst].clone());
        let sdoc = self.tool_ok(src, "describe_model", json!({"document": true}))?["document"].clone();
        let tdoc = self.tool_ok(dst, "describe_model", json!({"document": true}))?["document"].clone();
        let (kind, wanted) = match &dimension {
            Some(d) => ("dimension", d.clone()),
            None => ("cube", cube.clone().unwrap()),
        };
        let list = |doc: &Value, key: &str| doc[key].as_array().cloned().unwrap_or_default();
        let pool = list(&sdoc, if kind == "dimension" { "dimensions" } else { "cubes" });
        let name_of = |x: &Value| x["name"].as_str().unwrap_or_default().to_string();
        let found = wanted.as_str().and_then(|w| pool.iter().find(|x| normalise(&name_of(x)) == normalise(w))).cloned();
        let Some(found) = found else {
            let shown = match &wanted {
                Value::String(w) => format!("'{w}'"),
                other => crate::write::py_repr(other),
            };
            return Err(api_error(format!("Model '{from}' has no {kind} {shown}."), pool.iter().map(name_of).collect(),
                                 "describe_model with model lists them."));
        };
        let fname = name_of(&found);
        if list(&tdoc, &format!("{kind}s")).iter().any(|x| normalise(&name_of(x)) == normalise(&fname)) {
            let more = if kind == "dimension" { ", or copy a cube that uses it." } else { "." };
            return Err(api_error(format!("Model '{to}' already has a {kind} '{fname}'."), vec![], &format!("Rename one of them first{more}")));
        }
        let have: Vec<String> = list(&tdoc, "dimensions").iter().map(|d| normalise(&name_of(d))).collect();
        let sdims = list(&sdoc, "dimensions");
        let dims: Vec<Value> = if kind == "dimension" {
            vec![found.clone()]
        } else {
            let mut out = Vec::new();
            for n in found["dimensions"].as_array().cloned().unwrap_or_default().iter().filter_map(|n| n.as_str()) {
                if have.contains(&normalise(n)) {
                    continue;
                }
                out.extend(sdims.iter().filter(|d| normalise(&name_of(d)) == normalise(n)).cloned());
            }
            out
        };
        // Subsets that read cubes: kept when the target has those cubes, saved after the cube when
        // they read the cube copied, else left out.
        let there: Vec<String> = list(&tdoc, "cubes").iter().map(|c| normalise(&name_of(c))).collect();
        let copied: Vec<String> = if kind == "cube" { vec![normalise(&fname)] } else { vec![] };
        let (mut later, mut left_out, mut plain) = (Vec::new(), Vec::new(), Vec::new());
        for d in &dims {
            let mut d = d.clone();
            let dname = name_of(&d);
            if let Some(subs) = d.get_mut("subsets").and_then(|s| s.as_object_mut()) {
                let keys: Vec<String> = subs.keys().cloned().collect();
                for sname in keys {
                    let mut reads = Vec::new();
                    cubes_read(&subs[&sname], &mut reads);
                    let reads: Vec<String> = reads.iter().map(|r| normalise(r)).collect();
                    if reads.iter().all(|r| there.contains(r)) {
                        continue;
                    }
                    if reads.iter().all(|r| there.contains(r) || copied.contains(r)) {
                        later.push(("save_subset", json!({"dimension": dname, "name": sname, "definition": subs[&sname]})));
                    } else {
                        left_out.push(format!("{dname}: {sname}"));
                    }
                    subs.shift_remove(&sname);
                }
            }
            if d.get("subsets").and_then(|s| s.as_object()).is_some_and(|s| s.is_empty()) {
                d.as_object_mut().unwrap().shift_remove("subsets");
            }
            plain.push(d);
        }
        let mut steps: Vec<(&str, Value)> = plain.iter().map(|d| ("add_dimension", json!({"dimension": d}))).collect();
        if kind == "cube" {
            steps.push(("add_cube", json!({"cube": found})));
        }
        steps.extend(later);
        let mut cells = 0usize;
        if data {
            let mut cubes: Vec<String> = if kind == "cube" { vec![fname.clone()] } else { vec![] };
            cubes.extend(dims.iter().filter(|d| d.get("attributes").is_some_and(|a| a.as_object().is_some_and(|a| !a.is_empty())))
                .map(|d| crate::meta::attribute_cube_name(&name_of(d))));
            for c in cubes {
                let values = self.models[src].0.with(|m| m.inputs(&c));
                cells += values.len();
                for chunk in values.chunks(1000) {
                    steps.push(("write_cells", json!({"cube": c, "cells": chunk})));
                }
            }
            if cells > COPY_CELLS {
                return Err(api_error(format!("This copy has {cells} cells; copy_to_model copies at most {COPY_CELLS}."), vec![],
                                     "Copy without data (data: false), then load the values with load_data."));
            }
        }
        let sid = self.tool_ok(dst, "create_sandbox", json!({"name": format!("copy from {from}")}))?["sandbox"].as_str().unwrap_or_default().to_string();
        for (tool, mut a) in steps {
            a["sandbox"] = json!(sid);
            // As the reference: the sandbox first.
            let mut ordered = Map::new();
            ordered.insert("sandbox".into(), json!(sid));
            for (k, v) in a.as_object().unwrap() {
                if k != "sandbox" {
                    ordered.insert(k.clone(), v.clone());
                }
            }
            let (answer, err) = self.tool(dst, tool, Value::Object(ordered));
            if err {
                self.tool(dst, "discard_sandbox", json!({"sandbox": sid}));
                return Err(api_error(format!("Copying into '{to}' stopped at {tool}: {}", answer["problem"].as_str().unwrap_or_default()),
                                     strings(&answer["valid_options"]), answer["suggestion"].as_str().unwrap_or_default()));
            }
        }
        let mut out = json!({"copied": kind, "name": fname, "from": from, "to": to, "sandbox": sid,
                             "dimensions_added": dims.iter().map(name_of).collect::<Vec<_>>(), "cells": cells});
        if !left_out.is_empty() {
            out["subsets_left_out"] = json!(left_out);
        }
        out["note"] = json!(format!("In sandbox {sid} of '{to}': commit_sandbox with model '{to}' makes it part of the model; discard_sandbox drops it."));
        Ok(out)
    }

    /// Close the model, write its new name into its files (and move its folder, in a models
    /// folder), then open it again.
    fn rename_on_disk(&mut self, i: usize, name: &str) -> Result<(), String> {
        let engine = self.models[i].1.clone();
        let placeholder = Slot::Gone;
        drop(std::mem::replace(&mut self.models[i].0, placeholder)); // releases the lock
        let reopen_at = |hub: &mut Hub, engine: &Path| -> Result<(), String> {
            hub.models[i] = (crate::open_model(engine, hub.durable)?, engine.to_path_buf());
            Ok(())
        };
        let model_dir = engine.parent().map(Path::to_path_buf);
        let was = model_name_in(&engine);
        if let Err(e) = crate::persist::rename_files(&engine, name) {
            let _ = crate::persist::rename_files(&engine, &was); // back to the old name; if that fails too, opening it finishes one of them
            reopen_at(self, &engine)?;
            return Err(e);
        }
        let mut target = engine.clone();
        if let (Some(folder), Some(d)) = (&self.folder, &model_dir) {
            let to = folder.join(name);
            if d != &to && !to.exists() {
                crate::persist::crash_point("rename-folder");
                if let Err(e) = crate::persist::move_dir(d, &to) {
                    reopen_at(self, if to.exists() { to.join("engine") } else { engine.clone() }.as_path())?; // under its new name all the same
                    return Err(e);
                }
                target = to.join("engine");
            }
        }
        reopen_at(self, &target)
    }

    /// Answer calls from stdin until it closes.
    pub fn serve(&mut self) {
        use std::os::fd::FromRawFd;
        // stdin read straight from its descriptor, so a request waiting there can be seen: a
        // wanted checkpoint is made between requests, at a quiet moment, and gives way to the
        // next request (checkpointer.rs; the user, Dec 29)
        // SAFETY: descriptor 0 is the process's stdin, open for its life; ManuallyDrop never closes it.
        let raw = std::mem::ManuallyDrop::new(unsafe { std::fs::File::from_raw_fd(0) });
        let mut input = std::io::BufReader::new(&*raw);
        let sid = crate::sessions::open("stdio");
        crate::sessions::start_sampler();
        loop {
            if !crate::socket::checkpoint_before_answer() && self.checkpoint_pending() {
                let _busy = log::IN_CALL.read().unwrap_or_else(|p| p.into_inner());
                if !crate::checkpointer::giving_way() {
                    checkpoints_in(&mut Alone(self), &|| false); // as before Dec 29: right after the answer
                } else if !crate::checkpointer::input_waiting(&input, crate::checkpointer::quiet()) {
                    let waiting = || crate::checkpointer::input_waiting(&input, std::time::Duration::ZERO);
                    checkpoints_in(&mut Alone(self), &waiting);
                }
            }
            let mut line = String::new();
            match input.read_line(&mut line) {
                Ok(0) | Err(_) => break,
                Ok(_) => {}
            }
            if line.trim().is_empty() {
                continue;
            }
            // Held until the answer is written, so a stop signal waits for this call (log.rs).
            let _busy = log::IN_CALL.read().unwrap_or_else(|p| p.into_inner());
            let response = match serde_json::from_str::<Value>(&line) {
                Ok(message) => {
                    let t = std::time::Instant::now();
                    let p = &message["params"];
                    crate::sessions::begin(Some(sid), p["name"].as_str().or(message["method"].as_str()).unwrap_or(""), p["arguments"]["model"].as_str());
                    // The same split as the shared server's (socket.rs answer_for), so every
                    // test over stdio goes through the shared reads too.
                    let r = if self.can_share(&message) {
                        let mut r = self.handle_read(&message);
                        if self.any_broken() {
                            self.reopen_into(&mut r);
                        }
                        r
                    } else {
                        let _crash_only = ExitOnPanic;
                        // Taken alone, as sessions.rs `hold` does: sandboxes opened beside other
                        // calls join the models before anything changes (docs/create-sandbox-alongside.md).
                        self.absorb_fresh();
                        // The work budget covers the plan, the rebuild and the call, not the link fills after.
                        let budget = crate::engine::budget::start(p["name"].as_str().unwrap_or(""));
                        if self.plan_rebuild(&message) {
                            self.build_planned(&message); // 5b.1, as socket.rs answer_for does
                        }
                        self.prepare(&message);
                        let r = self.handle_call(&message);
                        drop(budget);
                        // As the socket server (socket.rs answer_for): the answer goes out once the
                        // links are filled, and any checkpoint the call made due is made after it
                        // (Dec 26: a 2M-cell load's answer waited 2 s of 4 for one).
                        if crate::socket::checkpoint_before_answer() {
                            links_after(&mut Alone(self), &message, t);
                        } else {
                            fills_after(&mut Alone(self), &message, t); // a checkpoint it made due: at the loop's top
                        }
                        r
                    };
                    crate::sessions::end();
                    crate::sessions::record(sid, &message, r.as_ref(), t.elapsed());
                    r
                }
                Err(e) => Some(json!({"jsonrpc": "2.0", "id": null, "error": {"code": -32700, "message": format!("Parse error: {e}")}})),
            };
            if let Some(r) = response {
                let stdout = std::io::stdout();
                let mut out = stdout.lock();
                writeln!(out, "{r}").unwrap();
                out.flush().unwrap();
            }
        }
        // The input closed: a wanted checkpoint is made now, so the next start reads less log.
        if !crate::socket::checkpoint_before_answer() && self.checkpoint_pending() {
            let _busy = log::IN_CALL.read().unwrap_or_else(|p| p.into_inner());
            checkpoints_in(&mut Alone(self), &|| false);
        }
    }
}

/// Crash-only writes (docs/roadmap.md, Dec 1): held while a call may change models. A panic
/// that reaches it was not caught by the model's own call (Server::one marks that model broken
/// and the hub reopens it), so it is in the hub's own work (link fills, model tools) and any model
/// may be part changed: the server exits rather than serve them. Niisa Control starts it again
/// (auto restart), and each model opens as its last commit left it.
pub struct ExitOnPanic;

impl Drop for ExitOnPanic {
    fn drop(&mut self) {
        if std::thread::panicking() {
            let problem = "a call failed inside niisa (a bug) while it could change models, so the server stops rather than serve a model that is part changed; it opens each model as its last commit left it when started again";
            eprintln!("error: {problem}");
            log::event(log::Level::Error, "fatal", json!({"problem": problem, "exit_code": 70}));
            std::process::exit(70);
        }
    }
}

/// Name the models a call's panic made niisa open again in its answer (`models_reopened`).
fn note_reopened(r: &mut Option<Value>, reopened: Vec<Value>) {
    if reopened.is_empty() {
        return;
    }
    if let Some(resp) = r.as_mut() {
        if let Some(mut v) = resp["result"]["content"][0]["text"].as_str().and_then(|t| serde_json::from_str::<Value>(t).ok()) {
            if v.is_object() {
                v["models_reopened"] = json!(reopened);
                resp["result"]["content"][0]["text"] = json!(v.to_string());
            }
        }
    }
}

/// How link fills take the hub (docs/concurrency.md, step B): reading beside readers and taking
/// it alone only to write a link's cells, or holding it alone throughout (`Alone`).
pub trait LinkLock {
    fn hub(&self) -> &Hub;
    fn alone<R>(&mut self, f: impl FnOnce(&mut Hub) -> R) -> R;
}

/// The hub held alone throughout.
pub struct Alone<'a>(pub &'a mut Hub);

impl LinkLock for Alone<'_> {
    fn hub(&self) -> &Hub {
        self.0
    }
    fn alone<R>(&mut self, f: impl FnOnce(&mut Hub) -> R) -> R {
        f(self.0)
    }
}

/// After a tool call: the links follow what changed, a slow fill is logged (slow_links), then
/// any checkpoint the call made due.
pub fn links_after(l: &mut impl LinkLock, message: &Value, t: Instant) {
    fills_after(l, message, t);
    checkpoints_after(l, message);
}

/// After a tool call, before its answer: the links follow what changed (so the caller's next
/// read sees them), a slow fill is logged (slow_links).
pub fn fills_after(l: &mut impl LinkLock, message: &Value, t: Instant) {
    if message["method"] != "tools/call" {
        return;
    }
    let called = t.elapsed().as_secs_f64();
    if !l.hub().opts.safe {
        // links are not filled in safe mode
        let r = fill_links_in(l);
        l.hub().log_fill(&r);
    }
    let links = t.elapsed().as_secs_f64() - called;
    if links >= 1.0 {
        log::event(log::Level::Info, "slow_links", json!({"tool": message["params"]["name"], "call_seconds": called, "links_seconds": links}));
    }
}

/// After a tool call's fills: any checkpoint it made due. The socket server makes it after the
/// answer is sent (Dec 8: 6.7 to 16.4 s that a committing agent waited for at full size); the
/// commit is in the log already, so the checkpoint changes nothing an answer says.
pub fn checkpoints_after(l: &mut impl LinkLock, message: &Value) {
    if message["method"] != "tools/call" {
        return;
    }
    // Dec 29: on the shared server its own thread makes them, giving way to writes
    if !crate::socket::checkpoint_before_answer() && crate::checkpointer::running() {
        if l.hub().checkpoint_pending() {
            crate::checkpointer::wanted();
        }
        return;
    }
    checkpoints_in(l, &|| false);
}

/// Each model's wanted checkpoint: its files written with the hub as `l` gives it (beside
/// readers, step B; other writers held out by the caller, so the state and the log stay as they
/// are), then the hub alone only to take in the history files (Dec 4: checkpoints of 2.5 to 3.5 s
/// held every reader out).
/// Dec 29: `give_way` is asked between each checkpoint's steps; true when one gave way (the rest
/// are left for the next quiet moment).
pub fn checkpoints_in(l: &mut impl LinkLock, give_way: &dyn Fn() -> bool) -> bool {
    for i in 0..l.hub().models.len() {
        if let Some((dir, r)) = l.hub().models[i].0.with(|m| m.checkpoint_beside(give_way)) {
            if r.as_ref().is_err_and(|e| e == crate::persist::GAVE_WAY) {
                return true;
            }
            l.alone(|h| h.models[i].0.checkpoint_adopt(&dir, r));
        }
    }
    false
}

/// Bring every link cube up to date, one link at a time in link order: its source's rows are
/// read with the hub as `l` gives it (beside readers, step B), then its cells are written with the
/// hub alone. No writer runs in between (the caller holds out writers), so each fill is the
/// one filling with the hub alone throughout would make, and readers see each fill whole.
pub fn fill_links_in(l: &mut impl LinkLock) -> Result<(), Value> {
    let passes = {
        let h = l.hub();
        2 + (0..h.models.len()).map(|i| h.models[i].0.with(|m| m.links()).len()).sum::<usize>()
    };
    for _ in 0..passes {
        let mut problem = None;
        let mut wrote = false;
        let order = l.hub().link_order();
        for r in order {
            let links = l.hub().models[r].0.with(|m| m.links());
            for link in links {
                match fill_link_in(l, r, &link) {
                    Ok(w) => wrote |= w,
                    // It keeps the values it has; every other link is still filled (Dec 20: one
                    // model that was not served stopped every model's links).
                    Err(e) => problem = problem.or(Some(e)),
                }
            }
        }
        if !wrote {
            prune_link_caches(l);
            return problem.map_or(Ok(()), Err);
        }
    }
    prune_link_caches(l);
    log::event(log::Level::Warn, "links_not_settled", json!({"passes": passes}));
    Ok(())
}

/// Bring link `link` of model `r` up to date with its source; whether its cells changed.
fn fill_link_in(l: &mut impl LinkLock, r: usize, link: &crate::meta::LinkMeta) -> Result<bool, Value> {
    let (s, stamp) = {
        let h = l.hub();
        let s = h.source(r, link)?;
        let stamp = (h.models[r].0.with(|m| m.content_version()), h.models[s].0.with(|m| m.content_version()), *h.fill_gen.get(&s).unwrap_or(&0));
        if h.filled.get(&(r, link.name.clone())) == Some(&stamp) {
            return Ok(false);
        }
        (s, stamp)
    };
    let t = Instant::now();
    if std::env::var("NIISA_TEST_SLOW_FILL").is_ok() {
        std::thread::sleep(std::time::Duration::from_millis(1500)); // tests: a fill that takes a known time
    }
    // Read through the link's cache, beside readers: in full, or only what changed since
    // its pin (docs/links-incremental.md). The reader's cells for new keys are found
    // here too; two keys on one reader cell mean full reads for this link.
    let ckey = (l.hub().names()[r].clone(), link.name.clone());
    let def = {
        let h = l.hub();
        format!("{}|{}|{}", serde_json::to_string(link).unwrap_or_default(), h.models[s].0.with(|m| m.structure_len(link)),
                h.models[r].0.with(|m| m.content_version()))
    };
    let cached = l.hub().link_caches.lock().unwrap_or_else(|p| p.into_inner()).remove(&ckey);
    let old_pin = cached.as_ref().and_then(|c| c.pin.map(|p| (c.engine, p)));
    let handed = std::sync::Mutex::new(cached); // `with` takes a closure it may call again
    let (mut read, mut cache) = l.hub().models[s].0.with(|m| m.link_read(link, def.clone(), handed.lock().unwrap_or_else(|p| p.into_inner()).take()))
        .map_err(|e| e.to_json())
        .or_else(|e| {
            if let Some((engine, pin)) = old_pin {
                l.alone(|h| h.unpin_any(engine, pin)); // its cache is gone with the failed read
            }
            Err(e)
        })?;
    let mut release = if matches!(read, crate::links::LinkRead::Full(_)) { old_pin } else { None };
    if let Some(c) = cache.as_mut() {
        if c.key_cell.len() < c.keys.len() {
            let cells = l.hub().models[r].0.with(|m| m.link_cells_of(&link.name, &c.keys[c.key_cell.len()..])).map_err(|e| e.to_json())?;
            if !c.resolve(cells) {
                if matches!(read, crate::links::LinkRead::Keys(_)) {
                    read = l.hub().models[s].0.with(|m| m.link_read(link, def.clone(), None)).map_err(|e| e.to_json())?.0;
                }
                release = old_pin;
                cache = None;
            }
        }
    }
    let read_s = t.elapsed().as_secs_f64();
    let n_rows = match &read {
        crate::links::LinkRead::Full(rows) => rows.len(),
        crate::links::LinkRead::Keys(keys) => keys.len(),
    };
    let changed = l.alone(|h| {
        let changed = match read {
            crate::links::LinkRead::Full(rows) => h.models[r].0.fill_link(&link.name, rows),
            crate::links::LinkRead::Keys(keys) => {
                let c = cache.as_ref().expect("an update comes with its cache");
                let cells = keys.iter().filter_map(|&k| c.key_cell[k as usize].clone().map(|cell| (cell, c.key_sum[k as usize].clone()))).collect();
                h.models[r].0.fill_link_cells(&link.name, cells)
            }
        }.map_err(|e| e.to_json())?;
        if let Some((e, p)) = release {
            h.unpin_any(e, p);
        }
        // The cache is kept pinned at the version it now reflects: the source's, as
        // long as nothing committed there since the read (writers take turns).
        if let Some(mut c) = cache {
            if let Some(p) = c.pin.take() {
                h.unpin_any(c.engine, p);
            }
            let (version, engine) = h.models[s].0.with(|m| (m.version(), m.engine_id()));
            if version == c.read_at && engine == c.engine {
                c.pin = Some(h.models[s].0.link_pin().1);
                h.link_caches.get_mut().unwrap_or_else(|p| p.into_inner()).insert(ckey, c);
            }
        }
        h.filled.insert((r, link.name.clone()), stamp);
        if changed {
            *h.fill_gen.entry(r).or_insert(0) += 1;
        }
        Ok::<bool, Value>(changed)
    })?;
    if t.elapsed().as_secs_f64() >= 0.5 {
        log::event(log::Level::Info, "slow_link", json!({"link": link.name, "rows": n_rows, "read_seconds": read_s,
                                                          "fill_seconds": t.elapsed().as_secs_f64() - read_s, "changed": changed}));
    }
    Ok(changed)
}

/// Caches of links no longer there (deleted, renamed, their reader renamed) go, with their pins.
fn prune_link_caches(l: &mut impl LinkLock) {
    let gone: Vec<(String, String)> = {
        let h = l.hub();
        let names = h.names();
        let live: std::collections::HashSet<(String, String)> =
            (0..h.models.len()).flat_map(|r| h.models[r].0.with(|m| m.links()).into_iter().map(|k| (names[r].clone(), k.name)).collect::<Vec<_>>()).collect();
        h.link_caches.lock().unwrap_or_else(|p| p.into_inner()).keys().filter(|k| !live.contains(*k)).cloned().collect()
    };
    if gone.is_empty() {
        return;
    }
    l.alone(|h| {
        for k in gone {
            let c = h.link_caches.get_mut().unwrap_or_else(|p| p.into_inner()).remove(&k);
            if let Some((e, Some(p))) = c.map(|c| (c.engine, c.pin)) {
                h.unpin_any(e, p);
            }
        }
    });
}

/// The bytes of the files under a folder (the Trash's sizes); links are not followed.
fn folder_bytes(dir: &Path) -> u64 {
    std::fs::read_dir(dir).into_iter().flatten().filter_map(|e| e.ok()).map(|e| match e.file_type() {
        Ok(t) if t.is_dir() => folder_bytes(&e.path()),
        Ok(t) if t.is_file() => e.metadata().map(|m| m.len()).unwrap_or(0),
        _ => 0,
    }).sum()
}
